from __future__ import annotations

import struct

_HEADER = struct.Struct(">4sII")
_SIGNATURE = b"DIRC"
# why: version 4 shortens each path against the one before it, which this reader does not undo
_VERSIONS_WITH_WHOLE_PATHS = frozenset({2, 3})
_MODE = slice(24, 28)
_OBJECT_ID_OFFSET = 40
_FLAG_BYTES = 2
_HAS_EXTENDED_FLAGS = 0x4000
_ENTRY_ALIGNMENT = 8
_EXTENSION_HEADER = struct.Struct(">4sI")
# why: with this extension the entries live in a shared index file, so the index file alone does not list them
_SPLIT_INDEX_EXTENSION = b"link"


def _path_end(index: bytes, entry_start: int, object_id_bytes: int) -> int | None:
    flags_start = entry_start + _OBJECT_ID_OFFSET + object_id_bytes
    flags = index[flags_start : flags_start + _FLAG_BYTES]
    if len(flags) < _FLAG_BYTES:
        return None
    has_extended_flags = int.from_bytes(flags, "big") & _HAS_EXTENDED_FLAGS
    path_start = flags_start + _FLAG_BYTES * (2 if has_extended_flags else 1)
    path_end = index.find(b"\0", path_start)
    return path_end if path_end > path_start else None


def _holds_only_whole_extensions(index: bytes, extensions_start: int, checksum_start: int) -> bool:
    position = extensions_start
    while position < checksum_start:
        header = index[position : position + _EXTENSION_HEADER.size]
        if len(header) < _EXTENSION_HEADER.size:
            return False
        signature, size = _EXTENSION_HEADER.unpack(header)
        if signature == _SPLIT_INDEX_EXTENSION:
            return False
        position += _EXTENSION_HEADER.size + size
    return position == checksum_start


def staged_entries(index: bytes, object_id_bytes: int) -> tuple[bytes, ...] | None:
    if len(index) < _HEADER.size + object_id_bytes:
        return None
    signature, version, entry_count = _HEADER.unpack_from(index)
    if signature != _SIGNATURE or version not in _VERSIONS_WITH_WHOLE_PATHS:
        return None
    entries: list[bytes] = []
    entry_start = _HEADER.size
    for _ in range(entry_count):
        path_end = _path_end(index, entry_start, object_id_bytes)
        if path_end is None:
            return None
        # why: the times, device, inode, owner and size around the mode change whenever git refreshes the entry
        entry = index[entry_start:path_end]
        entries.append(entry[_MODE] + entry[_OBJECT_ID_OFFSET:])
        entry_start += (path_end - entry_start + _ENTRY_ALIGNMENT) & -_ENTRY_ALIGNMENT
    if not _holds_only_whole_extensions(index, entry_start, len(index) - object_id_bytes):
        return None
    return tuple(entries)
