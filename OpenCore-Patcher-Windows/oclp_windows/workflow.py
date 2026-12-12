"""
workflow.py: puts the pieces together - build the EFI, fetch the Recovery image
(and optionally the full macOS installer) and lay them out on the USB drive.

FAT32 volume (same files upstream's installer puts on a FAT32 partition, plus
the Recovery folder OpenCore boots from):

    EFI/OC/...                                 OpenCore, config.plist, kexts, drivers
    System/Library/CoreServices/boot.efi       OpenCore launcher picked up by the Mac firmware
    boot.efi                                   (5K iMacs only)
    .VolumeIcon.icns                           icon shown in the Mac's Option-key picker
    com.apple.recovery.boot/BaseSystem.dmg     macOS Recovery
    com.apple.recovery.boot/BaseSystem.chunklist
    instalar.sh                                starts the full installer from the Recovery

exFAT volume (full installer in "terminal" mode; the package is far above
FAT32's 4 GB file size limit):

    InstallAssistant.pkg                       full macOS installer, as Apple ships it
    instalar.sh

HFS+ volume (full installer in "direct" mode): the same bootable installer
volume Apple's createinstallmedia makes, written raw by installmedia.py. The
Mac then starts straight into the installer and no Terminal step is needed.

"auto" (the default) picks "direct" from macOS Sonoma on and "terminal" before.
Sonoma's Recovery cannot mount FAT32 or exFAT (see _media_scripts), so a
"terminal" drive is a dead end there and is refused.

For the post-install part (see patcherpkg.py and postinstall.py) the drive also carries:

    aplicar-patches.sh, desfazer-patches.sh    on the FAT32 volume, for Macs that need root patches:
                                               applies them with macOS up and running / undoes them
                                               from the Recovery
    OpenCore-Patcher.pkg                       on the FAT32 volume when it fits: the app, installed by
                                               aplicar-patches.sh (or by hand)
    Library/Packages/AutoPkg-Assets.pkg        only with Request.auto_post_install: upstream's way, root
                                               patches applied by Apple's installer at the end. Off by
                                               default: on a MacBookAir6,2 with Ventura that run could
                                               not create the system snapshot and left the Mac in a
                                               kernel panic loop (details in postinstall.py)
"""

import os
import shutil
import hashlib
import logging
import datetime
import threading

from pathlib import Path
from dataclasses import dataclass

from . import recovery, usb, installer, installmedia, mediawriter, patcherpkg, postinstall
from .builder import Builder, BuildOptions, BuildResult

README_NAME = "LEIA-ME.txt"
COPY_BLOCK = 4 * 2 ** 20
INSTALLER_MODES = ("auto", "terminal", "direct")
DIRECT_FROM_MAJOR = 14  # macOS Sonoma: its Recovery no longer mounts the FAT32/exFAT partitions "terminal" mode relies on


class WorkflowError(Exception):
    pass


class Cancelled(WorkflowError):
    pass


def resolve_installer_mode(release: recovery.MacOSRelease, mode: str = "auto") -> str:
    """
    'terminal' or 'direct' for a drive carrying the full installer of 'release'.
    """
    if mode not in INSTALLER_MODES:
        raise WorkflowError(f"Modo de instalador desconhecido: {mode}")
    if mode != "auto":
        return mode
    return "direct" if release is not None and release.major >= DIRECT_FROM_MAJOR else "terminal"


@dataclass
class Request:
    model: str
    release: recovery.MacOSRelease = None   # None = OpenCore only, no macOS Recovery
    options: BuildOptions = None
    disk: usb.Disk = None                   # format this disk ...
    scheme: str = "gpt"
    volume: str = None                      # ... or use this existing FAT32 volume (ex. 'E')
    folder: Path = None                     # ... or just lay the files out in a folder
    full_installer: bool = False            # also carry the full macOS installer (needs 'disk')
    installer_mode: str = "auto"            # 'terminal': package on exFAT + instalar.sh; 'direct': bootable installer volume;
                                            # 'auto': 'direct' from Sonoma on (resolve_installer_mode)
    patcher_packages: bool = True           # carry OpenCore Legacy Patcher's packages for the post-install part (drive targets)
    auto_post_install: bool = False         # also AutoPkg-Assets.pkg: root patches inside Apple's installer (see module docstring)
    verify: bool = True


def _check(cancel: threading.Event) -> None:
    if cancel is not None and cancel.is_set():
        raise Cancelled("Operação cancelada")


def _hash(path: Path, algorithm: str = "sha256", progress=None, cancel: threading.Event = None) -> str:
    digest = hashlib.new(algorithm)
    total = path.stat().st_size
    done = 0
    with path.open("rb") as handle:
        while True:
            _check(cancel)
            block = handle.read(COPY_BLOCK)
            if not block:
                break
            digest.update(block)
            done += len(block)
            if progress:
                progress(done, total)
    return digest.hexdigest()


