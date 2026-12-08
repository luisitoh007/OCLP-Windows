"""
compat.py: lets the upstream OpenCore Legacy Patcher sources be imported on Windows.

The upstream package is macOS-only at import time:
  - opencore_legacy_patcher/__init__.py imports the wxPython GUI entry point
  - detections/ioreg.py binds IOKit through PyObjC
  - support/utilities.py imports py_sip_xnu
  - datasets/os_data.py imports curses.ascii (no curses on Windows)
  - support/global_settings.py stores its plist in /Users/Shared

None of that is needed to *build* an EFI for another machine (upstream's own
"build for external model" path never touches the host hardware), so the
macOS-only modules are replaced by inert stand-ins and the sources are used
unmodified.
"""

import os
import sys
import types
import importlib

from pathlib import Path

UPSTREAM_PACKAGE = "opencore_legacy_patcher"


class UpstreamNotFound(Exception):
    pass


def default_work_dir() -> Path:
    """Short path on purpose: kext bundles nest deeply and Windows paths are limited."""
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "OCLP-Windows"


def find_upstream_source(explicit: str = None) -> Path:
    """
    Locates the folder that holds 'opencore_legacy_patcher' and 'payloads'.
    """
    candidates = []
    if explicit:
        candidates.append(Path(explicit))
    if os.environ.get("OCLP_SOURCE"):
        candidates.append(Path(os.environ["OCLP_SOURCE"]))

    tool_dir = Path(__file__).resolve().parent.parent
    candidates.append(tool_dir)
    for parent in (tool_dir.parent, tool_dir.parent.parent):
        candidates.append(parent)
        if parent.is_dir():
            candidates.extend(sorted(p for p in parent.iterdir() if p.is_dir() and p.name.startswith("OpenCore-Legacy-Patcher")))

    for candidate in candidates:
        if (candidate / UPSTREAM_PACKAGE / "constants.py").is_file() and (candidate / "payloads" / "Config" / "config.plist").is_file():
            return candidate.resolve()

    raise UpstreamNotFound(
        "Não encontrei os sources do OpenCore Legacy Patcher (pastas 'opencore_legacy_patcher' e 'payloads'). "
        "Informe o caminho com --source ou pela variável de ambiente OCLP_SOURCE."
    )


def _stub(name: str, **attributes) -> types.ModuleType:
    module = types.ModuleType(name)
    module.__dict__.update(attributes)
    module.__oclp_windows_stub__ = True
    sys.modules[name] = module
    return module


def _unavailable(what: str):
    def _raise(*_args, **_kwargs):
        raise NotImplementedError(f"{what} só existe no macOS")
    return _raise


def _install_stubs() -> None:
    # curses.ascii (only isdigit is imported, and never called)
    try:
        import curses.ascii  # noqa: F401
    except Exception:
        curses_stub = _stub("curses")
        ascii_stub = _stub("curses.ascii", isdigit=lambda c: str(c).isdigit())
        curses_stub.ascii = ascii_stub

    # packaging.version (only used to tell release builds from special builds)
    try:
        import packaging.version  # noqa: F401
    except Exception:
        import re

        class InvalidVersion(ValueError):
            pass

        def parse(value):
            if not re.fullmatch(r"\s*v?\d+(\.\d+)*([abc]|rc|\.?dev|\.?post)?\d*\s*", str(value)):
                raise InvalidVersion(value)
            return tuple(int(x) for x in re.findall(r"\d+", str(value)))

        packaging_stub = _stub("packaging")
        version_stub = _stub("packaging.version", parse=parse, InvalidVersion=InvalidVersion)
        packaging_stub.version = version_stub

    # PyObjC / IOKit bridge used by detections/ioreg.py
    def load_bundle_variables(_bundle, module_globals, variables, *_args, **_kwargs):
        for entry in variables:
            module_globals.setdefault(entry[0], 0)

    _stub("objc", loadBundleFunctions=lambda *_a, **_k: None, loadBundleVariables=load_bundle_variables)
    _stub("CoreFoundation", CFRelease=lambda _obj: None, kCFAllocatorDefault=None)

    class NSBundle:
        @staticmethod
        def bundleWithIdentifier_(_identifier):
            return None

    _stub("Foundation", NSBundle=NSBundle)
    tools_stub = _stub("PyObjCTools")
    conversion_stub = _stub(
        "PyObjCTools.Conversion",
        pythonCollectionFromPropertyList=lambda collection: collection,
        propertyListFromPythonCollection=lambda native: native,
    )
    tools_stub.Conversion = conversion_stub

    # py_sip_xnu (SIP status of the running macOS)
    class SipXnu:
        def get_sip_status(self):
            _unavailable("py_sip_xnu")()

    _stub("py_sip_xnu", SipXnu=SipXnu)


