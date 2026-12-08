"""
hfsplus.py: write an HFS+ volume from scratch.

Windows has no HFS+ support, and Apple's bootable installer has to live on an
HFS+ volume. This builds a whole new volume (never modifies an existing one),
which keeps the job simple: every file is one contiguous extent and the catalog
B-tree is generated in one pass from the sorted list of records.

Layout follows Apple's Technical Note TN1150; field conventions (flags, clump
sizes, header node layout) mirror volumes made by Apple's own tools.

    block 0            boot blocks + volume header (at byte 1024)
    allocation file    one bit per block
    extents overflow   empty B-tree (no file has more than one extent)
    attributes         empty B-tree
    catalog            B-tree with every folder, file and thread record
    file data          contiguous, in the order the files were added
    last block         alternate volume header (1024 bytes before the end)

Limits, checked up front: names are ASCII (true for Apple's installer), no hard
links, no resource forks, no extended attributes, no journal.
"""

import os
import time
import struct
import hashlib
import calendar

BLOCK_SIZE = 4096
CATALOG_NODE_SIZE = 8192
EXTENTS_NODE_SIZE = 4096
ATTRIBUTES_NODE_SIZE = 8192

EXTENTS_FILE_BYTES = 2 ** 20
ATTRIBUTES_FILE_BYTES = 2 ** 20
CATALOG_MINIMUM_BYTES = 4 * 2 ** 20

MAC_EPOCH = 2082844800          # seconds from 1904-01-01 to 1970-01-01
ROOT_PARENT_ID = 1
ROOT_FOLDER_ID = 2
FIRST_USER_ID = 16

RECORD_FOLDER = 1
RECORD_FILE = 2
RECORD_FOLDER_THREAD = 3
RECORD_FILE_THREAD = 4

FILE_THREAD_EXISTS = 0x0002
VOLUME_UNMOUNTED = 0x00000100
VOLUME_UNUSED_NODE_FIX = 0x80000000
FINDER_HAS_CUSTOM_ICON = 0x0400

S_IFDIR = 0o040000
S_IFREG = 0o100000
S_IFLNK = 0o120000

WRITE_BLOCK = 4 * 2 ** 20


class HfsError(Exception):
    pass


class Cancelled(HfsError):
    pass


def mac_time(unix_seconds: float) -> int:
    return (int(unix_seconds) + MAC_EPOCH) & 0xFFFFFFFF


def fold(name: str) -> tuple:
    """Sort key HFS+ uses for case-insensitive names (ASCII subset of FastUnicodeCompare)."""
    return tuple(ord(char) + 32 if "A" <= char <= "Z" else ord(char) for char in name)


def _blocks(size: int) -> int:
    return (size + BLOCK_SIZE - 1) // BLOCK_SIZE


def _fork(size: int, start_block: int, clump: int = 0) -> bytes:
    """HFSPlusForkData with a single extent."""
    blocks = _blocks(size)
    extents = [(start_block, blocks)] if blocks else []
    extents += [(0, 0)] * (8 - len(extents))
    return struct.pack(">QII", size, clump, blocks) + b"".join(struct.pack(">II", start, count) for start, count in extents)


class _Node:
    __slots__ = ("kind", "cnid", "parent", "name", "mode", "uid", "gid", "mtime", "size", "source", "target", "children", "start_block", "finder_flags")

    def __init__(self, kind: str, cnid: int, parent, name: str, mode: int, uid: int, gid: int, mtime: float) -> None:
        self.kind = kind            # 'dir', 'file' or 'symlink'
        self.cnid = cnid
        self.parent = parent
        self.name = name
        self.mode = mode & 0o7777
        self.uid = uid
        self.gid = gid
        self.mtime = mtime
        self.size = 0
        self.source = None
        self.target = None
        self.children = {}          # folded name -> _Node
        self.start_block = 0
        self.finder_flags = 0

    @property
    def path(self) -> str:
        parts = []
        node = self
        while node.parent is not None:
            parts.append(node.name)
            node = node.parent
        return "/" + "/".join(reversed(parts))


