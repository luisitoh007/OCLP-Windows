"""
recovery.py: downloads the macOS Recovery image (BaseSystem) from Apple.

Same protocol Macs use for Internet Recovery, as implemented by OpenCorePkg's
macrecovery.py (acidanthera, BSD-3-Clause):
https://github.com/acidanthera/OpenCorePkg/tree/master/Utilities/macrecovery

The image lands in a 'com.apple.recovery.boot' folder, which OpenCore boots
straight from a FAT32 volume. Both the chunklist signature (Apple's key) and
every chunk of the image are verified.
"""

import json
import time
import random
import string
import struct
import hashlib
import logging
import threading
import urllib.error
import urllib.request

from pathlib import Path
from dataclasses import dataclass
from urllib.parse import urlparse

RECOVERY_FOLDER_NAME = "com.apple.recovery.boot"

MLB_ZERO = "00000000000000000"

TYPE_SID = 16
TYPE_K = 64
TYPE_FG = 64

INFO_PRODUCT = "AP"
INFO_IMAGE_LINK = "AU"
INFO_IMAGE_HASH = "AH"
INFO_IMAGE_SESS = "AT"
INFO_SIGN_LINK = "CU"
INFO_SIGN_HASH = "CH"
INFO_SIGN_SESS = "CT"
INFO_REQUIRED = [INFO_PRODUCT, INFO_IMAGE_LINK, INFO_IMAGE_HASH, INFO_IMAGE_SESS, INFO_SIGN_LINK, INFO_SIGN_HASH, INFO_SIGN_SESS]

RECOVERY_HOST = "osrecovery.apple.com"
USER_AGENT = "InternetRecovery/1.0"

# Apple's EFI ROM public key, used to sign recovery chunklists
APPLE_EFI_ROM_PUBLIC_KEY_1 = 0xC3E748CAD9CD384329E10E25A91E43E1A762FF529ADE578C935BDDF9B13F2179D4855E6FC89E9E29CA12517D17DFA1EDCE0BEBF0EA7B461FFE61D94E2BDF72C196F89ACD3536B644064014DAE25A15DB6BB0852ECBD120916318D1CCDEA3C84C92ED743FC176D0BACA920D3FCF3158AFF731F88CE0623182A8ED67E650515F75745909F07D415F55FC15A35654D118C55A462D37A3ACDA08612F3F3F6571761EFCCBCC299AEE99B3A4FD6212CCFFF5EF37A2C334E871191F7E1C31960E010A54E86FA3F62E6D6905E1CD57732410A3EB0C6B4DEFDABE9F59BF1618758C751CD56CEF851D1C0EAA1C558E37AC108DA9089863D20E2E7E4BF475EC66FE6B3EFDCF

CHUNKLIST_HEADER = struct.Struct("<4sIBBBxQQQ")
CHUNK = struct.Struct("<I32s")
assert CHUNKLIST_HEADER.size == 0x24
assert CHUNK.size == 0x24


@dataclass(frozen=True)
class MacOSRelease:
    key: str        # CLI name
    name: str       # Display name
    major: int      # 11, 12, ... 26
    kernel: int     # XNU major (upstream's os_data)
    board_id: str   # Board ID whose newest Recovery is this release (OpenCorePkg's boards.json)


# Newest first. With an all-zero MLB and os=latest, Apple returns the newest
# Recovery the given board supports, so each board pins one macOS release.
RELEASES = [
    MacOSRelease("tahoe",    "macOS Tahoe 26",    26, 25, "Mac-CFF7D910A743CAAF"),
    MacOSRelease("sequoia",  "macOS Sequoia 15",  15, 24, "Mac-7BA5B2D9E42DDD94"),
    MacOSRelease("sonoma",   "macOS Sonoma 14",   14, 23, "Mac-827FAC58A8FDFA22"),
    MacOSRelease("ventura",  "macOS Ventura 13",  13, 22, "Mac-B4831CEBD52A0C4C"),
    MacOSRelease("monterey", "macOS Monterey 12", 12, 21, "Mac-E43C1C25D4880AD6"),
    MacOSRelease("big_sur",  "macOS Big Sur 11",  11, 20, "Mac-42FD25EABCABB274"),
]


