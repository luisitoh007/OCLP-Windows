"""
installmedia.py: Apple's bootable installer volume, without createinstallmedia.

createinstallmedia (macOS only) turns "Install macOS.app" into an HFS+ volume
the Mac boots straight into the installer from. This module lays out the same
volume from InstallAssistant.pkg alone, reading every piece in place:

    /Install macOS <name>.app/...                       from the package Payload
    /Install macOS <name>.app/Contents/SharedSupport/SharedSupport.dmg   the whole InstallAssistant.pkg (see below)
    /BaseSystem/BaseSystem.dmg, BaseSystem.chunklist     Recovery system the Mac boots
    /System/Library/CoreServices/boot.efi                Apple's boot loader (bootbase.efi)
    /System/Library/CoreServices/SystemVersion.plist, PlatformSupport.plist, BridgeVersion.*
    /Library/Preferences/SystemConfiguration/com.apple.Boot.plist   root-dmg=file:///BaseSystem/BaseSystem.dmg
    /.IAPhysicalMedia                                    tells the Recovery to use the app on this volume
    /.VolumeIcon.icns
    /Library/Packages/AutoPkg-Assets.pkg                 optional extra: OpenCore Legacy Patcher, applied by
                                                         Apple's installer at the end (see patcherpkg.py)

The file list comes from the strings of createinstallmedia itself and of the
Recovery's launcher, which only offers the installer on the media when the Mac
was image-booted (root-dmg) from a volume carrying .IAPhysicalMedia.

SHARED_SUPPORT_IS_PACKAGE: Apple's own postinstall (Scripts/postinstall_actions/
link_shared_support.bash) hard-links or copies the *entire* InstallAssistant.pkg to
Contents/SharedSupport/SharedSupport.dmg. The package is a xar whose last member is
the disk image, laid out so the whole file still mounts as a dmg, and the installer
checks it as a "pkgdmg", signature included. The bare SharedSupport.dmg member mounts
fine but fails that check: osinstallersetupd logs "pkgdmg validation has failed" and
the installer says it is damaged (seen with Sonoma 14.8.9 on a MacBookAir7,2, and
earlier with Ventura on a MacBookAir6,2).

Not covered: the per-model boot manifests Macs with a T2 chip need.
"""

import gzip
import zlib
import hashlib
import logging
import zipfile
import plistlib

from pathlib import Path

from . import containers, hfsplus

UPDATE_FOLDER = "/com_apple_MobileAsset_MacSoftwareUpdate"
UPDATE_CATALOG = "com_apple_MobileAsset_MacSoftwareUpdate.xml"
BASE_SYSTEM_PATH = "/BaseSystem/BaseSystem.dmg"
KERNEL_FLAGS = "root-dmg=file://" + BASE_SYSTEM_PATH
CORE_SERVICES = "System/Library/CoreServices"
COPY_BLOCK = 4 * 2 ** 20

# (path inside the update bundle, path on the volume, required)
BOOT_FILES = [
    ("AssetData/boot/Firmware/System/Library/CoreServices/bootbase.efi", f"{CORE_SERVICES}/boot.efi", True),
    ("AssetData/boot/SystemVersion.plist", f"{CORE_SERVICES}/SystemVersion.plist", True),
    ("AssetData/boot/PlatformSupport.plist", f"{CORE_SERVICES}/PlatformSupport.plist", True),
    ("AssetData/boot/BridgeVersion.plist", f"{CORE_SERVICES}/BridgeVersion.plist", False),
    ("AssetData/boot/BridgeVersion.bin", f"{CORE_SERVICES}/BridgeVersion.bin", False),
    ("AssetData/boot/System/Library/KernelCollections/BootKernelExtensions.kc", "System/Library/KernelCollections/BootKernelExtensions.kc", False),
    ("AssetData/Restore/BaseSystem.chunklist", "BaseSystem/BaseSystem.chunklist", False),
]
BASE_SYSTEM_PLAIN = "AssetData/Restore/BaseSystem.dmg"
BASE_SYSTEM_PATCH = "AssetData/payloadv2/basesystem_patches/x86_64BaseSystem.dmg"


class MediaError(Exception):
    pass


class Cancelled(MediaError):
    pass


