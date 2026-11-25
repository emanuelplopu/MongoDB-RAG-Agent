"""Minimal writer for Compound File Binary (OLE2) containers.

Legacy Office formats (``.doc``, ``.xls``, ``.ppt``, ``.msg``) and
password-protected OOXML files are OLE2 containers. ``olefile`` only reads
them, so the edge-case fabricators build their containers with this writer.

The writer produces version 3 files (512-byte sectors) with a mini stream
for streams below 4096 bytes, nested storages and a balanced directory tree.
Files stay below the 109 FAT sectors the header can list (about 6.8 MB),
which is plenty for test files.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Mapping, Optional

SECTOR_SIZE = 512
MINI_SECTOR_SIZE = 64
MINI_STREAM_CUTOFF = 4096
MAGIC = bytes.fromhex("D0CF11E0A1B11AE1")

_FREESECT = 0xFFFFFFFF
_ENDOFCHAIN = 0xFFFFFFFE
_FATSECT = 0xFFFFFFFD
_NOSTREAM = 0xFFFFFFFF
_ENTRIES_PER_SECTOR = SECTOR_SIZE // 4
_HEADER_DIFAT_SLOTS = 109

_TYPE_STORAGE = 1
_TYPE_STREAM = 2
_TYPE_ROOT = 5
_RED = 0
_BLACK = 1


@dataclass
class _Node:
    """One directory entry while the container is laid out."""

    name: str
    kind: int
    data: bytes = b""
    clsid: bytes = b"\x00" * 16
    children: dict[str, _Node] = field(default_factory=dict)
    sid: int = -1
    left: int = _NOSTREAM
    right: int = _NOSTREAM
    child: int = _NOSTREAM
    color: int = _BLACK
    start: int = _ENDOFCHAIN
    size: int = 0


def _name_key(name: str) -> tuple[int, str]:
    """Directory order of the format: shorter names first, then upper-case code units."""
    return (len(name.encode("utf-16-le")), name.upper())


def _link_siblings(nodes: list[_Node]) -> int:
    """Arrange sibling entries as a balanced binary tree and return the id of its root.

    Nodes on the deepest, incomplete level are red and all others black, which
    satisfies the red-black rules strict readers check.
    """
    ordered = sorted(nodes, key=lambda n: _name_key(n.name))
    depth_of: dict[int, int] = {}

    def build(lo: int, hi: int, depth: int) -> int:
        if lo > hi:
            return _NOSTREAM
        mid = (lo + hi) // 2
        node = ordered[mid]
        depth_of[node.sid] = depth
        node.left = build(lo, mid - 1, depth + 1)
        node.right = build(mid + 1, hi, depth + 1)
        return node.sid

    root = build(0, len(ordered) - 1, 0)
    if ordered:
        deepest = max(depth_of.values())
        perfect = len(ordered) == (1 << (deepest + 1)) - 1
        for node in ordered:
            node.color = _RED if (not perfect and depth_of[node.sid] == deepest and deepest > 0) else _BLACK
    return root


def _entry_bytes(node: _Node) -> bytes:
    raw = node.name.encode("utf-16-le")
    if len(raw) > 62:
        raise ValueError(f"directory entry name too long: {node.name!r}")
    name = raw + b"\x00\x00"
    return (
        name.ljust(64, b"\x00")
        + struct.pack("<HBB", len(name), node.kind, node.color)
        + struct.pack("<III", node.left, node.right, node.child)
        + node.clsid
        + struct.pack("<I", 0)
        + b"\x00" * 16  # creation and modification time
        + struct.pack("<IQ", node.start, node.size)
    )


def _pad(data: bytes, size: int) -> bytes:
    rest = len(data) % size
    return data if rest == 0 else data + b"\x00" * (size - rest)


def build_cfb(
    streams: Mapping[str, bytes],
    *,
    root_clsid: Optional[bytes] = None,
    storage_clsids: Optional[Mapping[str, bytes]] = None,
) -> bytes:
    """Build a compound file.

    Args:
        streams: Stream contents by path. ``/`` separates storages, so
            ``"__attach_version1.0_#00000000/__substg1.0_37010102"`` creates
            the storage implicitly.
        root_clsid: 16-byte class id of the root entry (identifies the
            application for some readers).
        storage_clsids: Class ids for storages, by storage path.

    Returns:
        The file content.

    Raises:
        ValueError: If a name is too long or the container would need more
            FAT sectors than the header can list.
    """
    root = _Node("Root Entry", _TYPE_ROOT, clsid=root_clsid or b"\x00" * 16)
    for path, data in streams.items():
        parts = [p for p in path.split("/") if p]
        if not parts:
            raise ValueError("empty stream path")
        node = root
        for depth, part in enumerate(parts[:-1]):
            child = node.children.get(part)
            if child is None:
                storage_path = "/".join(parts[: depth + 1])
                child = _Node(part, _TYPE_STORAGE, clsid=(storage_clsids or {}).get(storage_path, b"\x00" * 16))
                node.children[part] = child
            node = child
        node.children[parts[-1]] = _Node(parts[-1], _TYPE_STREAM, data=bytes(data))

    entries: list[_Node] = []

    def number(node: _Node) -> None:
        node.sid = len(entries)
        entries.append(node)
        for child in node.children.values():
            number(child)

    number(root)
    for node in entries:
        if node.children:
            node.child = _link_siblings(list(node.children.values()))

    # Small streams go to the mini stream, the others get whole sectors.
    mini_fat: list[int] = []
    mini_container = bytearray()
    big: list[_Node] = []
    for node in entries:
        if node.kind != _TYPE_STREAM:
            continue
        node.size = len(node.data)
        if node.size == 0:
            continue
        if node.size < MINI_STREAM_CUTOFF:
            first = len(mini_fat)
            count = -(-node.size // MINI_SECTOR_SIZE)
            mini_fat.extend(range(first + 1, first + count))
            mini_fat.append(_ENDOFCHAIN)
            node.start = first
            mini_container += _pad(node.data, MINI_SECTOR_SIZE)
        else:
            big.append(node)

    directory = b"".join(_entry_bytes(n) for n in entries)
    unused = struct.pack("<64sHBBIII", b"", 0, 0, 0, _NOSTREAM, _NOSTREAM, _NOSTREAM) + b"\x00" * 48
    while len(directory) % SECTOR_SIZE:
        directory += unused

    n_dir = len(directory) // SECTOR_SIZE
    n_minifat = -(-len(mini_fat) // _ENTRIES_PER_SECTOR)
    n_mini_container = -(-len(mini_container) // SECTOR_SIZE)
    big_counts = [-(-n.size // SECTOR_SIZE) for n in big]
    payload = n_dir + n_minifat + n_mini_container + sum(big_counts)
    n_fat = 1
    while n_fat * _ENTRIES_PER_SECTOR < payload + n_fat:
        n_fat += 1
    if n_fat > _HEADER_DIFAT_SLOTS:
        raise ValueError("container too large for this writer (more than 109 FAT sectors)")

    fat: list[int] = [_FATSECT] * n_fat

    def chain(count: int) -> int:
        if count == 0:
            return _ENDOFCHAIN
        first = len(fat)
        fat.extend(range(first + 1, first + count))
        fat.append(_ENDOFCHAIN)
        return first

    dir_start = chain(n_dir)
    minifat_start = chain(n_minifat)
    root.start = chain(n_mini_container)
    root.size = len(mini_container)
    for node, count in zip(big, big_counts):
        node.start = chain(count)

    # Start sectors are known only now, so the directory is serialised again.
    directory = b"".join(_entry_bytes(n) for n in entries)
    while len(directory) % SECTOR_SIZE:
        directory += unused

    header = bytearray(SECTOR_SIZE)
    header[0:8] = MAGIC
    struct.pack_into("<HHHHH", header, 0x18, 0x003E, 0x0003, 0xFFFE, 9, 6)
    struct.pack_into("<I", header, 0x28, 0)  # directory sector count: always 0 in version 3
    struct.pack_into("<I", header, 0x2C, n_fat)
    struct.pack_into("<I", header, 0x30, dir_start)
    struct.pack_into("<I", header, 0x34, 0)
    struct.pack_into("<I", header, 0x38, MINI_STREAM_CUTOFF)
    struct.pack_into("<I", header, 0x3C, minifat_start)
    struct.pack_into("<I", header, 0x40, n_minifat)
    struct.pack_into("<I", header, 0x44, _ENDOFCHAIN)
    struct.pack_into("<I", header, 0x48, 0)
    difat = list(range(n_fat)) + [_FREESECT] * (_HEADER_DIFAT_SLOTS - n_fat)
    struct.pack_into(f"<{_HEADER_DIFAT_SLOTS}I", header, 0x4C, *difat)

    fat_padded = fat + [_FREESECT] * (n_fat * _ENTRIES_PER_SECTOR - len(fat))
    minifat_padded = mini_fat + [_FREESECT] * (n_minifat * _ENTRIES_PER_SECTOR - len(mini_fat))
    out = bytearray(header)
    out += struct.pack(f"<{len(fat_padded)}I", *fat_padded)
    out += directory
    if minifat_padded:
        out += struct.pack(f"<{len(minifat_padded)}I", *minifat_padded)
    out += _pad(bytes(mini_container), SECTOR_SIZE)
    for node in big:
        out += _pad(node.data, SECTOR_SIZE)
    return bytes(out)