def release_by_key(key: str) -> MacOSRelease:
    wanted = key.strip().lower().replace(" ", "_").replace("-", "_")
    for release in RELEASES:
        if wanted in (release.key, str(release.major), release.name.lower().replace(" ", "_")):
            return release
    raise ValueError(f"Versão do macOS desconhecida: {key} (opções: {', '.join(r.key for r in RELEASES)})")


class RecoveryError(Exception):
    pass


class DownloadCancelled(RecoveryError):
    pass


def _generate_id(length: int) -> str:
    return "".join(random.choices(string.hexdigits[:16].upper(), k=length))


def _open(url: str, headers: dict, post: dict = None, timeout: int = 60):
    data = None
    if post is not None:
        # Apple expects newline separated key=value pairs, not form encoding
        data = "\n".join(f"{key}={value}" for key, value in post.items()).encode()
    request = urllib.request.Request(url=url, headers=headers, data=data)
    try:
        return urllib.request.urlopen(request, timeout=timeout)
    except urllib.error.HTTPError as error:
        raise RecoveryError(f"O servidor da Apple respondeu {error.code} ({error.reason}) em {url}") from error
    except (urllib.error.URLError, OSError) as error:
        raise RecoveryError(f"Falha de rede ao acessar {url}: {error}") from error


def get_session() -> str:
    headers = {"Host": RECOVERY_HOST, "Connection": "close", "User-Agent": USER_AGENT}
    with _open(f"http://{RECOVERY_HOST}/", headers) as response:
        cookies = response.headers.get_all("Set-Cookie") or []
    for cookie_header in cookies:
        for cookie in cookie_header.split("; "):
            if cookie.startswith("session="):
                return cookie
    raise RecoveryError("O servidor de recuperação da Apple não devolveu uma sessão")


def get_image_info(board_id: str, mlb: str = MLB_ZERO, os_type: str = "latest", session: str = None) -> dict:
    """
    Asks Apple which Recovery image a given board should boot.
    """
    session = session or get_session()
    headers = {
        "Host": RECOVERY_HOST,
        "Connection": "close",
        "User-Agent": USER_AGENT,
        "Cookie": session,
        "Content-Type": "text/plain",
    }
    post = {
        "cid": _generate_id(TYPE_SID),
        "sn": mlb,
        "bid": board_id,
        "k": _generate_id(TYPE_K),
        "fg": _generate_id(TYPE_FG),
        "os": os_type,
    }
    with _open(f"http://{RECOVERY_HOST}/InstallationPayload/RecoveryImage", headers, post) as response:
        output = response.read().decode("utf-8", errors="replace")

    info = {}
    for line in output.split("\n"):
        key, separator, value = line.partition(": ")
        if separator:
            info[key] = value.strip()

    for key in INFO_REQUIRED:
        if key not in info:
            raise RecoveryError(f"Resposta incompleta da Apple para {board_id} (faltou '{key}')")
    return info


def read_chunklist(chunklist_path: Path) -> list:
    """
    Parses a chunklist and checks Apple's RSA signature over it.

    Returns:
        list of (chunk_size, sha256) tuples
    """
    chunks = []
    with Path(chunklist_path).open("rb") as chunklist_file:
        hash_ctx = hashlib.sha256()
        data = chunklist_file.read(CHUNKLIST_HEADER.size)
        if len(data) != CHUNKLIST_HEADER.size:
            raise RecoveryError("Chunklist truncado")
        hash_ctx.update(data)
        magic, header_size, file_version, chunk_method, signature_method, chunk_count, chunk_offset, signature_offset = CHUNKLIST_HEADER.unpack(data)

        if (
            magic != b"CNKL"
            or header_size != CHUNKLIST_HEADER.size
            or file_version != 1
            or chunk_method != 1
            or chunk_count == 0
            or chunk_offset != 0x24
            or signature_offset != chunk_offset + CHUNK.size * chunk_count
        ):
            raise RecoveryError("Chunklist com formato inesperado")

        for _ in range(chunk_count):
            data = chunklist_file.read(CHUNK.size)
            if len(data) != CHUNK.size:
                raise RecoveryError("Chunklist truncado")
            hash_ctx.update(data)
            chunks.append(CHUNK.unpack(data))
        digest = hash_ctx.digest()

        if signature_method != 1:
            # Method 2 is an unsigned (hash only) chunklist: OpenCore refuses to boot it too
            raise RecoveryError("Chunklist sem assinatura digital da Apple")

        data = chunklist_file.read(256)
        if len(data) != 256:
            raise RecoveryError("Assinatura do chunklist truncada")
        signature = int.from_bytes(data, "little")
        plaintext = int(f'0x1{"f" * 404}003031300d060960864801650304020105000420{"0" * 64}', 16) | int.from_bytes(digest, "big")
        if pow(signature, 0x10001, APPLE_EFI_ROM_PUBLIC_KEY_1) != plaintext:
            raise RecoveryError("A assinatura da Apple no chunklist NÃO confere")
        if chunklist_file.read(1) != b"":
            raise RecoveryError("Dados extras após a assinatura do chunklist")

    return chunks


