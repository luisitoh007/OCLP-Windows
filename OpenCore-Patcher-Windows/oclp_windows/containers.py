"""
containers.py: read Apple's container formats in place, with the standard
library only.

InstallAssistant.pkg is a chain of containers:

    xar archive
      Payload            pbzx + cpio: the "Install macOS" application
      SharedSupport.dmg  UDIF disk image, stored uncompressed
        HFS+ volume
          <hash>.zip     the macOS update bundle (boot files, Recovery image)

Nothing here extracts the 12 GB to disk: each layer maps reads onto the layer
below, so a few small files can be pulled out of the package directly.
"""

import bz2
import zlib
import lzma
import bisect
import base64
import struct
import hashlib
import plistlib
import xml.etree.ElementTree as ElementTree

from dataclasses import dataclass


class ContainerError(Exception):
    pass


# ---------------------------------------------------------------------------
# Byte sources: anything with .size and .read_at(offset, length)
# ---------------------------------------------------------------------------

class Slice:
    """The window [start, start + size) of a file on disk."""

    def __init__(self, path, start: int = 0, size: int = None) -> None:
        self.handle = open(path, "rb")
        self.start = start
        if size is None:
            self.handle.seek(0, 2)
            size = self.handle.tell() - start
        self.size = size

    def read_at(self, offset: int, length: int) -> bytes:
        length = max(0, min(length, self.size - offset))
        self.handle.seek(self.start + offset)
        return self.handle.read(length)

    def close(self) -> None:
        self.handle.close()


class SourceFile:
    """File-like (read/seek/tell) view of a byte source."""

    def __init__(self, source, start: int = 0, size: int = None) -> None:
        self.source = source
        self.start = start
        self.size = source.size - start if size is None else size
        self.position = 0

    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True

    def tell(self) -> int:
        return self.position

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 0:
            self.position = offset
        elif whence == 1:
            self.position += offset
        else:
            self.position = self.size + offset
        return self.position

    def read(self, length: int = -1) -> bytes:
        if length is None or length < 0:
            length = self.size - self.position
        length = max(0, min(length, self.size - self.position))
        data = self.source.read_at(self.start + self.position, length)
        self.position += len(data)
        return data


# ---------------------------------------------------------------------------
# xar
# ---------------------------------------------------------------------------

@dataclass
class XarMember:
    name: str
    offset: int      # absolute offset in the archive file
    length: int      # stored length
    size: int        # extracted size
    encoding: str

    @property
    def stored(self) -> bool:
        return self.length == self.size and self.encoding in (None, "application/octet-stream")


def xar_members(path) -> dict:
    """Top-level files of a xar archive, by name."""
    with open(path, "rb") as handle:
        header = handle.read(28)
        if len(header) < 28 or header[:4] != b"xar!":
            raise ContainerError(f"{path} não é um arquivo xar (pkg) válido")
        _magic, header_size, _version, toc_packed, _toc_size, _checksum = struct.unpack(">4sHHQQI", header)
        handle.seek(header_size)
        try:
            toc = zlib.decompress(handle.read(toc_packed))
        except zlib.error as error:
            raise ContainerError(f"Índice do pkg corrompido: {error}") from error
    heap = header_size + toc_packed

    members = {}
    root = ElementTree.fromstring(toc)
    for node in root.find("toc").findall("file"):
        data = node.find("data")
        if data is None:
            continue
        encoding = data.find("encoding")
        name = node.findtext("name")
        members[name] = XarMember(
            name=name,
            offset=heap + int(data.findtext("offset")),
            length=int(data.findtext("length")),
            size=int(data.findtext("size")),
            encoding=encoding.get("style") if encoding is not None else None,
        )
    return members


# ---------------------------------------------------------------------------
# UDIF disk images (.dmg)
# ---------------------------------------------------------------------------

