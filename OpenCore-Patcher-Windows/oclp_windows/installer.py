"""
installer.py: the full macOS installer (InstallAssistant.pkg) and the script
that starts it from the Recovery.

Upstream turns InstallAssistant.pkg into a bootable HFS+ volume with Apple's
createinstallmedia, which only exists on macOS. Windows cannot write HFS+, so
the package is carried on an exFAT partition instead and started by hand from
the Recovery's Terminal, the way Apple documents for Macs whose Recovery cannot
download the installer: InstallAssistant.pkg is also a valid disk image, and the
"Install macOS" app shipped in the Recovery runs it when it is placed in
Contents/SharedSupport/SharedSupport.dmg.
"""

import re
import gzip
import json
import zlib
import base64
import time
import socket
import struct
import hashlib
import logging
import datetime
import plistlib
import threading
import http.client
import urllib.error
import urllib.request
import xml.etree.ElementTree as ElementTree

from pathlib import Path
from dataclasses import dataclass, asdict

from . import recovery

CATALOG_URL = "https://swscan.apple.com/content/catalogs/others/index-{}.merged-1.sucatalog.gz"
_LEGACY_CHAIN = "12-10.16-10.15-10.14-10.13-10.12-10.11-10.10-10.9-mountainlion-lion-snowleopard-leopard"
CATALOG_CHAINS = [
    f"26-15-14-13-{_LEGACY_CHAIN}",
    f"15-14-13-{_LEGACY_CHAIN}",
    f"13-{_LEGACY_CHAIN}",
]
USER_AGENT = "Software%20Update"

PACKAGE_NAME = "InstallAssistant.pkg"
SCRIPT_NAME = "instalar.sh"
BLOCK = 4 * 2 ** 20


class InstallerError(Exception):
    pass


class Cancelled(InstallerError):
    pass


@dataclass
class FullInstaller:
    release_key: str
    name: str
    version: str
    build: str
    product: str
    url: str
    size: int
    integrity_url: str      # .integrityDataV1: SHA-256 of every 10 MB chunk (what upstream verifies too)
    valid_from: str = ""    # ISO dates between which every certificate signing the package is valid
    valid_until: str = ""   # (filled in by signing_window once the package is on disk)

    @property
    def title(self) -> str:
        return f"{self.name.rsplit(' ', 1)[0]} {self.version} ({self.build})"


def _der(data: bytes, pos: int) -> tuple:
    """One DER element at 'pos': (tag, content start, content end)."""
    tag, length = data[pos], data[pos + 1]
    pos += 2
    if length & 0x80:
        count = length & 0x7F
        length = int.from_bytes(data[pos:pos + count], "big")
        pos += count
    return tag, pos, pos + length


def _der_time(tag: int, text: str) -> datetime.datetime:
    if tag == 0x17:     # UTCTime, YYMMDDhhmmssZ (years 50-99 are 19xx)
        year = int(text[:2])
        text = str(year + (1900 if year >= 50 else 2000)) + text[2:]
    return datetime.datetime.strptime(text[:14], "%Y%m%d%H%M%S").replace(tzinfo=datetime.timezone.utc)


def certificate_validity(der: bytes) -> tuple:
    """(notBefore, notAfter) of an X.509 certificate."""
    _, pos, _ = _der(der, 0)            # Certificate
    _, pos, _ = _der(der, pos)          # tbsCertificate
    tag, _, end = _der(der, pos)
    if tag == 0xA0:                     # [0] version
        pos = end
    for _ in range(3):                  # serialNumber, signature, issuer
        _, _, pos = _der(der, pos)
    _, pos, _ = _der(der, pos)          # validity
    times = []
    for _ in range(2):
        tag, start, end = _der(der, pos)
        times.append(_der_time(tag, der[start:end].decode("ascii")))
        pos = end
    return times[0], times[1]


