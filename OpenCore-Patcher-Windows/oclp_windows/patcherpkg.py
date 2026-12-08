"""
patcherpkg.py: OpenCore Legacy Patcher's own packages, for the post-install part.

A Mac that needs OpenCore Legacy Patcher is not finished when macOS is on the
disk: the OpenCore-Patcher app still has to put OpenCore on the internal disk
and apply the root patches (graphics, Wi-Fi...). Upstream's installer drive
takes care of that by itself with the two pieces below. This tool carries the
app by default and AutoPkg-Assets.pkg only when asked (Request.auto_post_install):
the root patches are applied with macOS up and running instead, by the scripts
in postinstall.py, which also explains why.

  AutoPkg-Assets.pkg   in /Library/Packages of the drive. Apple's installer
                       applies, once macOS is installed, every package listed
                       in /private/tmp/AdditionalUnwrappedInstallerPackages.plist.
                       AutoPkgInstaller.kext (in the OpenCore the Mac booted
                       from) writes that list when the Mac starts from the
                       installer volume; instalar.sh writes it in the Recovery.
                       The package installs the app, applies the root patches
                       and restarts; at the first login the app offers to
                       install OpenCore on the internal disk.

  OpenCore-Patcher.pkg the ordinary installer of the app, for doing the same
                       by hand, with no internet on the Mac.

Both are assets of the GitHub release the upstream sources belong to and are
checked against the SHA-256 GitHub publishes for them.
"""

import re
import json
import zlib
import hashlib
import logging
import threading
import urllib.error
import urllib.parse
import urllib.request

from pathlib import Path
from dataclasses import dataclass

from . import containers

APP_PACKAGE = "OpenCore-Patcher.pkg"
AUTO_PACKAGE = "AutoPkg-Assets.pkg"
PACKAGES_FOLDER = "Library/Packages"        # where upstream puts AutoPkg-Assets.pkg on the installer volume
AUTO_KEXT = "AutoPkgInstaller.kext"
IDENTIFIERS = {
    APP_PACKAGE: "com.dortania.opencore-legacy-patcher",
    AUTO_PACKAGE: "com.dortania.pkg.AutoPkg-Assets",
}
USER_AGENT = "oclp-windows"
BLOCK = 2 ** 20


class PackageError(Exception):
    pass


class Cancelled(PackageError):
    pass


@dataclass
class Asset:
    name: str
    tag: str
    url: str
    size: int
    sha256: str     # "" when GitHub publishes no digest for the asset


def _check(cancel: threading.Event) -> None:
    if cancel is not None and cancel.is_set():
        raise Cancelled("Cancelado")


def _open(url: str, headers: dict = None, timeout: int = 60):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    return urllib.request.urlopen(request, timeout=timeout)


def _json(url: str):
    """Parsed JSON of a GitHub API page; None when it does not exist."""
    try:
        with _open(url, {"Accept": "application/vnd.github+json"}, 30) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise PackageError(f"O GitHub respondeu {error.code} ao consultar as versões do OpenCore Legacy Patcher.") from error
    except (urllib.error.URLError, OSError, ValueError) as error:
        raise PackageError(f"Falha ao consultar o GitHub: {error}") from error


def api_base(repo_link: str) -> str:
    """https://github.com/owner/name -> https://api.github.com/repos/owner/name"""
    parts = urllib.parse.urlsplit(repo_link)
    if parts.netloc.lower() != "github.com":
        return repo_link.rstrip("/")        # already an API address (tests)
    return f"https://api.github.com/repos/{parts.path.strip('/')}"


def release_tags(version: str, source_dir: Path) -> list:
    """
    Release tags to try, best first. Sources of a pre-release report the plain
    version (3.0.0) while their release is tagged 3.0.0-rc.5; GitHub's source
    archives unpack to 'OpenCore-Legacy-Patcher-<tag>', which gives the tag away.
    """
    tags = [version]
    match = re.fullmatch(r"OpenCore-Legacy-Patcher-v?(.+)", Path(source_dir).name)
    if match and match.group(1) != version and match.group(1).startswith(version):
        tags.insert(0, match.group(1))
    return tags


