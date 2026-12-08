"""
builder.py: builds the OpenCore EFI for a given Mac model using the upstream builder.

Follows the same path the upstream GUI takes when "Target Model" is changed in
Settings: GenerateDefaults(model, host_is_target=False) followed by
BuildOpenCore(model). No hardware of the Windows PC is ever probed.
"""

import shutil
import logging
import plistlib

from pathlib import Path
from dataclasses import dataclass

from . import compat


@dataclass
class BuildOptions:
    verbose: bool = False           # -v boot argument (text boot, useful to diagnose)
    debug_opencore: bool = False    # OpenCore DEBUG build + logging
    debug_kexts: bool = False       # DEBUG kexts
    show_picker: bool = True        # show OpenCore's boot picker
    picker_timeout: int = 5         # seconds before the default entry boots
    bootx64: bool = False           # EFI/BOOT/BOOTx64.efi instead of System/Library/CoreServices/boot.efi
    show_recovery: bool = True      # HideAuxiliary=False so the Recovery entry is listed right away


@dataclass
class BuildResult:
    model: str
    folder: Path            # .../Build-Folder/OpenCore-Build
    config_path: Path
    opencore_version: str
    patcher_version: str
    sip_enabled: bool
    kexts: list
    bootx64: bool
    volume_icon: Path       # .VolumeIcon.icns upstream copies next to OpenCore on USB drives
    auto_patch: bool = False  # AutoPkgInstaller.kext is enabled: this Mac gets root patches after installing


class Builder:

    def __init__(self, source_dir: Path = None, work_dir: Path = None) -> None:
        self.work_dir = Path(work_dir) if work_dir else compat.default_work_dir()
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.upstream = compat.load_upstream(source_dir, self.work_dir / "Settings")

    # Model data

    def supported_models(self) -> list:
        """Models OpenCore Legacy Patcher supports, in upstream's order."""
        return list(self.upstream.model_array.SupportedSMBIOS)

    def marketing_name(self, model: str) -> str:
        entry = self.upstream.smbios_data.smbios_dictionary.get(model, {})
        return entry.get("Marketing Name", "")

    def model_summary(self, model: str) -> dict:
        """Facts about a model that matter when choosing which macOS to install."""
        upstream = self.upstream
        entry = upstream.smbios_data.smbios_dictionary.get(model)
        if entry is None:
            return {}

        probe = upstream.device_probe
        wifi = entry.get("Wireless Model")
        legacy_wifi = wifi in (
            probe.Broadcom.Chipsets.AirPortBrcm4331,
            probe.Broadcom.Chipsets.AirPortBrcm43224,
            probe.Atheros.Chipsets.AirPortAtheros40,
        )
        modern_wifi = wifi in (
            probe.Broadcom.Chipsets.AirPortBrcm4360,
            probe.Broadcom.Chipsets.AirportBrcmNIC,
        )

        try:
            cpu = upstream.cpu_data.CPUGen(entry["CPU Generation"]).name.replace("_", " ").title()
        except (KeyError, ValueError):
            cpu = ""

        return {
            "marketing_name": entry.get("Marketing Name", ""),
            "max_native_os": upstream.os_data.os_conversion.convert_kernel_to_marketing_name(int(entry["Max OS Supported"])),
            "max_native_kernel": int(entry["Max OS Supported"]),
            "cpu_generation": cpu,
            "legacy_wifi": legacy_wifi,
            "modern_wifi": modern_wifi,
            "has_ethernet": entry.get("Ethernet Chipset") is not None,
        }

    # Build

    def new_constants(self):
        constants = self.upstream.constants.Constants()
        constants.current_path = self.work_dir                      # Build-Folder lives in the (short) work dir
        constants.computer = self.upstream.device_probe.Computer()  # empty: nothing is probed on Windows
        constants.gui_mode = True
        constants.cli_mode = False
        # What upstream's app sets on start. The only thing it changes in a build is
        # AutoPkgInstaller.kext, which makes Apple's installer apply the packages in
        # /Library/Packages of the installer drive (see patcherpkg.py).
        constants.wxpython_variant = True
        constants.recovery_status = False
        constants.launcher_binary = "python"
        constants.launcher_script = str(Path(__file__))
        return constants

    def build(self, model: str, options: BuildOptions = None) -> BuildResult:
        options = options or BuildOptions()
        upstream = self.upstream

        if model not in upstream.smbios_data.smbios_dictionary:
            raise ValueError(f"Modelo desconhecido: {model}")
        if model not in upstream.model_array.SupportedSMBIOS:
            raise ValueError(f"{model} não está na lista de modelos suportados pelo OpenCore Legacy Patcher")

        if options.bootx64 and "Dual DisplayPort Display" in upstream.smbios_data.smbios_dictionary[model]:
            # Upstream chainloads OpenCore through Apple's diagnostics path on 5K iMacs,
            # which only works with the default launcher location.
            raise ValueError(f"{model} tem tela 5K e exige o lançador padrão; desmarque a opção BOOTx64.")

        constants = self.new_constants()
        constants.custom_model = model
        upstream.defaults.GenerateDefaults(model, False, constants)

        constants.verbose_debug = options.verbose
        constants.opencore_debug = options.debug_opencore
        if options.debug_kexts:
            constants.kext_debug = True
            constants.kext_variant = "DEBUG"
        constants.showpicker = options.show_picker
        constants.oc_timeout = int(options.picker_timeout)
        constants.boot_efi = options.bootx64

        # Upstream wipes OpenCore-Build with ignore_errors; make sure a stale copy
        # from an aborted run cannot leak files into the new EFI.
        if constants.opencore_release_folder.exists():
            shutil.rmtree(constants.opencore_release_folder)
            if constants.opencore_release_folder.exists():
                raise OSError(f"Não foi possível limpar {constants.opencore_release_folder}")

        upstream.build.BuildOpenCore(model, constants)

        config_path = Path(constants.plist_path)
        if options.show_recovery:
            self._show_auxiliary_entries(config_path)

        with config_path.open("rb") as config_file:
            config = plistlib.load(config_file)

        return BuildResult(
            model=model,
            folder=Path(constants.opencore_release_folder),
            config_path=config_path,
            opencore_version=constants.opencore_version,
            patcher_version=constants.patcher_version,
            sip_enabled=constants.sip_status,
            kexts=[kext["BundlePath"] for kext in config["Kernel"]["Add"]],
            bootx64=bool(constants.boot_efi),
            volume_icon=Path(constants.icon_path_external),
            auto_patch=any(kext.get("BundlePath") == "AutoPkgInstaller.kext" and kext.get("Enabled") for kext in config["Kernel"]["Add"]),
        )

    @staticmethod
    def _show_auxiliary_entries(config_path: Path) -> None:
        """
        The USB only carries a Recovery image, which OpenCore classifies as an
        auxiliary entry (hidden until Space is pressed). List it up front.
        """
        with config_path.open("rb") as config_file:
            config = plistlib.load(config_file)
        if config["Misc"]["Boot"].get("HideAuxiliary") is False:
            return
        logging.info("- Exibindo a Recuperação do macOS direto no menu do OpenCore (HideAuxiliary = False)")
        config["Misc"]["Boot"]["HideAuxiliary"] = False
        with config_path.open("wb") as config_file:
            plistlib.dump(config, config_file, sort_keys=True)