def signing_window(package: Path) -> tuple:
    """
    The period in which every certificate that signs the package is valid:
    (latest notBefore, earliest notAfter), or None when it cannot be read.

    Apple's installer checks its signatures against the Mac's clock and calls
    itself "damaged" outside this window; the script uses it to fix the clock.
    """
    try:
        with Path(package).open("rb") as handle:
            header = handle.read(28)
            if header[:4] != b"xar!":
                return None
            _magic, header_size, _version, toc_packed, _toc_size, _checksum = struct.unpack(">4sHHQQI", header)
            handle.seek(header_size)
            toc = ElementTree.fromstring(zlib.decompress(handle.read(toc_packed)))
        windows = [
            certificate_validity(base64.b64decode("".join(node.text.split())))
            for node in toc.iter() if node.tag.endswith("X509Certificate") and node.text
        ]
    except (OSError, ValueError, IndexError, zlib.error, ElementTree.ParseError) as error:
        logging.info(f"- Não foi possível ler os certificados do instalador ({error})")
        return None
    if not windows:
        return None
    return max(start for start, _ in windows), min(end for _, end in windows)


def _create_ipv4_connection(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None, *args, **kwargs):
    """socket.create_connection restricted to IPv4 addresses."""
    host, port = address
    last_error = None
    for family, kind, proto, _name, sockaddr in socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM):
        sock = socket.socket(family, kind, proto)
        try:
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
            return sock
        except OSError as error:
            last_error = error
            sock.close()
    raise last_error or OSError(f"{host} não tem endereço IPv4")


class _IPv4HTTPConnection(http.client.HTTPConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = _create_ipv4_connection


class _IPv4HTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = _create_ipv4_connection


class _IPv4HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_IPv4HTTPConnection, req)


class _IPv4HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_IPv4HTTPSConnection, req, context=self._context)


_IPV4_OPENER = urllib.request.build_opener(_IPv4HTTPHandler(), _IPv4HTTPSHandler())
_network = {"ipv4_only": False}


def _urlopen(request: urllib.request.Request, timeout: int):
    """
    urlopen that can be switched to IPv4 only. Some of Apple's CDN addresses
    reset the TLS handshake from some networks (seen on IPv6: WinError 10054 on
    every try), and urllib never tries the next address once TCP connects.
    """
    if _network["ipv4_only"]:
        return _IPV4_OPENER.open(request, timeout=timeout)
    return urllib.request.urlopen(request, timeout=timeout)


def _connection_failed() -> None:
    """After a failed connection, the next one uses the other address order (system default <-> IPv4 only)."""
    _network["ipv4_only"] = not _network["ipv4_only"]


def _get(url: str, timeout: int = 120, attempts: int = 5) -> bytes:
    """
    GET with retries. Apple's swdist.apple.com sits behind several CDN addresses
    and some of them reset the TLS handshake (WinError 10054), so a single
    failure says nothing about whether the file exists. HTTP 4xx is final.
    """
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(attempts):
        try:
            with _urlopen(request, timeout) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            if error.code < 500 or attempt == attempts - 1:
                raise InstallerError(f"Falha ao acessar {url}: {error}") from error
        except (urllib.error.URLError, OSError, http.client.HTTPException) as error:
            _connection_failed()
            if attempt == attempts - 1:
                raise InstallerError(f"Falha ao acessar {url} ({attempts} tentativas): {error}") from error
        time.sleep(2 ** attempt)


def _version_key(version: str) -> list:
    return [int(part) if part.isdigit() else 0 for part in version.split(".")]


def find_full_installer(release: recovery.MacOSRelease) -> FullInstaller:
    """
    Looks up the newest full installer of a macOS release in Apple's software
    update catalog (same source upstream downloads from).
    """
    products = {}
    last_error = None
    for chain in CATALOG_CHAINS:
        try:
            catalog = plistlib.loads(gzip.decompress(_get(CATALOG_URL.format(chain))))
        except (InstallerError, OSError, ValueError) as error:
            last_error = error
            continue
        for product_id, product in catalog.get("Products", {}).items():
            if product_id not in products and any(package.get("URL", "").endswith(PACKAGE_NAME) for package in product.get("Packages", [])):
                products[product_id] = product
        if products:
            break
    if not products:
        raise InstallerError(f"Não foi possível ler o catálogo de instaladores da Apple ({last_error}).")

    best = None
    unread = []
    for product_id, product in products.items():
        package = next(package for package in product["Packages"] if package["URL"].endswith(PACKAGE_NAME))
        distributions = product.get("Distributions", {})
        distribution = distributions.get("English") or next(iter(distributions.values()), None)
        if not distribution:
            continue
        try:
            text = _get(distribution).decode("utf-8", errors="replace")
        except InstallerError as error:
            unread.append((product_id, error))
            continue
        version = re.search(r"<key>VERSION</key>\s*<string>([^<]+)</string>", text)
        build = re.search(r"<key>BUILD</key>\s*<string>([^<]+)</string>", text)
        if not version or not build:
            continue
        if _version_key(version.group(1))[0] != release.major:
            continue
        candidate = FullInstaller(
            release_key=release.key,
            name=release.name,
            version=version.group(1),
            build=build.group(1),
            product=product_id,
            url=package["URL"],
            size=int(package["Size"]),
            integrity_url=package.get("IntegrityDataURL") or "",
        )
        if best is None or _version_key(candidate.version) > _version_key(best.version):
            best = candidate

    if unread:
        logging.info(f"- {len(unread)} de {len(products)} instaladores do catálogo não puderam ser identificados "
                     f"(falha de conexão com a Apple); o escolhido pode não ser o mais novo")
    if best is None:
        if unread:
            raise InstallerError(
                f"Não foi possível consultar a Apple sobre {len(unread)} dos {len(products)} instaladores do catálogo, "
                f"e nenhum dos outros é do {release.name}. Verifique a internet e tente de novo. "
                f"Último erro: {unread[-1][1]}"
            )
        raise InstallerError(f"A Apple não oferece mais o instalador completo do {release.name} no catálogo.")
    return best