class Upstream:
    """Handle on the upstream modules needed to build an EFI."""

    def __init__(self, source_dir: Path, settings_dir: Path) -> None:
        self.source_dir = Path(source_dir)
        self.settings_dir = Path(settings_dir)

        self.constants = importlib.import_module(f"{UPSTREAM_PACKAGE}.constants")
        self.device_probe = importlib.import_module(f"{UPSTREAM_PACKAGE}.detections.device_probe")
        self.utilities = importlib.import_module(f"{UPSTREAM_PACKAGE}.support.utilities")
        self.global_settings = importlib.import_module(f"{UPSTREAM_PACKAGE}.support.global_settings")
        self.defaults = importlib.import_module(f"{UPSTREAM_PACKAGE}.support.defaults")
        self.build = importlib.import_module(f"{UPSTREAM_PACKAGE}.efi_builder.build")
        self.model_array = importlib.import_module(f"{UPSTREAM_PACKAGE}.datasets.model_array")
        self.smbios_data = importlib.import_module(f"{UPSTREAM_PACKAGE}.datasets.smbios_data")
        self.os_data = importlib.import_module(f"{UPSTREAM_PACKAGE}.datasets.os_data")
        self.cpu_data = importlib.import_module(f"{UPSTREAM_PACKAGE}.datasets.cpu_data")

        self._redirect_global_settings()
        # Upstream clears the terminal (and re-parses sys.argv) before each build
        self.utilities.disable_cls()

    def _redirect_global_settings(self) -> None:
        """/Users/Shared does not exist on Windows; keep the settings plist in our folder."""
        settings_class = self.global_settings.GlobalEnviromentSettings
        if getattr(settings_class, "__oclp_windows_patched__", False):
            return

        settings_dir = self.settings_dir

        def __init__(instance) -> None:
            settings_dir.mkdir(parents=True, exist_ok=True)
            instance.file_name = ".com.dortania.opencore-legacy-patcher.plist"
            instance.global_settings_folder = str(settings_dir)
            instance.global_settings_plist = str(settings_dir / instance.file_name)
            instance._generate_settings_file()

        settings_class.__init__ = __init__
        settings_class.__oclp_windows_patched__ = True


_LOADED = None


def load_upstream(source_dir: Path = None, settings_dir: Path = None) -> Upstream:
    """
    Imports the upstream build modules. Safe to call more than once.
    """
    global _LOADED
    if _LOADED is not None:
        return _LOADED

    source_dir = find_upstream_source(source_dir)
    settings_dir = Path(settings_dir) if settings_dir else default_work_dir() / "Settings"

    _install_stubs()

    # Register the package by hand so its __init__.py (which pulls in the
    # wxPython/macOS GUI) is never executed.
    package = types.ModuleType(UPSTREAM_PACKAGE)
    package.__path__ = [str(source_dir / UPSTREAM_PACKAGE)]
    package.__package__ = UPSTREAM_PACKAGE
    sys.modules[UPSTREAM_PACKAGE] = package

    _LOADED = Upstream(source_dir, settings_dir)
    return _LOADED