class Udif:
    SECTOR = 512

    def __init__(self, source) -> None:
        self.source = source
        koly = source.read_at(source.size - 512, 512)
        if koly[:4] != b"koly":
            raise ContainerError("Imagem de disco sem o rodapé 'koly' (não é um dmg UDIF)")
        self.data_fork_offset, self.data_fork_length = struct.unpack(">QQ", koly[24:40])
        xml_offset, xml_length = struct.unpack(">QQ", koly[216:232])
        try:
            plist = plistlib.loads(source.read_at(xml_offset, xml_length))
        except Exception as error:
            raise ContainerError(f"Tabela de blocos do dmg ilegível: {error}") from error

        self.partitions = []
        for entry in plist["resource-fork"]["blkx"]:
            raw = entry["Data"]
            if isinstance(raw, str):
                raw = base64.b64decode(raw)
            if raw[:4] != b"mish":
                continue
            _first_sector, sector_count, data_offset = struct.unpack(">QQQ", raw[8:32])
            (count,) = struct.unpack(">I", raw[200:204])
            chunks = []
            for index in range(count):
                kind, _comment, sector, sectors, offset, length = struct.unpack(">IIQQQQ", raw[204 + index * 40:244 + index * 40])
                chunks.append((kind, sector, sectors, offset + data_offset, length))
            self.partitions.append({"name": entry.get("CFName") or entry.get("Name") or "", "sectors": sector_count, "chunks": chunks})

    def partition(self, match: str) -> "UdifPartition":
        for part in self.partitions:
            if match in part["name"]:
                return UdifPartition(self, part)
        raise ContainerError(f"O dmg não tem partição '{match}'")