_CHUNKS = {}


def integrity_chunks(installer: FullInstaller) -> list:
    """
    Apple's integrity data for the package: [(chunk length, sha256), ...], or
    None when the catalog offers none. Same CNKL layout as Recovery chunklists.
    """
    if not installer.integrity_url:
        return None
    if installer.integrity_url in _CHUNKS:
        return _CHUNKS[installer.integrity_url]

    data = _get(installer.integrity_url)
    if len(data) < recovery.CHUNKLIST_HEADER.size:
        raise InstallerError("Dados de integridade da Apple truncados.")
    magic, _header_size, _file_version, chunk_method, _signature_method, chunk_count, chunk_offset, _signature_offset = recovery.CHUNKLIST_HEADER.unpack_from(data)
    if magic != b"CNKL" or chunk_method != 1 or chunk_count == 0 or chunk_offset + chunk_count * recovery.CHUNK.size > len(data):
        raise InstallerError("Dados de integridade da Apple em formato inesperado.")
    chunks = [recovery.CHUNK.unpack_from(data, chunk_offset + index * recovery.CHUNK.size) for index in range(chunk_count)]
    if sum(length for length, _ in chunks) != installer.size:
        raise InstallerError("Os dados de integridade da Apple não correspondem ao tamanho do instalador.")

    _CHUNKS[installer.integrity_url] = chunks
    return chunks


def bad_chunks(path: Path, installer: FullInstaller, progress=None, cancel: threading.Event = None, only: list = None) -> list:
    """
    Checks a copy of the package against Apple's integrity data.

    Parameters:
        only: restrict the check to these (index, offset, length) entries

    Returns:
        list of (index, offset, length) for every chunk that does not match;
        None when Apple offers no integrity data for this package
    """
    chunks = integrity_chunks(installer)
    if chunks is None:
        return None

    entries = only
    if entries is None:
        entries = []
        offset = 0
        for index, (length, _) in enumerate(chunks):
            entries.append((index, offset, length))
            offset += length

    bad = []
    done = 0
    total = sum(length for _, _, length in entries)
    with Path(path).open("rb") as handle:
        for index, offset, length in entries:
            if cancel is not None and cancel.is_set():
                raise Cancelled("Cancelado")
            handle.seek(offset)
            data = handle.read(length)
            if len(data) != length or hashlib.sha256(data).digest() != chunks[index][1]:
                bad.append((index, offset, length))
            done += length
            if progress:
                progress(done, total)
    return bad


def _repair(path: Path, installer: FullInstaller, bad: list, cancel: threading.Event = None) -> None:
    """Downloads the damaged chunks again, in place."""
    with Path(path).open("r+b") as handle:
        for _index, offset, length in bad:
            if cancel is not None and cancel.is_set():
                raise Cancelled("Cancelado")
            headers = {"User-Agent": USER_AGENT, "Range": f"bytes={offset}-{offset + length - 1}"}
            for attempt in range(DOWNLOAD_ATTEMPTS):
                try:
                    with _urlopen(urllib.request.Request(installer.url, headers=headers), 120) as response:
                        data = response.read() if response.status == 206 else b""
                    break
                except urllib.error.HTTPError as error:
                    raise InstallerError(f"Falha ao baixar de novo um trecho do instalador: {error}") from error
                except (urllib.error.URLError, OSError, http.client.HTTPException) as error:
                    _connection_failed()
                    if attempt == DOWNLOAD_ATTEMPTS - 1:
                        raise InstallerError(f"Falha ao baixar de novo um trecho do instalador: {error}") from error
                    time.sleep(min(2 ** attempt, 30))
            if len(data) != length:
                raise InstallerError("O servidor da Apple não devolveu o trecho pedido do instalador.")
            handle.seek(offset)
            handle.write(data)