def verify_image(image_path: Path, chunklist_path: Path, progress=None, cancel: threading.Event = None, allow_partial: bool = False) -> int:
    """
    Verifies every chunk of the image against the (signed) chunklist.

    Parameters:
        allow_partial: accept an image that ends on a chunk boundary before the
                       last chunk (used to validate interrupted downloads)

    Returns:
        int: number of verified bytes
    """
    chunks = read_chunklist(chunklist_path)
    total = sum(size for size, _ in chunks)
    verified = 0
    with Path(image_path).open("rb") as image_file:
        for index, (chunk_size, chunk_sha256) in enumerate(chunks, start=1):
            if cancel is not None and cancel.is_set():
                raise DownloadCancelled("Cancelado")
            data = image_file.read(chunk_size)
            if allow_partial and len(data) != chunk_size:
                return verified
            if len(data) != chunk_size:
                raise RecoveryError(f"Imagem incompleta: bloco {index} de {len(chunks)} com tamanho errado")
            if hashlib.sha256(data).digest() != chunk_sha256:
                raise RecoveryError(f"Imagem corrompida: o bloco {index} de {len(chunks)} não confere com o chunklist")
            verified += chunk_size
            if progress:
                progress(verified, total)
        if image_file.read(1) != b"":
            raise RecoveryError("Imagem com dados extras após o último bloco")
    return verified


def _download(url: str, asset_token: str, destination: Path, progress=None, cancel: threading.Event = None, resume: bool = True, limit: int = None) -> int:
    """
    Downloads one asset. Partial data is kept in '<name>.part' and resumed.

    Parameters:
        limit: stop after this many bytes (testing only); the .part file is kept

    Returns:
        int: size of the file on disk
    """
    parsed = urlparse(url)
    part_path = destination.with_name(destination.name + ".part")
    offset = part_path.stat().st_size if (resume and part_path.exists()) else 0

    headers = {
        "Host": parsed.hostname,
        "Connection": "close",
        "User-Agent": USER_AGENT,
        "Cookie": f"AssetToken={asset_token}",
    }
    if offset:
        headers["Range"] = f"bytes={offset}-"

    try:
        response = _open(url, headers, timeout=60)
    except RecoveryError:
        if not offset:
            raise
        # e.g. 416 when the .part file already holds everything; start over
        offset = 0
        headers.pop("Range")
        response = _open(url, headers, timeout=60)

    with response:
        if offset and response.status != 206:
            offset = 0  # server ignored the range
        remaining = int(response.headers.get("Content-Length") or 0)
        total = offset + remaining
        written = offset
        with part_path.open("ab" if offset else "wb") as part_file:
            while True:
                if cancel is not None and cancel.is_set():
                    raise DownloadCancelled("Cancelado")
                if limit is not None and written >= limit:
                    return written
                try:
                    block = response.read(2 ** 20)
                except OSError as error:
                    raise RecoveryError(f"A conexão caiu durante o download ({error}). Rode de novo para continuar de onde parou.") from error
                if not block:
                    break
                part_file.write(block)
                written += len(block)
                if progress:
                    progress(written, total)

    if total and written != total:
        raise RecoveryError("O download terminou antes do fim do arquivo. Rode de novo para continuar de onde parou.")

    if destination.exists():
        destination.unlink()
    part_path.rename(destination)
    return written