class UdifPartition:
    """One partition of a UDIF image as a byte source."""

    RAW = 0x00000001
    ZERO = (0x00000000, 0x00000002)
    ZLIB = 0x80000005
    BZIP2 = 0x80000006
    SKIP = (0x7FFFFFFE, 0xFFFFFFFF)   # comment and terminator entries

    def __init__(self, image: Udif, part: dict) -> None:
        self.image = image
        self.chunks = [chunk for chunk in part["chunks"] if chunk[0] not in self.SKIP]
        self.starts = [chunk[1] for chunk in self.chunks]
        self.size = part["sectors"] * Udif.SECTOR
        self._cache = (None, None)
        for kind, _sector, _sectors, _offset, _length in self.chunks:
            if kind not in (self.RAW, self.ZLIB, self.BZIP2) + self.ZERO:
                raise ContainerError(f"Compressão de dmg não suportada (tipo {kind:#x})")

    def _unpacked(self, index: int) -> bytes:
        if self._cache[0] == index:
            return self._cache[1]
        kind, _sector, _sectors, offset, length = self.chunks[index]
        packed = self.image.source.read_at(self.image.data_fork_offset + offset, length)
        try:
            data = zlib.decompress(packed) if kind == self.ZLIB else bz2.decompress(packed)
        except (zlib.error, OSError, ValueError) as error:
            raise ContainerError(f"Bloco do dmg corrompido: {error}") from error
        self._cache = (index, data)
        return data

    def read_at(self, offset: int, length: int) -> bytes:
        out = bytearray()
        length = max(0, min(length, self.size - offset))
        while length > 0:
            index = bisect.bisect_right(self.starts, offset // Udif.SECTOR) - 1
            kind, start, sectors, chunk_offset, _chunk_length = self.chunks[index]
            inner = offset - start * Udif.SECTOR
            take = min(length, sectors * Udif.SECTOR - inner)
            if take <= 0:
                raise ContainerError("Tabela de blocos do dmg inconsistente")
            if kind == self.RAW:
                out += self.image.source.read_at(self.image.data_fork_offset + chunk_offset + inner, take)
            elif kind in self.ZERO:
                out += bytes(take)
            else:
                out += self._unpacked(index)[inner:inner + take]
            offset += take
            length -= take
        return bytes(out)


# ---------------------------------------------------------------------------
# HFS+ (read-only)
# ---------------------------------------------------------------------------

_FORK = struct.Struct(">QII" + "II" * 8)

S_IFMT = 0o170000
S_IFDIR = 0o040000
S_IFREG = 0o100000
S_IFLNK = 0o120000


class HfsFork:
    def __init__(self, raw: bytes) -> None:
        fields = _FORK.unpack(raw)
        self.logical = fields[0]
        self.blocks = fields[2]
        self.extents = [(fields[3 + i * 2], fields[4 + i * 2]) for i in range(8) if fields[4 + i * 2]]


@dataclass
class HfsEntry:
    path: str
    name: str
    cnid: int
    parent: int
    is_dir: bool
    mode: int
    uid: int
    gid: int
    size: int = 0
    valence: int = 0
    fork: HfsFork = None

    @property
    def is_symlink(self) -> bool:
        return not self.is_dir and (self.mode & S_IFMT) == S_IFLNK


class HfsVolume:
    """Read-only HFS+ volume over a byte source."""

    def __init__(self, device) -> None:
        self.device = device
        header = device.read_at(1024, 512)
        if len(header) < 512 or header[:2] not in (b"H+", b"HX"):
            raise ContainerError("Volume HFS+ não encontrado (assinatura ausente)")
        self.header = header
        (self.file_count, self.folder_count, self.block_size, self.total_blocks, self.free_blocks) = struct.unpack(">5I", header[32:52])
        self.finder_info = struct.unpack(">8I", header[80:112])
        self.allocation_fork = HfsFork(header[112:192])
        self.extents_fork = HfsFork(header[192:272])
        self.catalog_fork = HfsFork(header[272:352])
        self.attributes_fork = HfsFork(header[352:432])
        self._overflow = None
        self.children = {}      # parent cnid -> {name: raw record}
        self.threads = {}       # cnid -> raw thread record
        self.leaf_keys = []     # (parent, name) in on-disk order
        self.catalog = self.read_fork(self.catalog_fork, 4, special=True)
        for key, record in self._leaves(self.catalog):
            parent = struct.unpack(">I", key[2:6])[0]
            name_length = struct.unpack(">H", key[6:8])[0]
            name = key[8:8 + name_length * 2].decode("utf-16-be")
            self.leaf_keys.append((parent, name))
            if struct.unpack(">h", record[:2])[0] in (1, 2):
                self.children.setdefault(parent, {})[name] = record
            else:
                self.threads[parent] = record

    @staticmethod
    def _leaves(data: bytes):
        node_size = struct.unpack(">H", data[32:34])[0]
        node = struct.unpack(">I", data[24:28])[0]
        seen = set()
        while node:
            if node in seen:
                raise ContainerError("Árvore do catálogo HFS+ com ciclo")
            seen.add(node)
            blob = data[node * node_size:(node + 1) * node_size]
            forward, _backward, kind, _height, count = struct.unpack(">IIbBH", blob[:12])
            if kind != -1:
                raise ContainerError("Nó folha do catálogo HFS+ inválido")
            offsets = struct.unpack(f">{count + 1}H", blob[node_size - 2 * (count + 1):])[::-1]
            for index in range(count):
                record = blob[offsets[index]:offsets[index + 1]]
                key_length = struct.unpack(">H", record[:2])[0]
                split = 2 + key_length
                split += split & 1
                yield record[:2 + key_length], record[split:]
            node = forward

    def _overflow_table(self) -> dict:
        if self._overflow is None:
            table = {}
            if self.extents_fork.logical:
                data = self.read_fork(self.extents_fork, 3, special=True)
                if struct.unpack(">I", data[24:28])[0]:
                    for key, record in self._leaves(data):
                        _length, fork_type, _pad, file_id, start_block = struct.unpack(">HBBII", key[:12])
                        extents = struct.unpack(">16I", record[:64])
                        table.setdefault((file_id, fork_type), []).append(
                            (start_block, [(extents[i * 2], extents[i * 2 + 1]) for i in range(8) if extents[i * 2 + 1]]))
            self._overflow = table
        return self._overflow

    def extents(self, fork: HfsFork, cnid: int, special: bool = False) -> list:
        extents = list(fork.extents)
        if not special and sum(count for _start, count in extents) < fork.blocks:
            for _start, more in sorted(self._overflow_table().get((cnid, 0), [])):
                extents.extend(more)
        return extents

    def read_fork(self, fork: HfsFork, cnid: int, special: bool = False) -> bytes:
        out = bytearray()
        for start, count in self.extents(fork, cnid, special):
            out += self.device.read_at(start * self.block_size, count * self.block_size)
        return bytes(out[:fork.logical])

    def _entry(self, path: str, parent: int, name: str, record: bytes) -> HfsEntry:
        is_dir = struct.unpack(">h", record[:2])[0] == 1
        uid, gid, _admin, _owner, mode, _special = struct.unpack(">IIBBHI", record[32:48])
        entry = HfsEntry(path=path, name=name, cnid=struct.unpack(">I", record[8:12])[0], parent=parent, is_dir=is_dir, mode=mode, uid=uid, gid=gid)
        if is_dir:
            entry.valence = struct.unpack(">I", record[4:8])[0]
        else:
            entry.fork = HfsFork(record[88:168])
            entry.size = entry.fork.logical
        return entry

    @property
    def name(self) -> str:
        return next(iter(self.children.get(1, {})), "")

    def lookup(self, path: str) -> HfsEntry:
        cnid, entry = 2, None
        walked = ""
        for part in [piece for piece in path.split("/") if piece]:
            entries = self.children.get(cnid, {})
            record = entries.get(part)
            if record is None:
                folded = {name.lower(): name for name in entries}
                if part.lower() not in folded:
                    raise ContainerError(f"'{path}' não existe no volume HFS+")
                part = folded[part.lower()]
                record = entries[part]
            walked += "/" + part
            entry = self._entry(walked, cnid, part, record)
            cnid = entry.cnid
        if entry is None:
            raise ContainerError("Caminho vazio")
        return entry

    def listdir(self, path: str) -> list:
        cnid = self.lookup(path).cnid if path.strip("/") else 2
        prefix = "/" + path.strip("/") if path.strip("/") else ""
        return [self._entry(f"{prefix}/{name}", cnid, name, record) for name, record in sorted(self.children.get(cnid, {}).items())]

    def walk(self, path: str = ""):
        """Every entry below 'path', parents before children."""
        for entry in self.listdir(path):
            yield entry
            if entry.is_dir:
                yield from self.walk(entry.path)

    def open(self, path: str) -> "ForkFile":
        entry = self.lookup(path)
        if entry.is_dir:
            raise ContainerError(f"'{path}' é uma pasta")
        return ForkFile(self, entry.fork, entry.cnid)

    def read(self, path: str) -> bytes:
        return self.open(path).read()


class ForkFile:
    """Seekable read-only file over an HFS+ data fork."""

    def __init__(self, volume: HfsVolume, fork: HfsFork, cnid: int) -> None:
        self.volume = volume
        self.size = fork.logical
        self.position = 0
        self.runs = []
        logical = 0
        for start, count in volume.extents(fork, cnid):
            self.runs.append((logical, start * volume.block_size, count * volume.block_size))
            logical += count * volume.block_size
        self.starts = [run[0] for run in self.runs]
        if logical < self.size:
            raise ContainerError("Arquivo HFS+ com menos blocos do que o tamanho declarado")

    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True

    def tell(self) -> int:
        return self.position

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 0:
            self.position = offset
        elif whence == 1:
            self.position += offset
        else:
            self.position = self.size + offset
        return self.position

    def read(self, length: int = -1) -> bytes:
        if length is None or length < 0:
            length = self.size - self.position
        length = max(0, min(length, self.size - self.position))
        out = bytearray()
        while length > 0:
            index = bisect.bisect_right(self.starts, self.position) - 1
            logical, physical, run_length = self.runs[index]
            inner = self.position - logical
            take = min(length, run_length - inner)
            out += self.volume.device.read_at(physical + inner, take)
            self.position += take
            length -= take
        return bytes(out)


# ---------------------------------------------------------------------------
# pbzx, cpio, BXDIFF50
# ---------------------------------------------------------------------------

_XZ_MAGIC = b"\xfd7zXZ\x00"


def pbzx_chunks(handle, packed_length: int):
    """
    Decoded chunks of a pbzx stream that starts at the handle's position and is
    'packed_length' bytes long.
    """
    if handle.read(4) != b"pbzx":
        raise ContainerError("Dados sem o cabeçalho 'pbzx'")
    handle.read(8)  # nominal chunk size
    consumed = 12
    while consumed < packed_length:
        head = handle.read(16)
        if len(head) < 16:
            raise ContainerError("Fluxo pbzx truncado")
        unpacked_size, packed_size = struct.unpack(">QQ", head)
        data = handle.read(packed_size)
        if len(data) != packed_size:
            raise ContainerError("Fluxo pbzx truncado")
        consumed += 16 + packed_size
        if data[:6] == _XZ_MAGIC:
            try:
                data = lzma.decompress(data)
            except lzma.LZMAError as error:
                raise ContainerError(f"Bloco pbzx corrompido: {error}") from error
        if len(data) != unpacked_size:
            raise ContainerError("Bloco pbzx com tamanho inesperado")
        yield data


@dataclass
class CpioEntry:
    path: str
    mode: int
    uid: int
    gid: int
    mtime: int
    data: bytes


def cpio_entries(blob: bytes):
    """Entries of an 'odc' (070707) cpio archive held in memory."""
    position = 0
    while position < len(blob):
        if blob[position:position + 6] != b"070707":
            raise ContainerError("Arquivo cpio em formato inesperado")
        header = blob[position:position + 76]
        mode = int(header[18:24], 8)
        uid = int(header[24:30], 8)
        gid = int(header[30:36], 8)
        mtime = int(header[48:59], 8)
        name_size = int(header[59:65], 8)
        file_size = int(header[65:76], 8)
        position += 76
        name = blob[position:position + name_size - 1].decode("utf-8")
        position += name_size
        data = blob[position:position + file_size]
        position += file_size
        if name == "TRAILER!!!":
            return
        yield CpioEntry(path=name, mode=mode, uid=uid, gid=gid, mtime=mtime, data=data)


class Bxdiff50:
    """
    Apple's BXDIFF50 patch, limited to the "full image" flavour: no control
    section, the whole result stored as one pbzx stream. That is how the
    x86_64 Recovery image is shipped inside the macOS update bundle.
    """

    HEADER = struct.Struct("<8sQQQQ20s")

    def __init__(self, handle, length: int) -> None:
        self.handle = handle
        header = handle.read(self.HEADER.size)
        if len(header) < self.HEADER.size or header[:8] != b"BXDIFF50":
            raise ContainerError("Imagem da Recuperação em formato inesperado (não é BXDIFF50)")
        _magic, _unknown, self.size, control, extra, self.sha1 = self.HEADER.unpack(header)
        if control != 0 or self.HEADER.size + extra != length:
            raise ContainerError("A imagem da Recuperação deste instalador é um patch diferencial, que esta ferramenta não sabe aplicar")
        self.packed = extra

    def chunks(self):
        """Decoded image, checked against the size and SHA-1 of the header."""
        digest = hashlib.sha1()
        total = 0
        for chunk in pbzx_chunks(self.handle, self.packed):
            digest.update(chunk)
            total += len(chunk)
            yield chunk
        if total != self.size or digest.digest() != self.sha1:
            raise ContainerError("A imagem da Recuperação extraída do instalador não confere com a soma da Apple")