DOWNLOAD_ATTEMPTS = 8  # consecutive failures without a single new byte before giving up


def _download_resuming(installer: FullInstaller, part: Path, report_download=None, cancel: threading.Event = None) -> None:
    """
    Fills `part` up to installer.size, reconnecting with a Range request after
    every refused or dropped connection. Apple's CDN addresses sometimes reset
    the TLS handshake (WinError 10054); a new connection usually lands on a
    healthy one. Gives up after DOWNLOAD_ATTEMPTS failures in a row with no progress.
    """
    failures = 0
    announced = False
    while True:
        offset = part.stat().st_size if part.exists() else 0
        if offset >= installer.size:
            return
        if not announced:
            logging.info(f"- Baixando o instalador do {installer.title} ({installer.size / 2 ** 30:.1f} GB)"
                         + (f", continuando de {offset / 2 ** 30:.1f} GB" if offset else ""))
            announced = True
        headers = {"User-Agent": USER_AGENT}
        if offset:
            headers["Range"] = f"bytes={offset}-"
        start = offset
        try:
            with _urlopen(urllib.request.Request(installer.url, headers=headers), 60) as response:
                if offset and response.status != 206:
                    offset = start = 0
                with part.open("ab" if offset else "wb") as part_file:
                    written = offset
                    while True:
                        if cancel is not None and cancel.is_set():
                            raise Cancelled("Cancelado")
                        block = response.read(2 ** 20)
                        if not block:
                            break
                        part_file.write(block)
                        written += len(block)
                        if report_download:
                            report_download(written, installer.size)
            if written >= installer.size:
                return
            error = "o servidor encerrou a conexão antes do fim"
        except urllib.error.HTTPError as http_error:
            if http_error.code < 500:
                raise InstallerError(f"Falha ao baixar o instalador: {http_error}") from http_error
            error = http_error
        except (urllib.error.URLError, OSError, http.client.HTTPException) as os_error:
            # HTTPException covers IncompleteRead: the server closed cleanly before Content-Length
            error = os_error
            _connection_failed()
        progressed = (part.stat().st_size if part.exists() else 0) > start
        failures = 0 if progressed else failures + 1
        if failures >= DOWNLOAD_ATTEMPTS:
            raise InstallerError(f"Falha ao baixar o instalador ({failures} tentativas seguidas sem progresso): {error}. "
                                 f"Rode de novo para continuar de onde parou.")
        wait = min(2 ** failures, 30)
        logging.info(f"- Conexão com a Apple falhou ({error}); tentando de novo em {wait} s")
        for _ in range(wait):
            if cancel is not None and cancel.is_set():
                raise Cancelled("Cancelado")
            time.sleep(1)