@dataclass
class RecoveryImage:
    release: MacOSRelease
    folder: Path            # .../com.apple.recovery.boot
    image: Path
    chunklist: Path
    product: str
    size: int


def find_cached(folder: Path):
    """Returns (image, chunklist) when the folder already holds a complete pair."""
    folder = Path(folder)
    if not folder.is_dir():
        return None
    for image in sorted(folder.glob("*.dmg")):
        chunklist = image.with_suffix(".chunklist")
        if chunklist.is_file():
            return image, chunklist
    return None


def download_recovery(release: MacOSRelease, cache_dir: Path, progress=None, cancel: threading.Event = None) -> RecoveryImage:
    """
    Fetches (or reuses) the Recovery image for a macOS release.

    Parameters:
        cache_dir: per-release folders with 'com.apple.recovery.boot' are kept here
        progress:  callable(stage, done, total); stage is 'download' or 'verify'
    """
    folder = Path(cache_dir) / release.key / RECOVERY_FOLDER_NAME
    folder.mkdir(parents=True, exist_ok=True)
    metadata_path = folder.parent / "info.json"

    def report(stage):
        if progress is None:
            return None
        return lambda done, total: progress(stage, done, total)

    cached = find_cached(folder)
    if cached:
        image, chunklist = cached
        logging.info(f"- {release.name}: Recuperação já baixada, conferindo integridade")
        try:
            size = verify_image(image, chunklist, report("verify"), cancel)
            product = ""
            if metadata_path.is_file():
                product = json.loads(metadata_path.read_text(encoding="utf-8")).get("product", "")
            return RecoveryImage(release, folder, image, chunklist, product, size)
        except DownloadCancelled:
            raise
        except RecoveryError as error:
            logging.info(f"- Cópia em cache inválida ({error}); baixando novamente")
            image.unlink(missing_ok=True)
            chunklist.unlink(missing_ok=True)

    logging.info(f"- Consultando a Apple pela Recuperação do {release.name} ({release.board_id})")
    info = get_image_info(release.board_id, MLB_ZERO, "latest")
    logging.info(f"- Produto {info[INFO_PRODUCT]}")

    chunklist = folder / Path(urlparse(info[INFO_SIGN_LINK]).path).name
    image = folder / Path(urlparse(info[INFO_IMAGE_LINK]).path).name
    for path in (chunklist, image):
        if not path.name or path.suffix.lower() not in (".chunklist", ".dmg"):
            raise RecoveryError(f"Nome de arquivo inesperado devolvido pela Apple: {path.name}")

    # A leftover .part of another product must not be resumed into this one
    previous = json.loads(metadata_path.read_text(encoding="utf-8")) if metadata_path.is_file() else {}
    same_product = previous.get("product") == info[INFO_PRODUCT] and previous.get("image") == image.name
    if not same_product:
        for leftover in folder.glob("*.part"):
            leftover.unlink()
    metadata_path.write_text(json.dumps({
        "release": release.key,
        "board_id": release.board_id,
        "product": info[INFO_PRODUCT],
        "image": image.name,
        "chunklist": chunklist.name,
        "queried": time.strftime("%Y-%m-%d %H:%M:%S"),
    }, indent=2), encoding="utf-8")

    logging.info(f"- Baixando {chunklist.name}")
    _download(info[INFO_SIGN_LINK], info[INFO_SIGN_SESS], chunklist, None, cancel, resume=False)
    chunks = read_chunklist(chunklist)
    expected = sum(size for size, _ in chunks)
    logging.info(f"- Assinatura da Apple conferida; imagem de {expected / 2 ** 20:.0f} MB em {len(chunks)} blocos")

    logging.info(f"- Baixando {image.name}")
    _download(info[INFO_IMAGE_LINK], info[INFO_IMAGE_SESS], image, report("download"), cancel, resume=True)

    logging.info("- Verificando a imagem bloco a bloco")
    try:
        size = verify_image(image, chunklist, report("verify"), cancel)
    except DownloadCancelled:
        raise
    except RecoveryError:
        image.unlink(missing_ok=True)
        raise
    logging.info(f"- Recuperação do {release.name} pronta ({size / 2 ** 20:.0f} MB)")
    return RecoveryImage(release, folder, image, chunklist, info[INFO_PRODUCT], size)