def _copy_file(source: Path, destination: Path, progress=None, cancel: threading.Event = None, digest=None) -> None:
    """'digest': a hashlib object fed with what was read from the source."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    total = source.stat().st_size
    done = 0
    with source.open("rb") as reader, destination.open("wb") as writer:
        while True:
            _check(cancel)
            block = reader.read(COPY_BLOCK)
            if not block:
                break
            if digest is not None:
                digest.update(block)
            writer.write(block)
            done += len(block)
            if progress:
                progress(done, total)
        writer.flush()
        os.fsync(writer.fileno())


def _copy_tree(source: Path, destination: Path, cancel: threading.Event = None) -> int:
    count = 0
    for item in sorted(source.rglob("*")):
        _check(cancel)
        target = destination / item.relative_to(source)
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            _copy_file(item, target)
            count += 1
    return count


def _remove(path: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()
    if path.exists():
        raise WorkflowError(f"Não foi possível remover {path}")


def _needed_bytes(build: BuildResult, image: recovery.RecoveryImage) -> int:
    total = sum(item.stat().st_size for item in build.folder.rglob("*") if item.is_file())
    if image is not None:
        total += image.image.stat().st_size + image.chunklist.stat().st_size
    return total + 16 * 2 ** 20  # FAT32 cluster slack


def _media_scripts(work_dir: Path, full: installer.FullInstaller, image_size: int, patches: bool) -> list:
    """
    Copies of instalar.sh (and desfazer-patches.sh) for the HFS+ installer volume:
    [(path on the volume, local file), ...].

    From macOS Sonoma on, the Recovery cannot mount FAT32 or exFAT: Apple moved
    those file systems to user-space services, and 14.4 dropped the old kexts.
    Seen on a MacBookAir7,2 with the 14.8.9 Recovery: 'diskutil mount' fails on
    both partitions written by Windows. HFS+ still mounts there, so the scripts
    also go on the installer volume. Both find their files through /Volumes/*.
    """
    folder = Path(work_dir) / "MediaScripts"
    _remove(folder)
    folder.mkdir(parents=True)
    items = []
    script = folder / installer.SCRIPT_NAME
    script.write_bytes(installer.install_script(full, usb.DEFAULT_LABEL, image_size))
    items.append((installer.SCRIPT_NAME, script))
    if patches:
        undo = folder / postinstall.UNDO_SCRIPT_NAME
        undo.write_bytes(postinstall.undo_script(usb.DEFAULT_LABEL))
        items.append((postinstall.UNDO_SCRIPT_NAME, undo))
    return items


def _undo_steps(label: str, has_recovery: bool) -> list:
    entry = f"'{label} (dmg)' (a Recuperação)" if has_recovery else "a Recuperação ou o instalador do macOS"
    return [
        "Se o Mac travar na maçã depois dos patches: ligue segurando Option, escolha 'EFI Boot' e,",
        f"no menu do OpenCore, {entry}. Abra Utilitários > Terminal e digite:",
        f"       sh /Volumes/{label}/{postinstall.UNDO_SCRIPT_NAME}",
        "O sistema volta para antes dos patches e os logs ficam na pasta",
        f"'{postinstall.LOG_FOLDER}' do pendrive.",
        "",
    ]


def _post_install(number: int, kit: dict = None, patches: bool = False, label: str = usb.DEFAULT_LABEL, has_recovery: bool = False) -> list:
    """
    The steps after macOS is installed, according to what the drive carries.

    Parameters:
        kit:     {'auto': volume holding AutoPkg-Assets.pkg or None (only with Request.auto_post_install),
                  'app':  volume holding OpenCore-Patcher.pkg or None}
        patches: this Mac needs root patches; postinstall's scripts are at the top of volume 'label'
    """
    kit = kit or {}
    if patches and not kit.get("auto"):
        app = ("Ele instala o app OpenCore-Patcher do pendrive e aplica os patches (vídeo, Wi-Fi e outros)."
               if kit.get("app") else
               "Antes, baixe e instale o OpenCore Legacy Patcher no próprio Mac; o script usa esse app.")
        return [
            f"{number}. Quando o macOS abrir, faça a configuração inicial. Até os patches ele fica lento e",
            "   alguns recursos (vídeo, Wi-Fi...) podem faltar. Continue ligando pelo pendrive",
            "   (Option > 'EFI Boot'). Se o OpenCore-Patcher oferecer os patches numa janela, recuse:",
            "   use o script do próximo passo, que se protege se algo der errado.",
            f"{number + 1}. Abra o Terminal (Command+Espaço, digite Terminal) e digite:",
            f"       sudo sh /Volumes/{label}/{postinstall.APPLY_SCRIPT_NAME}",
            "   A senha do Mac não aparece enquanto você digita.",
            "   " + app,
            "   Se o patch não terminar, o script desfaz o que fez e o Mac continua ligando.",
            "   Quando aparecer PRONTO, reinicie pelo menu Apple com o pendrive conectado.",
            f"{number + 2}. Com tudo funcionando, abra o app OpenCore-Patcher, use 'Build and Install OpenCore'",
            "   e instale no disco interno. Depois disso o Mac liga sem o pendrive.",
            "",
            "Alguns Macs e versões do macOS precisam de pacotes extras para os patches (KDK ou",
            "MetallibSupportPkg), que o OpenCore-Patcher baixa: deixe o Mac na internet nesse passo.",
            "",
        ] + _undo_steps(label, has_recovery)
    if kit.get("auto"):
        lines = [
            f"{number}. No fim da instalação o Mac instala sozinho o app OpenCore-Patcher, aplica os patches",
            "   (vídeo, Wi-Fi e outros) e reinicia mais uma vez, sem internet (*). Continue iniciando",
            "   pelo pendrive (Option > 'EFI Boot') até concluir o próximo passo.",
            f"{number + 1}. Ao entrar no macOS, o OpenCore-Patcher oferece instalar o OpenCore no disco interno:",
            "   aceite e escolha o disco interno. Depois disso o Mac liga sem o pendrive.",
        ]
        if kit.get("app"):
            lines += [
                f"{number + 2}. Se o app não aparecer em Aplicativos: abra o volume '{kit['app']}' do pendrive no Finder,",
                "   instale 'OpenCore-Patcher.pkg' e use, no app, 'Build and Install OpenCore' no disco",
                "   interno e depois 'Post-Install Root Patch'.",
            ]
        lines += [
            "",
            "(*) Alguns Macs e versões do macOS precisam de pacotes extras (KDK ou MetallibSupportPkg)",
            "    que este pendrive não leva; nesse caso o OpenCore-Patcher avisa e pede internet.",
            "",
        ]
        return lines + (_undo_steps(label, has_recovery) if patches else [])
    elif kit.get("app"):
        lines = [
            f"{number}. Com o macOS instalado, abra o volume '{kit['app']}' do pendrive no Finder e instale",
            "   'OpenCore-Patcher.pkg' (não precisa de internet). Abra o app OpenCore-Patcher e use",
            "   'Build and Install OpenCore' no disco interno.",
        ]
    else:
        lines = [
            f"{number}. Com o macOS instalado, baixe o OpenCore Legacy Patcher no próprio Mac e use",
            "   'Build and Install OpenCore' no disco interno.",
        ]
    return lines + [""]


def _readme_direct(request: Request, build: BuildResult, full: installer.FullInstaller, media_volume: str, has_recovery: bool, kit: dict = None,
                   label: str = usb.DEFAULT_LABEL) -> str:
    lines = [
        "Pendrive criado no Windows com OpenCore Legacy Patcher",
        "=======================================================",
        f"Modelo do Mac: {build.model}",
        f"OpenCore {build.opencore_version} / OpenCore Legacy Patcher {build.patcher_version}",
        f"Sistema: {full.title}",
        "",
        "No Mac:",
        "1. Conecte o pendrive, ligue o Mac segurando a tecla Option (Alt) e escolha 'EFI Boot'",
        "   (o ícone do OpenCore). Não escolha direto o disco do instalador: sem o OpenCore ele não inicia.",
        f"2. No menu do OpenCore, escolha '{media_volume}'. Demora alguns minutos para abrir.",
        "3. Abra o Utilitário de Disco, mostre todos os dispositivos e apague o disco interno em APFS,",
        "   com Mapa de Partição GUID e o nome 'Macintosh HD'. Isso apaga o Mac inteiro.",
        f"4. Feche o Utilitário de Disco, escolha '{media_volume}' na lista e instale em 'Macintosh HD'.",
        "   O instalador está inteiro no pendrive; o Mac não precisa de internet.",
        "5. Sempre que o Mac reiniciar durante a instalação, segure Option, escolha 'EFI Boot'",
        "   e, no menu do OpenCore, a entrada 'macOS Installer'.",
    ]
    lines += _post_install(6, kit, build.auto_patch, label, has_recovery)
    scripts = [installer.SCRIPT_NAME] + ([postinstall.UNDO_SCRIPT_NAME] if build.auto_patch else [])
    lines += [
        f"Onde ficam os scripts. A Recuperação do macOS Sonoma e mais novos ('{usb.DEFAULT_LABEL} (dmg)') não abre",
        f"a partição '{usb.DEFAULT_LABEL}' (FAT32) que o Windows grava: lá, 'sh /Volumes/{usb.DEFAULT_LABEL}/...' responde",
        f"'No such file or directory'. Por isso o volume do instalador também leva {' e '.join(scripts)}.",
        "O nome desse volume muda conforme a entrada escolhida no menu do OpenCore ('ls /Volumes' mostra):",
        f"   - pela entrada '{media_volume}' (tela do instalador): /Volumes/Image Volume",
        f"     (nessa tela a partição '{usb.DEFAULT_LABEL}' também abre);",
        f"   - pela Recuperação '{usb.DEFAULT_LABEL} (dmg)': /Volumes/{media_volume}",
        "Por exemplo, na tela do instalador:",
        f"       sh \"/Volumes/Image Volume/{installer.SCRIPT_NAME}\"",
        "",
    ]
    if has_recovery:
        lines += [
            f"Plano B, se o instalador disser 'danificado' ('damaged') ou a entrada '{media_volume}' não iniciar:",
            "abra Utilitários > Terminal e rode o instalar.sh como acima, sempre com as aspas:",
            f"       sh \"/Volumes/Image Volume/{installer.SCRIPT_NAME}\"       (tela do instalador)",
            f"       sh \"/Volumes/{media_volume}/{installer.SCRIPT_NAME}\"       (Recuperação)",
            "O script acerta a data do Mac (com a data errada o instalador se diz 'danificado') e abre o",
            "instalador a partir do pendrive. Até o macOS Ventura, também funciona:",
            f"       sh /Volumes/{usb.DEFAULT_LABEL}/{installer.SCRIPT_NAME}",
            "",
        ]
    return "\n".join(lines)


def _readme_text(request: Request, build: BuildResult, full: installer.FullInstaller, on_usb: bool, kit: dict = None,
                 label: str = usb.DEFAULT_LABEL, has_recovery: bool = False) -> str:
    system = request.release.name if request.release else "(somente OpenCore)"
    lines = [
        "Pendrive criado no Windows com OpenCore Legacy Patcher",
        "=======================================================",
        f"Modelo do Mac: {build.model}",
        f"OpenCore {build.opencore_version} / OpenCore Legacy Patcher {build.patcher_version}",
        f"Sistema: {full.title if full else system}",
        "",
        "No Mac:",
        "1. Conecte o pendrive, ligue o Mac segurando a tecla Option (Alt) e escolha 'EFI Boot'.",
        f"2. No menu do OpenCore, escolha '{usb.DEFAULT_LABEL} (dmg)': é a Recuperação do macOS.",
        "3. Abra o Utilitário de Disco, mostre todos os dispositivos e apague o disco interno em APFS,",
        "   com Mapa de Partição GUID e o nome 'Macintosh HD'. Isso apaga o Mac inteiro.",
    ]
    if full:
        source = "O instalador completo é copiado do pendrive; o Mac não precisa de internet." if on_usb else \
                 f"O instalador completo ({full.size / 2 ** 30:.1f} GB) é baixado da Apple; conecte o Mac à internet antes."
        lines += [
            "4. Feche o Utilitário de Disco, abra Utilitários > Terminal e digite:",
            f"       sh /Volumes/{usb.DEFAULT_LABEL}/{installer.SCRIPT_NAME}",
            f"   {source}",
            "   O script também acerta a data do Mac se ela estiver errada (com a data errada o",
            "   instalador diz que está 'danificado'/'damaged').",
            "   Deixe o Terminal aberto; a janela do instalador abre sozinha. Escolha 'Macintosh HD'.",
        ]
    else:
        lines += [
            "4. Feche o Utilitário de Disco e escolha 'Reinstalar o macOS'.",
            "   O instalador é baixado da Apple pela internet (cerca de 13 a 17 GB).",
        ]
    lines += [
        "5. Sempre que o Mac reiniciar durante a instalação, segure Option, escolha 'EFI Boot'",
        "   e, no menu do OpenCore, a entrada 'macOS Installer'.",
    ]
    # Only the script hands the package list to Apple's installer in this mode
    lines += _post_install(6, kit if full else {**(kit or {}), "auto": None}, build.auto_patch, label, has_recovery)
    if full:
        example = datetime.datetime.now(datetime.timezone.utc).replace(hour=12, minute=0)
        lines += [
            "Se mesmo assim aparecer 'danificado' ('damaged'): feche o instalador, volte ao Terminal,",
            "confira a data com o comando  date  e rode o script forçando a data de hoje",
            f"(mês dia hora minuto ano, horário UTC), por exemplo para {example:%d/%m/%Y} 12:00:",
            f"       DATA={example:%m%d%H%M%Y} sh /Volumes/{usb.DEFAULT_LABEL}/{installer.SCRIPT_NAME}",
            "",
        ]
    return "\n".join(lines)   # written in text mode, which turns these into CRLF on Windows


def write_readme(root: Path, request: Request, build: BuildResult, full: installer.FullInstaller = None, full_on_usb: bool = False,
                 media: dict = None, has_recovery: bool = False, kit: dict = None, label: str = usb.DEFAULT_LABEL) -> None:
    """LEIA-ME.txt with the steps for the Mac, matching what is on the drive."""
    if media is not None:
        text = _readme_direct(request, build, full, media["volume"], has_recovery, kit, label)
    else:
        text = _readme_text(request, build, full, full_on_usb, kit, label, has_recovery)
    (Path(root) / README_NAME).write_text(text, encoding="utf-8-sig")


def stage(root: Path, request: Request, build: BuildResult, image: recovery.RecoveryImage, full: installer.FullInstaller = None,
          full_on_usb: bool = False, progress=None, cancel: threading.Event = None, media: dict = None,
          label: str = usb.DEFAULT_LABEL) -> None:
    """
    Copies OpenCore (and the Recovery) onto 'root', which is the top of a FAT32
    volume or a plain folder. Only the entries this tool owns are replaced.

    Parameters:
        media: in "direct" mode, {'volume': installer volume name, 'image_size': size of its SharedSupport.dmg}
    """
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)

    free = shutil.disk_usage(root).free
    needed = _needed_bytes(build, image)
    reclaim = sum(item.stat().st_size for name in ("EFI/OC", "System", recovery.RECOVERY_FOLDER_NAME) for item in (root / name).rglob("*") if item.is_file())
    if needed > free + reclaim:
        raise WorkflowError(f"Espaço insuficiente em {root}: precisa de {needed / 2 ** 20:.0f} MB, há {(free + reclaim) / 2 ** 20:.0f} MB.")

    for stale in ("EFI/OC", "System", "boot.efi"):
        if (root / stale).exists():
            logging.info(f"- Removendo {stale} antigo")
            _remove(root / stale)

    logging.info("- Copiando o OpenCore")
    copied = _copy_tree(build.folder / "EFI" / "OC", root / "EFI" / "OC", cancel)
    if (build.folder / "System").exists():
        copied += _copy_tree(build.folder / "System", root / "System", cancel)
    if (build.folder / "boot.efi").exists():
        _copy_file(build.folder / "boot.efi", root / "boot.efi")
        copied += 1

    if build.bootx64:
        # Same conversion upstream's installer does for its "BOOTx64" option
        logging.info("- Convertendo o lançador para EFI/BOOT/BOOTx64.efi")
        launcher = root / "System" / "Library" / "CoreServices" / "boot.efi"
        if not launcher.exists():
            raise WorkflowError("Este modelo não permite a opção BOOTx64 (lançador especial para tela 5K).")
        _remove(root / "EFI" / "BOOT")
        (root / "EFI" / "BOOT").mkdir(parents=True)
        shutil.move(str(launcher), str(root / "EFI" / "BOOT" / "BOOTx64.efi"))
        _remove(root / "System")

    if build.volume_icon.is_file():
        _copy_file(build.volume_icon, root / ".VolumeIcon.icns")
    logging.info(f"- {copied} arquivos do OpenCore copiados")

    if request.verify:
        _verify_opencore(root, build)

    if image is not None:
        target = root / recovery.RECOVERY_FOLDER_NAME
        if target.exists():
            logging.info(f"- Removendo {recovery.RECOVERY_FOLDER_NAME} antigo")
            _remove(target)
        target.mkdir()
        logging.info(f"- Copiando a Recuperação do {image.release.name} ({image.size / 2 ** 20:.0f} MB)")
        _copy_file(image.chunklist, target / image.chunklist.name)
        report = (lambda done, total: progress("copy", done, total)) if progress else None
        _copy_file(image.image, target / image.image.name, report, cancel)
        if request.verify:
            logging.info("- Relendo a Recuperação gravada para conferir com a assinatura da Apple")
            report = (lambda done, total: progress("verify", done, total)) if progress else None
            try:
                recovery.verify_image(target / image.image.name, target / image.chunklist.name, report, cancel)
            except recovery.DownloadCancelled as error:
                raise Cancelled(str(error)) from error
            except recovery.RecoveryError as error:
                raise WorkflowError(f"A cópia no destino saiu corrompida: {error}") from error

    if media is not None:
        if image is not None:
            (root / installer.SCRIPT_NAME).write_bytes(installer.install_script(full, usb.DEFAULT_LABEL, media["image_size"]))
            logging.info(f"- Script {installer.SCRIPT_NAME} gravado (plano B, pela Recuperação)")
    elif full is not None:
        (root / installer.SCRIPT_NAME).write_bytes(installer.install_script(full, usb.DEFAULT_LABEL))
        logging.info(f"- Script {installer.SCRIPT_NAME} gravado (abre o instalador completo pela Recuperação)")
    if build.auto_patch:
        names = postinstall.write_scripts(root, label)
        logging.info(f"- Scripts {' e '.join(names)} gravados (patches de sistema com o macOS já ligado)")
    # run() writes it again once it knows which OpenCore Legacy Patcher packages fit on the drive
    write_readme(root, request, build, full, full_on_usb, media, image is not None, label=label)


def _place(source: Path, target: Path, verify: bool, progress=None, cancel: threading.Event = None) -> bool:
    """Copies one package when its volume has room for it. True when it is there."""
    size = source.stat().st_size
    if size >= 4 * 2 ** 30:
        return False    # FAT32 cannot hold it; no package of ours comes close
    volume = Path(target.anchor)
    reclaim = target.stat().st_size if target.is_file() else 0
    if shutil.disk_usage(volume).free + reclaim < size + 16 * 2 ** 20:
        return False

    if target.exists():
        _remove(target)
    logging.info(f"- Copiando {source.name} ({size / 2 ** 20:.0f} MB) para {target.parent}")
    digest = hashlib.sha256()
    report = (lambda done, total: progress("copy", done, total)) if progress else None
    _copy_file(source, target, report, cancel, digest)
    if verify:
        report = (lambda done, total: progress("verify", done, total)) if progress else None
        if _hash(target, "sha256", report, cancel) != digest.hexdigest():
            raise WorkflowError(f"{target} saiu corrompido no pendrive. Tente de novo ou use outro pendrive.")
        logging.info(f"- {source.name} conferido (SHA-256)")
    return True


def stage_patcher(places: list, app_package: Path = None, auto_package: Path = None, verify: bool = True,
                  progress=None, cancel: threading.Event = None) -> dict:
    """
    Puts OpenCore Legacy Patcher's packages on the drive, where they fit.

    Parameters:
        places:       [(root of a volume, name the Mac shows for it), ...]; the
                      volume OpenCore is on comes first
        app_package:  OpenCore-Patcher.pkg, for the top of a volume (first choice: OpenCore's)
        auto_package: AutoPkg-Assets.pkg, for Library/Packages (first choice: the
                      roomier data volume); instalar.sh finds it on any volume

    Returns:
        dict: {'auto': name of the volume holding AutoPkg-Assets.pkg or None, 'app': same for OpenCore-Patcher.pkg}
    """
    kit = {"auto": None, "app": None}
    if auto_package is not None:
        for root, name in reversed(places):
            if _place(auto_package, Path(root) / patcherpkg.PACKAGES_FOLDER / patcherpkg.AUTO_PACKAGE, verify, progress, cancel):
                kit["auto"] = name
                break
        else:
            logging.info(f"- Sem espaço no pendrive para {patcherpkg.AUTO_PACKAGE}: a pós-instalação fica manual")
    if app_package is not None:
        for root, name in places:
            if _place(app_package, Path(root) / patcherpkg.APP_PACKAGE, verify, progress, cancel):
                kit["app"] = name
                break
        else:
            logging.info(f"- Sem espaço no pendrive para {patcherpkg.APP_PACKAGE}: baixe o OpenCore Legacy Patcher no próprio Mac")
    return kit


def _patcher_packages(builder: Builder, names: list, progress=None, cancel: threading.Event = None) -> dict:
    """
    Local copies of OpenCore Legacy Patcher's packages, by name. A package that
    cannot be had is left out with a warning: the drive is still useful without it.
    """
    constants = builder.upstream.constants.Constants()
    packages = patcherpkg.PatcherPackages(constants.patcher_version, constants.repo_link, builder.upstream.source_dir, builder.work_dir)
    if packages.offline is not None:
        logging.info(f"- Sem acesso à lista de versões no GitHub ({packages.offline}); vale só o que já está neste computador")
    found = {}
    for name in names:
        try:
            found[name] = packages.get(name, progress, cancel)
        except patcherpkg.Cancelled as error:
            raise Cancelled(str(error)) from error
        except patcherpkg.PackageError as error:
            logging.info(f"- AVISO: {error}")
            logging.info(f"- O pendrive será criado sem {name}")
    return found


def stage_installer(root: Path, package: Path, full: installer.FullInstaller, verify: bool = True, progress=None, cancel: threading.Event = None) -> None:
    """Copies InstallAssistant.pkg onto the exFAT volume and reads it back."""
    root = Path(root)
    free = shutil.disk_usage(root).free
    if full.size + 16 * 2 ** 20 > free:
        raise WorkflowError(f"Espaço insuficiente em {root}: o instalador tem {full.size / 2 ** 30:.1f} GB e há {free / 2 ** 30:.1f} GB livres.")

    target = root / installer.PACKAGE_NAME
    logging.info(f"- Copiando o instalador do {full.title} ({full.size / 2 ** 30:.1f} GB) para {root}")
    report = (lambda done, total: progress("copy", done, total)) if progress else None
    _copy_file(package, target, report, cancel)
    (root / installer.SCRIPT_NAME).write_bytes(installer.install_script(full, usb.DEFAULT_LABEL))

    if target.stat().st_size != full.size:
        raise WorkflowError("O instalador gravado no pendrive ficou com tamanho errado.")
    if verify:
        logging.info("- Relendo o instalador gravado para conferir com os dados de integridade da Apple")
        report = (lambda done, total: progress("verify", done, total)) if progress else None
        try:
            bad = installer.bad_chunks(target, full, report, cancel)
        except installer.InstallerError as error:
            raise WorkflowError(str(error)) from error
        if bad:
            raise WorkflowError(f"O instalador gravado no pendrive saiu corrompido ({len(bad)} bloco(s) diferentes). Tente de novo ou use outro pendrive.")
        logging.info("- Instalador conferido" if bad is not None else "- Sem dados de integridade da Apple; só o tamanho foi conferido")


def _verify_opencore(root: Path, build: BuildResult) -> None:
    """Every OpenCore file read back from the destination must match the build."""
    mismatches = []
    pairs = [(build.folder / "EFI" / "OC", root / "EFI" / "OC")]
    if not build.bootx64 and (build.folder / "System").exists():
        pairs.append((build.folder / "System", root / "System"))
    checked = 0
    for source_root, target_root in pairs:
        for source in source_root.rglob("*"):
            if not source.is_file():
                continue
            target = target_root / source.relative_to(source_root)
            checked += 1
            if not target.is_file() or _hash(source) != _hash(target):
                mismatches.append(str(target))
    if mismatches:
        raise WorkflowError(f"{len(mismatches)} arquivo(s) do OpenCore não conferem no destino, ex.: {mismatches[0]}")
    logging.info(f"- {checked} arquivos do OpenCore conferidos (SHA-256)")


def run(request: Request, builder: Builder = None, progress=None, cancel: threading.Event = None) -> Path:
    """
    Full pipeline. Returns the root the boot files were written to.

    Parameters:
        progress: callable(stage, done, total) with stage in 'download', 'verify', 'copy'
    """
    builder = builder or Builder()
    targets = [request.disk is not None, bool(request.volume), request.folder is not None]
    if sum(targets) != 1:
        raise WorkflowError("Escolha exatamente um destino: disco, volume ou pasta.")
    if request.full_installer and request.release is None:
        raise WorkflowError("Escolha uma versão do macOS para incluir o instalador completo.")
    if request.full_installer and request.disk is None:
        raise WorkflowError("O instalador completo precisa de uma partição própria: escolha a opção de formatar o pendrive.")
    mode = resolve_installer_mode(request.release, request.installer_mode)
    needs_direct = request.release is not None and request.release.major >= DIRECT_FROM_MAJOR
    if request.full_installer and needs_direct and mode == "terminal":
        raise WorkflowError(
            f"O modo Terminal não funciona no {request.release.name}: a Recuperação dele não abre as partições "
            "FAT32 e exFAT do pendrive. Use o pendrive que inicia direto no instalador (--installer-mode direct)."
        )
    direct = request.full_installer and mode == "direct"
    if direct and request.scheme != "gpt":
        reason = f" O {request.release.name} só instala por esse pendrive." if needs_direct else ""
        raise WorkflowError("O pendrive que inicia direto no instalador usa partições GPT; não combine com MBR." + reason)
    if direct and request.installer_mode == "auto":
        logging.info(f"- {request.release.name}: o pendrive vai iniciar direto no instalador (a Recuperação do "
                     "Sonoma em diante não abre as partições FAT32/exFAT que o modo Terminal usa)")

    install_media = None
    boot_mb = None
    media = None

    # A folder is just the boot files laid out; the packages are for real drives
    wants_packages = request.patcher_packages and request.folder is None
    total = 4 + (1 if request.full_installer else 0) + (1 if wants_packages else 0)
    current = [0]

    def step(title: str) -> None:
        current[0] += 1
        logging.info(f"== {current[0]}/{total} {title} ==")

    step(f"Montando o OpenCore para {request.model}")
    build = builder.build(request.model, request.options or BuildOptions())
    _check(cancel)

    image = None
    full = None
    package = None
    if request.release is not None:
        step(f"Recuperação do {request.release.name}")
        try:
            image = recovery.download_recovery(request.release, builder.work_dir / "Recovery", progress, cancel)
        except recovery.DownloadCancelled as error:
            raise Cancelled(str(error)) from error
        except recovery.RecoveryError as error:
            raise WorkflowError(str(error)) from error
        _check(cancel)

        try:
            if request.full_installer:
                step(f"Instalador completo do {request.release.name}")
                full = installer.find_full_installer(request.release)
                if not direct and usb.data_partition_bytes(request.disk.size) < full.size + 64 * 2 ** 20:
                    raise WorkflowError(
                        f"O pendrive é pequeno para o instalador completo ({full.size / 2 ** 30:.1f} GB): use um de "
                        f"{16 if full.size < 13 * 2 ** 30 else 32} GB ou mais, ou desmarque o instalador completo."
                    )
                package = installer.download_full_installer(full, builder.work_dir / "Installers", progress, cancel)
                window = installer.signing_window(package)
                if window:
                    full.valid_from, full.valid_until = (moment.isoformat() for moment in window)
                    logging.info(f"- Certificados do instalador válidos de {window[0]:%d/%m/%Y} a {window[1]:%d/%m/%Y}; "
                                 f"o {installer.SCRIPT_NAME} acerta a data do Mac se estiver fora disso")
            else:
                # Not carried on the drive, but the script can still fetch it on the Mac
                try:
                    full = installer.find_full_installer(request.release)
                except installer.InstallerError as error:
                    logging.info(f"- Sem script de instalação alternativa ({error})")
        except installer.Cancelled as error:
            raise Cancelled(str(error)) from error
        except installer.InstallerError as error:
            raise WorkflowError(str(error)) from error
    else:
        step("Sem Recuperação do macOS (somente OpenCore)")
    _check(cancel)

    app_package = None
    auto_package = None
    if wants_packages:
        step("Pacotes do OpenCore Legacy Patcher para a pós-instalação")
        names = [patcherpkg.APP_PACKAGE]
        if not build.auto_patch:
            logging.info("- Este modelo não recebe patches depois de instalar: vai só o instalador do app")
        elif full is not None and request.auto_post_install:
            names.append(patcherpkg.AUTO_PACKAGE)
        else:
            logging.info(f"- Patches de sistema: pelo {postinstall.APPLY_SCRIPT_NAME}, com o macOS já ligado")
        found = _patcher_packages(builder, names, progress, cancel)
        app_package = found.get(patcherpkg.APP_PACKAGE)
        auto_package = found.get(patcherpkg.AUTO_PACKAGE)
        _check(cancel)

    auto_on_media = False
    if direct:
        # Read the package now: problems must show up before the drive is erased
        logging.info("- Lendo o instalador para montar o volume de boot")
        try:
            install_media = installmedia.InstallMedia(package)
            script_extras = _media_scripts(builder.work_dir, full, install_media.shared_support_size, build.auto_patch)
            install_media.set_extras(script_extras)
            boot_mb = mediawriter.boot_partition_mb(request.disk.size, install_media.minimum_bytes())
            if auto_package is not None:
                # Same place upstream uses. Not at the cost of the FAT32 partition
                # that holds the fallback Recovery, though: a tight drive goes without.
                install_media.set_extras(script_extras + [(f"{patcherpkg.PACKAGES_FOLDER}/{patcherpkg.AUTO_PACKAGE}", auto_package)])
                try:
                    auto_on_media = mediawriter.boot_partition_mb(request.disk.size, install_media.minimum_bytes()) == boot_mb
                except mediawriter.MediaWriterError:
                    auto_on_media = False
                if not auto_on_media:
                    install_media.set_extras(script_extras)
                    logging.info(f"- Pendrive justo: {patcherpkg.AUTO_PACKAGE} não cabe no volume do instalador; a pós-instalação fica manual")
        except (installmedia.MediaError, mediawriter.MediaWriterError) as error:
            raise WorkflowError(str(error)) from error
        logging.info(f"- {install_media.title}: volume de {install_media.minimum_bytes() / 2 ** 30:.1f} GB"
                     + (f", com {patcherpkg.AUTO_PACKAGE}" if auto_on_media else ""))

    data_root = None
    root_name = usb.DEFAULT_LABEL
    if direct:
        step(f"Formatando {request.disk.describe()} e gravando o instalador")
        try:
            written = mediawriter.create(request.disk, package, boot_mb, usb.DEFAULT_LABEL, request.verify, progress, cancel,
                                         [(target, source) for target, source, _size in install_media.extras])
        except mediawriter.Cancelled as error:
            raise Cancelled(str(error)) from error
        except mediawriter.MediaWriterError as error:
            raise WorkflowError(str(error)) from error
        root = Path(f"{written['boot']}:\\")
        media = {"volume": written["volume"], "image_size": install_media.shared_support_size}
        logging.info(f"- Volume '{written['volume']}' gravado ({written['files']} arquivos); FAT32 do OpenCore em {written['boot']}:")
        if boot_mb < usb.MEDIA_BOOT_PARTITION_MB:
            logging.info("- Pendrive justo: sem espaço para a Recuperação de plano B na partição do OpenCore")
            image = None
    elif request.disk is not None:
        step(f"Formatando {request.disk.describe()}")
        try:
            letters = usb.format_disk(request.disk, request.scheme, usb.DEFAULT_LABEL, usb.DATA_LABEL if package else None)
        except usb.UsbError as error:
            raise WorkflowError(str(error)) from error
        root = Path(f"{letters['boot']}:\\")
        logging.info(f"- Volume FAT32 criado em {letters['boot']}:")
        if package:
            data_root = Path(f"{letters['data']}:\\")
            logging.info(f"- Volume exFAT criado em {letters['data']}:")
    elif request.volume:
        letter = request.volume.strip().rstrip(":\\/").upper()
        match = [(d, p) for d, p in usb.list_fat32_volumes() if p.letter.upper() == letter]
        if not match:
            raise WorkflowError(f"{letter}: não é um volume FAT32 em um disco removível.")
        step(f"Usando o volume {letter}: sem formatar")
        root = Path(f"{letter}:\\")
        root_name = match[0][1].label or "sem nome"
    else:
        root = Path(request.folder)
        step(f"Preparando os arquivos em {root}")
    _check(cancel)

    step("Gravando os arquivos")
    stage(root, request, build, image, full, package is not None, progress, cancel, media, root_name)
    if package and not direct:
        try:
            stage_installer(data_root, package, full, request.verify, progress, cancel)
        except installer.Cancelled as error:
            raise Cancelled(str(error)) from error

    if app_package is not None or auto_package is not None:
        places = [(root, root_name)] + ([(data_root, usb.DATA_LABEL)] if data_root is not None else [])
        # In "direct" mode the package is already inside the installer volume (or did not fit there)
        kit = stage_patcher(places, app_package, None if direct else auto_package, request.verify, progress, cancel)
        if auto_on_media:
            kit["auto"] = media["volume"]
        write_readme(root, request, build, full, package is not None, media, image is not None, kit, root_name)
        if kit["auto"]:
            logging.info("- Pós-instalação automática: o instalador da Apple aplica o OpenCore Legacy Patcher no fim")
    logging.info("")
    logging.info(f"Concluído: {root}")
    return root