def download_full_installer(installer: FullInstaller, cache_dir: Path, progress=None, cancel: threading.Event = None) -> Path:
    """
    Downloads (or reuses) InstallAssistant.pkg and checks it against the catalog.

    Parameters:
        progress: callable(stage, done, total); stage is 'download' or 'verify'
    """
    folder = Path(cache_dir) / installer.release_key
    folder.mkdir(parents=True, exist_ok=True)
    package = folder / PACKAGE_NAME
    part = folder / (PACKAGE_NAME + ".part")
    metadata = folder / "info.json"

    def report(stage):
        if progress is None:
            return None
        return lambda done, total: progress(stage, done, total)

    previous = json.loads(metadata.read_text(encoding="utf-8")) if metadata.is_file() else {}
    same = previous.get("product") == installer.product and previous.get("url") == installer.url

    if package.is_file() and same and previous.get("verified") and package.stat().st_size == installer.size:
        logging.info(f"- Instalador do {installer.title} já baixado")
        return package

    if not same:
        for stale in (package, part):
            stale.unlink(missing_ok=True)
    metadata.write_text(json.dumps({**asdict(installer), "verified": False}, indent=2), encoding="utf-8")

    if not package.is_file():
        if part.exists() and part.stat().st_size > installer.size:
            part.unlink()
        _download_resuming(installer, part, report("download"), cancel)
        if part.stat().st_size != installer.size:
            raise InstallerError("O download terminou antes do fim do arquivo. Rode de novo para continuar de onde parou.")
        part.rename(package)

    if package.stat().st_size != installer.size:
        package.unlink()
        raise InstallerError("O instalador baixado tem tamanho diferente do catálogo da Apple. Rode de novo para baixar outra vez.")

    logging.info("- Conferindo o instalador bloco a bloco com os dados de integridade da Apple")
    bad = bad_chunks(package, installer, report("verify"), cancel)
    if bad is None:
        logging.info("- A Apple não publica dados de integridade para este instalador; só o tamanho foi conferido")
    elif bad:
        # Fetch only the damaged chunks again instead of throwing 12 GB away
        logging.info(f"- {len(bad)} bloco(s) de {len(integrity_chunks(installer))} não conferem; baixando esses trechos de novo")
        _repair(package, installer, bad, cancel)
        still_bad = bad_chunks(package, installer, None, cancel, only=bad)
        if still_bad:
            raise InstallerError(
                f"{len(still_bad)} bloco(s) do instalador continuam diferentes dos dados de integridade da Apple mesmo depois de baixados de novo. "
                f"O arquivo foi mantido em {package}; apague-o para baixar tudo outra vez."
            )
        logging.info("- Trechos corrigidos")

    metadata.write_text(json.dumps({**asdict(installer), "verified": True}, indent=2), encoding="utf-8")
    logging.info(f"- Instalador do {installer.title} pronto")
    return package