def _assets(release: dict) -> dict:
    assets = {}
    for item in release.get("assets", []):
        digest = str(item.get("digest") or "")
        assets[item["name"]] = Asset(
            name=item["name"],
            tag=release["tag_name"],
            url=item["browser_download_url"],
            size=int(item["size"]),
            sha256=digest[len("sha256:"):].lower() if digest.startswith("sha256:") else "",
        )
    return assets


def find_release(repo_link: str, version: str, source_dir: Path) -> dict:
    """Assets, by name, of the release that matches the upstream sources in use."""
    base = api_base(repo_link)
    for tag in release_tags(version, source_dir):
        release = _json(f"{base}/releases/tags/{urllib.parse.quote(tag)}")
        if release is not None:
            return _assets(release)

    # Newest first: take the latest release of this version line (3.0.0-rc.x)
    for release in _json(f"{base}/releases?per_page=30") or []:
        tag = str(release.get("tag_name", ""))
        if tag == version or tag.startswith(version + "-"):
            return _assets(release)
    raise PackageError(f"Não encontrei no GitHub a versão {version} do OpenCore Legacy Patcher.")


def identify(path: Path) -> tuple:
    """(package identifier, version) from the Distribution of a .pkg."""
    try:
        member = containers.xar_members(path)["Distribution"]
        with open(path, "rb") as handle:
            handle.seek(member.offset)
            data = handle.read(member.length)
        if not member.stored:
            data = zlib.decompress(data)
        match = re.search(rb'<pkg-ref id="([^"]+)" version="([^"]+)"', data)
        return match.group(1).decode("utf-8"), match.group(2).decode("utf-8")
    except (containers.ContainerError, KeyError, OSError, zlib.error, AttributeError, ValueError) as error:
        raise PackageError(f"{path} não é um pacote do OpenCore Legacy Patcher legível ({error!r}).") from error


def sha256_of(path: Path, progress=None, cancel: threading.Event = None) -> str:
    digest = hashlib.sha256()
    total = Path(path).stat().st_size
    done = 0
    with open(path, "rb") as handle:
        while True:
            _check(cancel)
            block = handle.read(4 * BLOCK)
            if not block:
                break
            digest.update(block)
            done += len(block)
            if progress:
                progress("verify", done, total)
    return digest.hexdigest()