class InstallMedia:
    """Everything needed to write the installer volume for one InstallAssistant.pkg."""

    def __init__(self, package: Path, extras: list = None) -> None:
        """
        Parameters:
            extras: [(path on the volume, local file), ...] added as they are,
                    ex. Library/Packages/AutoPkg-Assets.pkg
        """
        self.package = Path(package)
        self.set_extras(extras)
        try:
            self._open()
        except containers.ContainerError as error:
            raise MediaError(f"Não foi possível ler o instalador da Apple: {error}") from error
        except (KeyError, zipfile.BadZipFile, OSError, ValueError) as error:
            raise MediaError(f"O instalador da Apple tem uma estrutura que esta ferramenta não reconhece ({error!r}).") from error

    def set_extras(self, extras: list = None) -> None:
        """Replaces the list of additional files: [(path on the volume, local file), ...]."""
        self.extras = []
        for target, source in extras or []:
            source = Path(source)
            if not source.is_file():
                raise MediaError(f"Arquivo a incluir no volume do instalador não encontrado: {source}")
            self.extras.append((str(target), source, source.stat().st_size))

    def _open(self) -> None:
        members = containers.xar_members(self.package)
        for name in ("Payload", "SharedSupport.dmg"):
            if name not in members:
                raise MediaError(f"O InstallAssistant.pkg não contém '{name}'.")
        self.shared = members["SharedSupport.dmg"]
        if not self.shared.stored:
            raise MediaError("O SharedSupport.dmg está comprimido dentro do pkg, o que esta ferramenta não suporta.")
        # What goes into the app's SharedSupport folder: the package file itself
        self.shared_support_size = self.package.stat().st_size

        self.entries = self._application(members["Payload"])
        apps = sorted({entry.path.split("/")[0] for entry in self.entries})
        if len(apps) != 1 or not apps[0].endswith(".app"):
            raise MediaError(f"Não encontrei o app 'Install macOS' dentro do pkg (achei {apps}).")
        self.app_name = apps[0]
        self.volume_name = self.app_name[:-len(".app")]

        image = containers.Udif(containers.Slice(self.package, self.shared.offset, self.shared.length))
        self.update_volume = containers.HfsVolume(image.partition("Apple_HFS"))
        catalog = plistlib.loads(self.update_volume.read(f"{UPDATE_FOLDER}/{UPDATE_CATALOG}"))
        asset = catalog["Assets"][0]
        self.version = str(asset["OSVersion"])
        self.build = str(asset["Build"])

        bundles = [entry.path for entry in self.update_volume.listdir(UPDATE_FOLDER) if entry.name.endswith(".zip")]
        if len(bundles) != 1:
            raise MediaError("Não encontrei o pacote de atualização (.zip) dentro do SharedSupport.dmg.")
        self.bundle = zipfile.ZipFile(self.update_volume.open(bundles[0]))
        self.bundle_names = set(self.bundle.namelist())

        for source, _target, required in BOOT_FILES:
            if required and source not in self.bundle_names:
                raise MediaError(f"O instalador não traz '{source}'; este macOS não é suportado no modo de boot direto.")

        if BASE_SYSTEM_PLAIN in self.bundle_names:
            self.base_system_size = self.bundle.getinfo(BASE_SYSTEM_PLAIN).file_size
            self._base_system_patch = False
        elif BASE_SYSTEM_PATCH in self.bundle_names:
            info = self.bundle.getinfo(BASE_SYSTEM_PATCH)
            with self.bundle.open(BASE_SYSTEM_PATCH) as handle:
                self.base_system_size = containers.Bxdiff50(handle, info.file_size).size
            self._base_system_patch = True
        else:
            raise MediaError("O instalador não traz a imagem da Recuperação para Macs Intel.")

    def _application(self, payload: containers.XarMember) -> list:
        """Files of 'Install macOS.app', with paths relative to /Applications."""
        with open(self.package, "rb") as handle:
            handle.seek(payload.offset)
            if payload.stored:
                head = handle.read(4)
                handle.seek(payload.offset)
                if head == b"pbzx":
                    blob = b"".join(containers.pbzx_chunks(handle, payload.length))
                else:
                    blob = handle.read(payload.length)
            else:
                blob = zlib.decompress(handle.read(payload.length))
                if blob[:4] == b"pbzx":
                    import io
                    blob = b"".join(containers.pbzx_chunks(io.BytesIO(blob), len(blob)))
        if blob[:2] == b"\x1f\x8b":
            blob = gzip.decompress(blob)

        entries = []
        for entry in containers.cpio_entries(blob):
            parts = [part for part in entry.path.split("/") if part not in ("", ".")]
            if len(parts) < 2 or parts[0] != "Applications":
                continue
            entry.path = "/".join(parts[1:])
            entries.append(entry)
        if not entries:
            raise MediaError("O Payload do pkg não contém o app do instalador.")
        return entries

    @property
    def title(self) -> str:
        return f"{self.volume_name} {self.version} ({self.build})"

    # -- content sources -----------------------------------------------------

    def _shared_support(self):
        # The whole package, not its SharedSupport.dmg member: see SHARED_SUPPORT_IS_PACKAGE
        source = containers.Slice(self.package, 0, self.shared_support_size)
        try:
            offset = 0
            while offset < source.size:
                block = source.read_at(offset, COPY_BLOCK)
                if not block:
                    raise MediaError("O InstallAssistant.pkg terminou antes do esperado.")
                offset += len(block)
                yield block
        finally:
            source.close()

    def _base_system(self):
        if self._base_system_patch:
            info = self.bundle.getinfo(BASE_SYSTEM_PATCH)
            with self.bundle.open(BASE_SYSTEM_PATCH) as handle:
                yield from containers.Bxdiff50(handle, info.file_size).chunks()
        else:
            with self.bundle.open(BASE_SYSTEM_PLAIN) as handle:
                while True:
                    block = handle.read(COPY_BLOCK)
                    if not block:
                        break
                    yield block

    @staticmethod
    def _local_file(path: Path):
        try:
            with open(path, "rb") as handle:
                while True:
                    block = handle.read(COPY_BLOCK)
                    if not block:
                        break
                    yield block
        except OSError as error:
            raise MediaError(f"Falha ao ler {path}: {error}") from error

    # -- the volume ----------------------------------------------------------

    def builder(self) -> hfsplus.VolumeBuilder:
        volume = hfsplus.VolumeBuilder(self.volume_name)
        app = self.app_name
        icon = None

        for entry in self.entries:
            kind = entry.mode & containers.S_IFMT
            if kind == containers.S_IFDIR:
                volume.add_dir(entry.path, entry.mode, entry.uid, entry.gid, entry.mtime)
            elif kind == containers.S_IFLNK:
                volume.add_symlink(entry.path, entry.data.decode("utf-8"), entry.uid, entry.gid, entry.mtime)
            elif kind == containers.S_IFREG:
                volume.add_file(entry.path, len(entry.data), entry.data, entry.mode, entry.uid, entry.gid, entry.mtime)
                if entry.path == f"{app}/Contents/Resources/ProductPageIcon.icns":
                    icon = entry.data
            else:
                raise MediaError(f"Tipo de arquivo inesperado dentro do app do instalador: {entry.path}")

        volume.add_dir(f"{app}/Contents/SharedSupport")
        volume.add_file(f"{app}/Contents/SharedSupport/SharedSupport.dmg", self.shared_support_size, self._shared_support)

        volume.add_dir("BaseSystem")
        volume.add_file("BaseSystem/BaseSystem.dmg", self.base_system_size, self._base_system)
        for source, target, _required in BOOT_FILES:
            if source in self.bundle_names:
                data = self.bundle.read(source)
                volume.add_file(target, len(data), data)

        boot_plist = plistlib.dumps({"Kernel Flags": KERNEL_FLAGS})
        volume.add_file("Library/Preferences/SystemConfiguration/com.apple.Boot.plist", len(boot_plist), boot_plist)
        cookie = plistlib.dumps({"AppName": app, "ProductBuildVersion": self.build, "ProductVersion": self.version})
        volume.add_file(".IAPhysicalMedia", len(cookie), cookie)
        label = self.volume_name.encode("utf-8")
        volume.add_file(f"{CORE_SERVICES}/.disk_label.contentDetails", len(label), label)
        volume.add_file(".metadata_never_index", 0, b"")
        if icon:
            volume.add_file(".VolumeIcon.icns", len(icon), icon)
            volume.set_custom_icon()

        for target, source, size in self.extras:
            volume.add_file(target, size, lambda source=source: self._local_file(source))

        volume.bless(CORE_SERVICES, f"{CORE_SERVICES}/boot.efi")
        return volume

    def minimum_bytes(self) -> int:
        return self.builder().minimum_bytes()

    def write(self, target, volume_bytes: int, progress=None, cancel=None) -> dict:
        """Writes the installer volume; returns {path: (size, sha256)} as written."""
        volume_bytes -= volume_bytes % hfsplus.BLOCK_SIZE
        try:
            return self.builder().write(target, volume_bytes, progress, cancel)
        except hfsplus.Cancelled as error:
            raise Cancelled(str(error)) from error
        except (hfsplus.HfsError, containers.ContainerError) as error:
            raise MediaError(str(error)) from error