_SCRIPT = r"""#!/bin/sh
# OpenCore Legacy Patcher para Windows
# Abre o instalador completo do @TITLE@ a partir da Recuperacao do pendrive.
#
# No Terminal da Recuperacao (menu Utilitarios > Terminal):
#     sh /Volumes/@BOOT_LABEL@/instalar.sh
# Para instalar em um volume com outro nome:
#     sh /Volumes/@BOOT_LABEL@/instalar.sh "Nome do Volume"
#
# Usa o arquivo InstallAssistant.pkg do pendrive; se ele nao estiver la, baixa da Apple.
# Usa apenas comandos que existem na Recuperacao.

TITLE="@TITLE@"
URL="@URL@"
SIZE="@SIZE@"
PKG_SIZE="@PKG_SIZE@"

fail() {
    echo ""
    echo "ERRO: $*"
    exit 1
}

size_of() {
    # tamanho do arquivo em bytes (vazio se nao existir)
    [ -f "$1" ] || return
    ls -l "$1" 2>/dev/null | (read -r _mode _links _owner _group bytes _rest; echo "$bytes")
}

echo ""
echo "Instalador do $TITLE"
echo "------------------------------------------------------------"

# 0. Data e hora do Mac. O instalador confere as assinaturas da Apple pelo relogio
#    e, com a data errada, diz que esta "danificado" ("damaged"). Mac antigo que
#    ficou com a bateria zerada volta para 2000 e poucos. Fora da faixa abaixo
#    (dia em que o pendrive foi criado .. validade dos certificados do instalador),
#    o relogio e acertado. Para forcar outra data (mes dia hora minuto ano, UTC):
#        DATA=MMDDhhmmAAAA sh /Volumes/@BOOT_LABEL@/instalar.sh
MIN_DAY="@MIN_DAY@"
MAX_DAY="@MAX_DAY@"
SET_DATE="@SET_DATE@"
[ -n "$DATA" ] && SET_DATE="$DATA"
TODAY="$(date -u +%Y%m%d 2>/dev/null)"
case "$TODAY" in
    [12][0-9][0-9][0-9][01][0-9][0-3][0-9]) ;;
    *) TODAY=0 ;;
esac
echo "Data do Mac: $(date -u 2>/dev/null) (UTC)"
if [ -n "$DATA" ] || [ "$TODAY" -lt "$MIN_DAY" ] || [ "$TODAY" -gt "$MAX_DAY" ]; then
    date -u "$SET_DATE" >/dev/null 2>&1 || fail "nao consegui acertar a data. Digite:  date -u $SET_DATE  e rode de novo."
    echo "Data acertada para: $(date -u) (UTC)"
fi

# 1. O "Install macOS" que vem dentro da Recuperacao
STUB=""
for candidate in /Install\ macOS*.app; do
    if [ -d "$candidate" ]; then
        STUB="$candidate"
        break
    fi
done
[ -n "$STUB" ] || fail "nao achei o 'Install macOS' da Recuperacao. Inicie pelo pendrive (EFI Boot > OPENCORE (dmg)) e rode este script no Terminal de la."
APP_NAME="${STUB##*/}"

# 2. Volume de destino
TARGET_NAME="$1"
if [ -z "$TARGET_NAME" ]; then
    TARGET_NAME="Macintosh HD"
    if [ ! -d "/Volumes/$TARGET_NAME" ]; then
        echo "Volumes disponiveis:"
        for volume in /Volumes/*; do
            echo "    ${volume##*/}"
        done
        echo ""
        printf "Digite o nome do volume onde instalar (apagado antes em APFS no Utilitario de Disco): "
        read -r TARGET_NAME
    fi
fi
TARGET="/Volumes/$TARGET_NAME"
[ -d "$TARGET" ] || fail "o volume '$TARGET_NAME' nao existe. Apague o disco interno em APFS no Utilitario de Disco e rode de novo."
( : > "$TARGET/.oclp-gravavel" ) 2>/dev/null || fail "nao consigo gravar em '$TARGET_NAME'. Apague o disco interno em APFS no Utilitario de Disco e rode de novo."
rm -f "$TARGET/.oclp-gravavel"
echo "Destino: $TARGET_NAME"

# 3. Copia de trabalho do instalador no proprio destino
WORK="$TARGET/private/tmp"
APP="$WORK/$APP_NAME"
mkdir -p "$WORK" || fail "nao consegui criar $WORK"
if [ ! -d "$APP" ]; then
    cp -R "$STUB" "$WORK/" || fail "nao consegui copiar '$APP_NAME' para o disco"
fi
mkdir -p "$APP/Contents/SharedSupport" || fail "nao consegui criar a pasta SharedSupport"
IMAGE="$APP/Contents/SharedSupport/SharedSupport.dmg"

# 4. Instalador completo: do pendrive, ou da Apple
WANT="$SIZE"
if [ "$(size_of "$IMAGE")" != "$SIZE" ]; then
    PACKAGE=""
    for candidate in @SOURCE_GLOB@; do
        if [ "$(size_of "$candidate")" = "$SIZE" ]; then
            PACKAGE="$candidate"
            break
        fi
    done

    if [ -n "$PACKAGE" ]; then
        echo "Copiando o instalador do pendrive ($PACKAGE)."
        echo "Sao @SIZE_GB@ GB; leva alguns minutos e nao mostra progresso. Aguarde..."
        cp "$PACKAGE" "$IMAGE" || fail "a copia do pendrive falhou"
    else
        echo "O instalador nao esta no pendrive; baixando da Apple (@SIZE_GB@ GB)."
        echo "Se cair, rode o script de novo: ele continua de onde parou."
        WANT="$PKG_SIZE"
        curl -L -C - --retry 10 --retry-delay 5 -o "$IMAGE" "$URL" || fail "o download falhou. Confira o Wi-Fi e a data (comando: date) e rode de novo."
    fi
fi
[ "$(size_of "$IMAGE")" = "$WANT" ] || fail "o instalador ficou com tamanho errado ($(size_of "$IMAGE") em vez de $WANT bytes). Rode de novo."

# 5. Pos-instalacao automatica. O instalador da Apple aplica, no fim, os pacotes
#    listados neste arquivo; e o que o OpenCore Legacy Patcher original usa para
#    instalar o proprio app e aplicar os patches sem ninguem pedir.
#    Para instalar sem isso: SEM_OCLP=1 sh /Volumes/@BOOT_LABEL@/instalar.sh
LIST="/private/tmp/AdditionalUnwrappedInstallerPackages.plist"
if [ -n "$SEM_OCLP" ]; then
    rm -f "$LIST"
    echo "Pos-instalacao automatica desligada (SEM_OCLP)."
else
    AUTO=""
    for candidate in @AUTO_GLOB@; do
        if [ -f "$candidate" ]; then
            AUTO="$candidate"
            break
        fi
    done
    if [ -n "$AUTO" ]; then
        FOLDER="${AUTO%/*}"
        {
            echo '<?xml version="1.0" encoding="UTF-8"?>'
            echo '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">'
            echo '<plist version="1.0">'
            echo '<array>'
            for name in KDK.pkg MetallibSupportPkg.pkg AutoPkg-Assets.pkg; do
                if [ -f "$FOLDER/$name" ]; then
                    echo "    <string>$FOLDER/$name</string>"
                fi
            done
            echo '</array>'
            echo '</plist>'
        } > "$LIST" 2>/dev/null && echo "O OpenCore Legacy Patcher sera instalado junto com o macOS ($AUTO)."
    fi
fi

# 6. Abre o instalador
LAUNCHER=""
for candidate in "$APP"/Contents/MacOS/InstallAssistant_springboard "$APP"/Contents/MacOS/[Ii]nstall[Aa]ssistant_springboard "$APP"/Contents/MacOS/InstallAssistant; do
    if [ -f "$candidate" ]; then
        LAUNCHER="$candidate"
        break
    fi
done
[ -n "$LAUNCHER" ] || fail "nao achei o programa do instalador dentro de '$APP_NAME'"

echo ""
echo "Abrindo o instalador. DEIXE ESTA JANELA DO TERMINAL ABERTA."
echo "Na janela que abrir, escolha o volume '$TARGET_NAME'."
"$LAUNCHER"
"""