class VolumeBuilder:
    def __init__(self, name: str, created: float = None) -> None:
        self._check_name(name)
        self.created = time.time() if created is None else created
        self.root = _Node("dir", ROOT_FOLDER_ID, None, name, 0o755, 0, 0, self.created)
        self._next_id = FIRST_USER_ID
        self._nodes = []            # everything but the root, in insertion order
        self._blessed_folder = None
        self._blessed_file = None

    # -- building the tree ---------------------------------------------------

    @staticmethod
    def _check_name(name: str) -> None:
        if not name or len(name) > 255 or not name.isascii() or any(ord(char) < 32 or char in "/:" for char in name):
            raise HfsError(f"Nome não suportado no volume HFS+: {name!r}")

    @staticmethod
    def _parts(path: str) -> list:
        parts = [part for part in path.replace("\\", "/").split("/") if part not in ("", ".")]
        if not parts or ".." in parts:
            raise HfsError(f"Caminho inválido: {path!r}")
        return parts

    def _new(self, kind: str, parent: _Node, name: str, mode: int, uid: int, gid: int, mtime: float) -> _Node:
        self._check_name(name)
        if parent.kind != "dir":
            raise HfsError(f"{parent.path} não é uma pasta")
        if fold(name) in parent.children:
            raise HfsError(f"Nome duplicado no volume HFS+: {parent.path.rstrip('/')}/{name}")
        node = _Node(kind, self._next_id, parent, name, mode, uid, gid, self.created if mtime is None else mtime)
        self._next_id += 1
        parent.children[fold(name)] = node
        self._nodes.append(node)
        return node

    def _parent_of(self, parts: list) -> _Node:
        node = self.root
        for part in parts[:-1]:
            child = node.children.get(fold(part))
            if child is None:
                child = self._new("dir", node, part, 0o755, 0, 0, None)
            node = child
        return node

    def find(self, path: str) -> _Node:
        node = self.root
        for part in self._parts(path):
            node = node.children.get(fold(part))
            if node is None:
                raise HfsError(f"{path} não existe no volume em construção")
        return node

    def add_dir(self, path: str, mode: int = 0o755, uid: int = 0, gid: int = 0, mtime: float = None) -> None:
        parts = self._parts(path)
        parent = self._parent_of(parts)
        existing = parent.children.get(fold(parts[-1]))
        if existing is not None:
            if existing.kind != "dir":
                raise HfsError(f"{path} já existe e não é uma pasta")
            existing.mode, existing.uid, existing.gid = mode & 0o7777, uid, gid
            if mtime is not None:
                existing.mtime = mtime
            return
        self._new("dir", parent, parts[-1], mode, uid, gid, mtime)

    def add_file(self, path: str, size: int, source, mode: int = 0o644, uid: int = 0, gid: int = 0, mtime: float = None) -> None:
        """
        Parameters:
            source: the content as bytes, or a callable returning an iterable of
                    bytes chunks that add up to exactly 'size'
        """
        parts = self._parts(path)
        node = self._new("file", self._parent_of(parts), parts[-1], mode, uid, gid, mtime)
        if isinstance(source, (bytes, bytearray)) and len(source) != size:
            raise HfsError(f"Tamanho declarado de {path} não confere")
        node.size = int(size)
        node.source = source

    def add_symlink(self, path: str, target: str, uid: int = 0, gid: int = 0, mtime: float = None) -> None:
        parts = self._parts(path)
        node = self._new("symlink", self._parent_of(parts), parts[-1], 0o755, uid, gid, mtime)
        node.target = target.encode("utf-8")
        node.size = len(node.target)
        node.source = node.target

    def bless(self, folder: str, file: str) -> None:
        """Marks the folder and boot file the Mac firmware starts from (what 'bless' does)."""
        self._blessed_folder = self.find(folder)
        self._blessed_file = self.find(file)

    def set_custom_icon(self) -> None:
        """Tells Finder and the boot picker to use /.VolumeIcon.icns."""
        self.root.finder_flags |= FINDER_HAS_CUSTOM_ICON

    # -- sizes ---------------------------------------------------------------

    def _files(self) -> list:
        return [node for node in self._nodes if node.kind != "dir"]

    def data_bytes(self) -> int:
        return sum(_blocks(node.size) for node in self._files()) * BLOCK_SIZE

    def _catalog_bytes(self) -> int:
        needed = len(_pack_tree(self._catalog_records())[0]) + 1
        size = max(CATALOG_MINIMUM_BYTES, needed * 2 * CATALOG_NODE_SIZE)
        return (size + 2 ** 20 - 1) // 2 ** 20 * 2 ** 20

    def minimum_bytes(self) -> int:
        """Smallest volume that holds what was added so far (metadata sized for itself)."""
        size = self.data_bytes() + self._catalog_bytes() + EXTENTS_FILE_BYTES + ATTRIBUTES_FILE_BYTES + 2 * BLOCK_SIZE
        return size + _blocks(_blocks(size) // 8 + 1) * BLOCK_SIZE + 2 ** 20

    # -- catalog records -----------------------------------------------------

    def _catalog_records(self) -> list:
        """Sorted (key, data) pairs for the catalog B-tree."""
        entries = []

        def key(parent_id: int, name: str) -> bytes:
            encoded = name.encode("utf-16-be")
            return struct.pack(">HIH", 6 + len(encoded), parent_id, len(name)) + encoded

        def thread(kind: int, parent_id: int, name: str) -> bytes:
            return struct.pack(">hhIH", kind, 0, parent_id, len(name)) + name.encode("utf-16-be")

        def bsd(node: _Node, file_type: int) -> bytes:
            return struct.pack(">IIBBHI", node.uid, node.gid, 0, 0, file_type | node.mode, 1)

        def dates(node: _Node) -> bytes:
            stamp = mac_time(node.mtime)
            return struct.pack(">IIIII", stamp, stamp, stamp, stamp, 0)

        def folder(node: _Node) -> bytes:
            finder = struct.pack(">8sHIH", b"", node.finder_flags, 0, 0)         # DInfo: rect, flags, location, view
            return (struct.pack(">hHII", RECORD_FOLDER, 0, len(node.children), node.cnid) + dates(node) + bsd(node, S_IFDIR)
                    + finder + bytes(16) + struct.pack(">II", 0, 0))

        def file(node: _Node) -> bytes:
            if node.kind == "symlink":
                user_info = b"slnkrhap" + bytes(8)
                file_type = S_IFLNK
            else:
                user_info = bytes(16)
                file_type = S_IFREG
            return (struct.pack(">hHII", RECORD_FILE, FILE_THREAD_EXISTS, 0, node.cnid) + dates(node) + bsd(node, file_type)
                    + user_info + bytes(16) + struct.pack(">II", 0, 0) + _fork(node.size, node.start_block) + bytes(80))

        root = self.root
        entries.append(((ROOT_PARENT_ID, fold(root.name)), key(ROOT_PARENT_ID, root.name), folder(root)))
        entries.append(((ROOT_FOLDER_ID, ()), key(ROOT_FOLDER_ID, ""), thread(RECORD_FOLDER_THREAD, ROOT_PARENT_ID, root.name)))
        for node in self._nodes:
            parent_id = node.parent.cnid
            if node.kind == "dir":
                entries.append(((parent_id, fold(node.name)), key(parent_id, node.name), folder(node)))
                entries.append(((node.cnid, ()), key(node.cnid, ""), thread(RECORD_FOLDER_THREAD, parent_id, node.name)))
            else:
                entries.append(((parent_id, fold(node.name)), key(parent_id, node.name), file(node)))
                entries.append(((node.cnid, ()), key(node.cnid, ""), thread(RECORD_FILE_THREAD, parent_id, node.name)))
        entries.sort(key=lambda entry: entry[0])
        return [(entry[1], entry[2]) for entry in entries]

    # -- writing -------------------------------------------------------------

    def write(self, target, volume_bytes: int, progress=None, cancel=None) -> dict:
        """
        Writes the volume to 'target' (an object with write_at(offset, data) and
        flush()), filling exactly 'volume_bytes'.

        Every write is a whole number of 4096-byte blocks at a block-aligned
        offset, which raw disks require. The primary volume header goes last, so
        an interrupted run leaves nothing that looks like a valid volume.

        Returns:
            dict: {path: (size, sha256 hex)} for every file, as written
        """
        total_blocks = volume_bytes // BLOCK_SIZE
        if total_blocks >= 2 ** 32:
            raise HfsError("Volume grande demais para blocos de 4096 bytes")

        bitmap_blocks = _blocks((total_blocks + 7) // 8)
        catalog_bytes = self._catalog_bytes()

        cursor = 1
        allocation_start = cursor
        cursor += bitmap_blocks
        extents_start = cursor
        cursor += EXTENTS_FILE_BYTES // BLOCK_SIZE
        attributes_start = cursor
        cursor += ATTRIBUTES_FILE_BYTES // BLOCK_SIZE
        catalog_start = cursor
        cursor += catalog_bytes // BLOCK_SIZE

        files = self._files()
        for node in files:
            node.start_block = cursor if node.size else 0
            cursor += _blocks(node.size)
        used_blocks = cursor + 1        # plus the block holding the alternate volume header
        if used_blocks > total_blocks:
            raise HfsError(
                f"O volume de {volume_bytes / 2 ** 30:.2f} GB é pequeno demais: o conteúdo precisa de {used_blocks * BLOCK_SIZE / 2 ** 30:.2f} GB."
            )

        def check() -> None:
            if cancel is not None and cancel():
                raise Cancelled("Operação cancelada")

        # Nothing valid on the volume until the very last write
        target.write_at(0, bytes(BLOCK_SIZE))

        digests = {}
        data_total = sum(node.size for node in files)
        data_done = 0
        for node in files:
            if not node.size:
                digests[node.path] = (0, hashlib.sha256(b"").hexdigest())
                continue
            digest = hashlib.sha256()
            offset = node.start_block * BLOCK_SIZE
            pending = bytearray()
            written = 0
            chunks = [node.source] if isinstance(node.source, (bytes, bytearray)) else node.source()
            for chunk in chunks:
                check()
                digest.update(chunk)
                written += len(chunk)
                if written > node.size:
                    raise HfsError(f"{node.path}: a origem tem mais dados do que o tamanho declarado")
                pending += chunk
                if len(pending) >= WRITE_BLOCK:
                    cut = len(pending) - len(pending) % BLOCK_SIZE
                    target.write_at(offset, bytes(pending[:cut]))
                    offset += cut
                    del pending[:cut]
                data_done += len(chunk)
                if progress:
                    progress(data_done, data_total)
            if written != node.size:
                raise HfsError(f"{node.path}: a origem tem {written} bytes, eram esperados {node.size}")
            if pending:
                pending += bytes(-len(pending) % BLOCK_SIZE)
                target.write_at(offset, bytes(pending))
            digests[node.path] = (node.size, digest.hexdigest())
        check()

        # Allocation bitmap: everything up to the cursor, plus the last block
        bitmap = bytearray(bitmap_blocks * BLOCK_SIZE)
        full, rest = divmod(cursor, 8)
        bitmap[:full] = b"\xff" * full
        if rest:
            bitmap[full] = (0xFF << (8 - rest)) & 0xFF
        last = total_blocks - 1
        bitmap[last // 8] |= 0x80 >> (last % 8)
        target.write_at(allocation_start * BLOCK_SIZE, bytes(bitmap))

        target.write_at(extents_start * BLOCK_SIZE, _btree_file([], EXTENTS_NODE_SIZE, EXTENTS_FILE_BYTES, max_key=10, compare=0, attributes=0x2))
        target.write_at(attributes_start * BLOCK_SIZE, _btree_file([], ATTRIBUTES_NODE_SIZE, ATTRIBUTES_FILE_BYTES, max_key=266, compare=0, attributes=0x6))
        target.write_at(catalog_start * BLOCK_SIZE, _btree_file(self._catalog_records(), CATALOG_NODE_SIZE, catalog_bytes, max_key=516, compare=0xCF, attributes=0x6))

        now = time.time()
        local_created = calendar.timegm(time.localtime(self.created))   # createDate is the only field kept in local time
        identifier = struct.unpack(">II", os.urandom(8))
        blessed_folder = self._blessed_folder.cnid if self._blessed_folder else 0
        blessed_file = self._blessed_file.cnid if self._blessed_file else 0
        header = (
            struct.pack(">2sHI4sI", b"H+", 4, VOLUME_UNMOUNTED | VOLUME_UNUSED_NODE_FIX, b"10.0", 0)
            + struct.pack(">IIII", mac_time(local_created), mac_time(now), 0, mac_time(now))
            + struct.pack(
                ">10I",
                len(files),                                             # fileCount
                sum(1 for node in self._nodes if node.kind == "dir"),   # folderCount (root not counted)
                BLOCK_SIZE,
                total_blocks,
                total_blocks - used_blocks,                             # freeBlocks
                cursor,                                                 # nextAllocation
                65536, 65536,                                           # resource and data clump sizes
                self._next_id,                                          # nextCatalogID
                1,                                                      # writeCount
            )
            + struct.pack(">Q", 1)                                      # encodingsBitmap: MacRoman
            + struct.pack(">8I", blessed_folder, blessed_file, 0, 0, 0, blessed_folder, identifier[0], identifier[1])
            + _fork(bitmap_blocks * BLOCK_SIZE, allocation_start, bitmap_blocks * BLOCK_SIZE)
            + _fork(EXTENTS_FILE_BYTES, extents_start, EXTENTS_FILE_BYTES)
            + _fork(catalog_bytes, catalog_start, catalog_bytes)
            + _fork(ATTRIBUTES_FILE_BYTES, attributes_start, ATTRIBUTES_FILE_BYTES)
            + bytes(80)                                                 # no startup file
        )
        if len(header) != 512:
            raise HfsError("Erro interno: cabeçalho de volume com tamanho errado")

        last_block = bytearray(BLOCK_SIZE)
        last_block[BLOCK_SIZE - 1024:BLOCK_SIZE - 512] = header
        target.write_at(last * BLOCK_SIZE, bytes(last_block))

        first_block = bytearray(BLOCK_SIZE)
        first_block[1024:1536] = header
        target.write_at(0, bytes(first_block))
        target.flush()
        return digests


# ---------------------------------------------------------------------------
# B-tree generation
# ---------------------------------------------------------------------------

_NODE_LEAF = -1
_NODE_INDEX = 0
_NODE_HEADER = 1


def _pack_level(records: list, node_size: int) -> list:
    """Splits records (bytes, each of even length) into nodes, leaving some room in each."""
    limit = node_size - node_size // 8
    nodes = []
    current = []
    used = 14 + 2       # node descriptor and the free-space offset
    for record in records:
        if len(record) & 1:
            raise HfsError("Erro interno: registro de tamanho ímpar")
        need = len(record) + 2
        if 14 + 2 + need > node_size:
            raise HfsError("Erro interno: registro maior que um nó")
        if current and used + need > limit:
            nodes.append(current)
            current = []
            used = 14 + 2
        current.append(record)
        used += need
    if current:
        nodes.append(current)
    return nodes


def _pack_tree(pairs: list, node_size: int = CATALOG_NODE_SIZE) -> tuple:
    """
    Lays sorted (key, data) pairs out as B-tree nodes.

    Returns:
        tuple: (nodes, root number, depth, leaf count); 'nodes' is a list of
               (kind, height, records) and node N of the tree is nodes[N - 1]
    """
    if not pairs:
        return [], 0, 0, 0

    nodes = []
    level = []      # (node number, first key) for the level just built
    for records in _pack_level([key + data for key, data in pairs], node_size):
        nodes.append((_NODE_LEAF, 1, records))
        key_length = struct.unpack(">H", records[0][:2])[0]
        level.append((len(nodes), records[0][:2 + key_length]))
    leaves = len(nodes)

    height = 1
    while len(level) > 1:
        height += 1
        upper = []
        for records in _pack_level([key + struct.pack(">I", number) for number, key in level], node_size):
            nodes.append((_NODE_INDEX, height, records))
            key_length = struct.unpack(">H", records[0][:2])[0]
            upper.append((len(nodes), records[0][:2 + key_length]))
        level = upper
    return nodes, level[0][0], height, leaves


def _btree_file(pairs: list, node_size: int, file_bytes: int, max_key: int, compare: int, attributes: int) -> bytes:
    """A complete B-tree file: header node, then the tree, then free (zeroed) nodes."""
    total_nodes = file_bytes // node_size
    nodes, root, depth, leaves = _pack_tree(pairs, node_size)
    used = len(nodes) + 1
    map_bits = (node_size - 256) * 8
    if used > total_nodes or total_nodes > map_bits:
        raise HfsError("Erro interno: árvore B maior do que o arquivo reservado para ela")

    out = bytearray(file_bytes)

    # Header node: header record, 128 reserved bytes, then the map of used nodes
    struct.pack_into(">IIbBHH", out, 0, 0, 0, _NODE_HEADER, 0, 3, 0)
    struct.pack_into(
        ">HIIIIHHIIHIBBI", out, 14,
        depth, root, len(pairs),
        1 if leaves else 0,             # firstLeafNode
        leaves,                         # lastLeafNode
        node_size, max_key, total_nodes, total_nodes - used,
        0, file_bytes,                  # reserved, clumpSize
        0, compare, attributes,         # btreeType, keyCompareType, attributes
    )
    full, rest = divmod(used, 8)
    out[248:248 + full] = b"\xff" * full
    if rest:
        out[248 + full] = (0xFF << (8 - rest)) & 0xFF
    struct.pack_into(">4H", out, node_size - 8, node_size - 8, 248, 120, 14)

    # Nodes of one level are consecutive, so siblings are simply number +/- 1
    for index, (kind, height, records) in enumerate(nodes):
        number = index + 1
        base = number * node_size
        previous = number - 1 if index > 0 and nodes[index - 1][1] == height else 0
        following = number + 1 if index + 1 < len(nodes) and nodes[index + 1][1] == height else 0
        struct.pack_into(">IIbBHH", out, base, following, previous, kind, height, len(records), 0)
        offset = 14
        for position, record in enumerate(records):
            out[base + offset:base + offset + len(record)] = record
            struct.pack_into(">H", out, base + node_size - 2 * (position + 1), offset)
            offset += len(record)
        struct.pack_into(">H", out, base + node_size - 2 * (len(records) + 1), offset)
    return bytes(out)


# ---------------------------------------------------------------------------
# Targets
# ---------------------------------------------------------------------------

class FileTarget:
    """Writes the volume into an ordinary file (image for tests, or to copy elsewhere)."""

    def __init__(self, path, size: int) -> None:
        self.size = size
        self.handle = open(path, "w+b")
        self.handle.truncate(size)

    def write_at(self, offset: int, data: bytes) -> None:
        if offset < 0 or offset + len(data) > self.size:
            raise HfsError("Gravação fora do volume")
        self.handle.seek(offset)
        self.handle.write(data)

    def read_at(self, offset: int, length: int) -> bytes:
        length = max(0, min(length, self.size - offset))
        self.handle.seek(offset)
        return self.handle.read(length)

    def flush(self) -> None:
        self.handle.flush()
        os.fsync(self.handle.fileno())

    def close(self) -> None:
        self.handle.close()