def verify(device, digests: dict, progress=None, cancel=None) -> int:
    """
    Reads the written volume back through the HFS+ reader (a different code path
    from the writer) and compares every file with what was written.

    Returns:
        int: number of files checked
    """
    try:
        volume = containers.HfsVolume(device)
        found = {entry.path: entry for entry in volume.walk()}
    except containers.ContainerError as error:
        raise MediaError(f"O volume gravado não pôde ser relido: {error}") from error

    files = {path: entry for path, entry in found.items() if not entry.is_dir}
    if set(files) != set(digests):
        missing = sorted(set(digests) - set(files))[:3]
        extra = sorted(set(files) - set(digests))[:3]
        raise MediaError(f"O volume gravado não tem os mesmos arquivos (faltando: {missing}; sobrando: {extra}).")

    total = sum(size for size, _digest in digests.values())
    done = 0
    for path, (size, expected) in digests.items():
        entry = files[path]
        if entry.size != size:
            raise MediaError(f"{path} ficou com tamanho errado no volume gravado.")
        digest = hashlib.sha256()
        handle = containers.ForkFile(volume, entry.fork, entry.cnid)
        remaining = size
        while remaining:
            if cancel is not None and cancel():
                raise Cancelled("Operação cancelada")
            block = handle.read(min(COPY_BLOCK, remaining))
            if not block:
                raise MediaError(f"{path} está truncado no volume gravado.")
            digest.update(block)
            remaining -= len(block)
            done += len(block)
            if progress:
                progress(done, total)
        if digest.hexdigest() != expected:
            raise MediaError(f"{path} saiu corrompido no volume gravado. Tente de novo ou use outro pendrive.")
    logging.info(f"- {len(digests)} arquivos do volume do instalador conferidos (SHA-256)")
    return len(digests)
