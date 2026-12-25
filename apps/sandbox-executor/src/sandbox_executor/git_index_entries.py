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
_STAGE_SHIFT = 12
_STAGE_MASK = 0x3
_ENTRY_ALIGNMENT = 8
_EXTENSION_HEADER = struct.Struct(">4sI")
# why: with this extension the entries live in a shared index file, so the index file alone does not list them
_SPLIT_INDEX_EXTENSION = b"link"


def _entry_span(index: bytes, entry_start: int, object_id_bytes: int) -> tuple[int, int, int] | None:
    flags_start = entry_start + _OBJECT_ID_OFFSET + object_id_bytes
    flags_raw = index[flags_start : flags_start + _FLAG_BYTES]
    if len(flags_raw) < _FLAG_BYTES:
        return None
    flags = int.from_bytes(flags_raw, "big")
    path_start = flags_start + _FLAG_BYTES * (2 if flags & _HAS_EXTENDED_FLAGS else 1)
    path_end = index.find(b"\0", path_start)
    return (flags, path_start, path_end) if path_end > path_start else None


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


def _entry_spans(index: bytes, object_id_bytes: int) -> list[tuple[int, int, int, int]] | None:
    if len(index) < _HEADER.size + object_id_bytes:
        return None
    signature, version, entry_count = _HEADER.unpack_from(index)
    if signature != _SIGNATURE or version not in _VERSIONS_WITH_WHOLE_PATHS:
        return None
    spans: list[tuple[int, int, int, int]] = []
    entry_start = _HEADER.size
    for _ in range(entry_count):
        span = _entry_span(index, entry_start, object_id_bytes)
        if span is None:
            return None
        flags, path_start, path_end = span
        spans.append((entry_start, flags, path_start, path_end))
        entry_start += (path_end - entry_start + _ENTRY_ALIGNMENT) & -_ENTRY_ALIGNMENT
    if not _holds_only_whole_extensions(index, entry_start, len(index) - object_id_bytes):
        return None
    return spans


def staged_entries(index: bytes, object_id_bytes: int) -> tuple[bytes, ...] | None:
    spans = _entry_spans(index, object_id_bytes)
    if spans is None:
        return None
    # why: the times, device, inode, owner and size around the mode change whenever git refreshes the entry
    return tuple(
        index[start:path_end][_MODE] + index[start:path_end][_OBJECT_ID_OFFSET:]
        for start, _, _, path_end in spans
    )


def staged_entry_map(index: bytes, object_id_bytes: int) -> dict[str, tuple[int, str]] | None:
    spans = _entry_spans(index, object_id_bytes)
    if spans is None:
        return None
    entries: dict[str, tuple[int, str]] = {}
    for start, flags, path_start, path_end in spans:
        if (flags >> _STAGE_SHIFT) & _STAGE_MASK:
            return None
        try:
            path = index[path_start:path_end].decode("utf-8")
        except UnicodeDecodeError:
            return None
        mode = int.from_bytes(index[start + _MODE.start : start + _MODE.stop], "big")
        oid = index[start + _OBJECT_ID_OFFSET : start + _OBJECT_ID_OFFSET + object_id_bytes].hex()
        entries[path] = (mode, oid)
    return entries