PACKAGE_GLOB = "/Volumes/*/InstallAssistant.pkg"
MEDIA_IMAGE_GLOB = r"/Volumes/*/Install\ macOS*.app/Contents/SharedSupport/SharedSupport.dmg"
AUTO_PACKAGE_GLOB = "/Volumes/*/Library/Packages/AutoPkg-Assets.pkg"     # where patcherpkg/workflow put it, on any volume of the drive


def clock_window(installer: FullInstaller, now: datetime.datetime = None) -> tuple:
    """
    What the script does with the Mac's clock: (MIN_DAY, MAX_DAY, SET_DATE).
    A clock outside [MIN_DAY, MAX_DAY] (YYYYMMDD, UTC) is set to SET_DATE
    (MMDDhhmmYYYY, the format of macOS' date command).
    """
    now = (now or datetime.datetime.now(datetime.timezone.utc)).replace(second=0, microsecond=0)
    start = end = None
    if installer.valid_from and installer.valid_until:
        start = datetime.datetime.fromisoformat(installer.valid_from)
        end = datetime.datetime.fromisoformat(installer.valid_until)
    latest = end - datetime.timedelta(days=1) if end else None

    target = now
    if start is not None and not (start <= now <= latest):
        # Built after the certificates expired: a day safely inside their validity
        target = max(start + datetime.timedelta(days=1), end - datetime.timedelta(days=30))
    return (
        now.strftime("%Y%m%d"),
        latest.strftime("%Y%m%d") if latest else "99991231",
        target.strftime("%m%d%H%M%Y"),
    )


def install_script(installer: FullInstaller, boot_label: str, media_image_size: int = None, now: datetime.datetime = None) -> bytes:
    """
    Shell script for the Recovery's Terminal. ASCII with LF line endings, or sh
    on the Mac rejects it.

    Parameters:
        media_image_size: when the drive carries the installer volume instead of
                          the package, the size of its SharedSupport.dmg; the
                          script then takes the image from that volume
    """
    size = media_image_size or installer.size
    min_day, max_day, set_date = clock_window(installer, now)
    text = (
        _SCRIPT
        .replace("@MIN_DAY@", min_day)
        .replace("@MAX_DAY@", max_day)
        .replace("@SET_DATE@", set_date)
        .replace("@TITLE@", installer.title)
        .replace("@URL@", installer.url)
        .replace("@SIZE_GB@", f"{size / 2 ** 30:.1f}")
        .replace("@PKG_SIZE@", str(installer.size))
        .replace("@SIZE@", str(size))
        .replace("@SOURCE_GLOB@", MEDIA_IMAGE_GLOB if media_image_size else PACKAGE_GLOB)
        .replace("@AUTO_GLOB@", AUTO_PACKAGE_GLOB)
        .replace("@BOOT_LABEL@", boot_label)
    )
    return text.replace("\r\n", "\n").encode("ascii")