class PatcherPackages:
    """Finds, downloads and checks the packages of one OpenCore Legacy Patcher version."""

    def __init__(self, version: str, repo_link: str, source_dir: Path, work_dir: Path) -> None:
        self.version = version
        self.source_dir = Path(source_dir)
        self.folder = Path(work_dir) / "Packages"
        self.assets = None
        self.offline = None
        try:
            self.assets = find_release(repo_link, version, self.source_dir)
        except PackageError as error:
            self.offline = error

    # Hashing ~1 GB on every run would be a waste: remember what was checked

    def _memo(self) -> dict:
        try:
            return json.loads((self.folder / "verified.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _digest(self, path: Path, progress, cancel) -> str:
        stat = path.stat()
        memo = self._memo()
        entry = memo.get(str(path))
        if entry and entry.get("size") == stat.st_size and entry.get("mtime") == stat.st_mtime_ns:
            return entry["sha256"]
        digest = sha256_of(path, progress, cancel)
        memo[str(path)] = {"size": stat.st_size, "mtime": stat.st_mtime_ns, "sha256": digest}
        self.folder.mkdir(parents=True, exist_ok=True)
        (self.folder / "verified.json").write_text(json.dumps(memo, indent=2), encoding="utf-8")
        return digest

    def _matches(self, path: Path, name: str, asset: Asset, progress, cancel) -> bool:
        """True when a local file is the wanted package, unchanged."""
        try:
            if asset is not None:
                if path.stat().st_size != asset.size:
                    return False
                if asset.sha256 and self._digest(path, progress, cancel) != asset.sha256:
                    return False
                return identify(path)[0] == IDENTIFIERS[name]
            # No release data (offline): the package must at least say it is this version
            return identify(path) == (IDENTIFIERS[name], self.version)
        except (PackageError, OSError):
            return False

    def get(self, name: str, progress=None, cancel: threading.Event = None) -> Path:
        """
        A checked local copy of APP_PACKAGE or AUTO_PACKAGE: one next to the
        upstream sources, one downloaded before, or a fresh download.

        Parameters:
            progress: callable(stage, done, total); stage is 'download' or 'verify'
        """
        asset = self.assets.get(name) if self.assets is not None else None
        cache = self.folder / (asset.tag if asset is not None else self.version)
        for candidate in (cache / name, self.source_dir / name, self.source_dir.parent / name):
            if candidate.is_file() and self._matches(candidate, name, asset, progress, cancel):
                checked = "conferido com o SHA-256 publicado no GitHub" if asset is not None and asset.sha256 else "sem conferência online"
                logging.info(f"- {name} já está em {candidate} ({checked})")
                return candidate

        if self.assets is None:
            raise PackageError(f"{name} não está neste computador e o GitHub não respondeu ({self.offline}).")
        if asset is None:
            raise PackageError(f"A versão {self.version} do OpenCore Legacy Patcher no GitHub não traz o arquivo {name}.")
        return self._download(asset, cache, progress, cancel)

    def _download(self, asset: Asset, folder: Path, progress, cancel) -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / asset.name
        part = folder / (asset.name + ".part")

        offset = part.stat().st_size if part.exists() else 0
        if offset > asset.size:
            part.unlink()
            offset = 0
        if offset < asset.size:
            logging.info(f"- Baixando {asset.name} do OpenCore Legacy Patcher {asset.tag} ({asset.size / 2 ** 20:.0f} MB)"
                         + (f", continuando de {offset / 2 ** 20:.0f} MB" if offset else ""))
            try:
                response = _open(asset.url, {"Range": f"bytes={offset}-"} if offset else None)
            except (urllib.error.URLError, OSError) as error:
                raise PackageError(f"Falha ao baixar {asset.name}: {error}") from error
            with response:
                if offset and response.status != 206:
                    offset = 0
                with part.open("ab" if offset else "wb") as part_file:
                    written = offset
                    while True:
                        _check(cancel)
                        try:
                            block = response.read(BLOCK)
                        except OSError as error:
                            raise PackageError(f"A conexão caiu durante o download de {asset.name} ({error}). Rode de novo para continuar de onde parou.") from error
                        if not block:
                            break
                        part_file.write(block)
                        written += len(block)
                        if progress:
                            progress("download", written, asset.size)
        if part.stat().st_size != asset.size:
            raise PackageError(f"O download de {asset.name} terminou antes do fim. Rode de novo para continuar de onde parou.")

        if asset.sha256:
            if sha256_of(part, progress, cancel) != asset.sha256:
                part.unlink()
                raise PackageError(f"{asset.name} baixado não confere com o SHA-256 publicado no GitHub; o arquivo foi apagado. Rode de novo.")
        if identify(part)[0] != IDENTIFIERS.get(asset.name, ""):
            part.unlink()
            raise PackageError(f"{asset.name} baixado não é o pacote esperado; o arquivo foi apagado.")

        target.unlink(missing_ok=True)
        part.rename(target)
        self._digest(target, None, cancel)      # remembered for the next runs
        logging.info(f"- {asset.name} pronto" + (" (SHA-256 conferido)" if asset.sha256 else " (o GitHub não publica SHA-256 para ele; só o tamanho foi conferido)"))
        return target
