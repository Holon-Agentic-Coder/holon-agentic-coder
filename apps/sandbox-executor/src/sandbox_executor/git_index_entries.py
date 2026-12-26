from __future__ import annotations

import struct
from dataclasses import dataclass, replace

_HEADER = struct.Struct(">4sII")
_STAT_FIELDS = struct.Struct(">IIIIIIIIII")
_SIGNATURE = b"DIRC"
_VERSIONS_WITH_WHOLE_PATHS = frozenset({2, 3})
_SUPPORTED_VERSIONS = frozenset({2, 3, 4})
_MODE = slice(24, 28)
_OBJECT_ID_OFFSET = 40
_FLAG_BYTES = 2
_HAS_EXTENDED_FLAGS = 0x4000
_INTENT_TO_ADD_FLAG = 0x2000
_STAGE_SHIFT = 12
_STAGE_MASK = 0x3
_ENTRY_ALIGNMENT = 8
_EXTENSION_HEADER = struct.Struct(">4sI")
_EWAH_HEADER = struct.Struct(">II")
# why: with this extension the entries live in a shared index file, so the index file alone does not list them
_SPLIT_INDEX_EXTENSION = b"link"


@dataclass(frozen=True)
class IndexEntry:
    path: str
    mode: int
    oid: str
    mtime_s: int
    mtime_ns: int
    size: int
    stage: int
    is_intent_to_add: bool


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
        index[start:path_end][_MODE] + index[start:path_end][_OBJECT_ID_OFFSET:] for start, _, _, path_end in spans
    )


def _decode_varint(index: bytes, offset: int, limit: int) -> tuple[int, int] | None:
    if offset >= limit:
        return None
    byte = index[offset]
    offset += 1
    value = byte & 0x7F
    while byte & 0x80:
        if offset >= limit:
            return None
        byte = index[offset]
        offset += 1
        value = ((value + 1) << 7) | (byte & 0x7F)
    return value, offset


def _decode_path(
    index: bytes, path_start: int, limit: int, version: int, previous_path: bytes
) -> tuple[bytes, int] | None:
    if version == 4:
        decoded = _decode_varint(index, path_start, limit)
        if decoded is None:
            return None
        strip_len, suffix_start = decoded
        if strip_len > len(previous_path):
            return None
        path_end = index.find(b"\0", suffix_start, limit)
        if path_end < 0:
            return None
        prefix = previous_path[: len(previous_path) - strip_len]
        return prefix + index[suffix_start:path_end], path_end + 1
    path_end = index.find(b"\0", path_start, limit)
    if path_end < 0:
        return None
    return index[path_start:path_end], path_end


def _decode_entry(
    index: bytes, entry_start: int, object_id_bytes: int, version: int, previous_path: bytes
) -> tuple[IndexEntry, bytes, int] | None:
    limit = len(index) - object_id_bytes
    flags_start = entry_start + _OBJECT_ID_OFFSET + object_id_bytes
    if flags_start + _FLAG_BYTES > limit:
        return None
    stat_fields = _STAT_FIELDS.unpack_from(index, entry_start)
    flags = int.from_bytes(index[flags_start : flags_start + _FLAG_BYTES], "big")
    is_intent_to_add = False
    path_start = flags_start + _FLAG_BYTES
    if flags & _HAS_EXTENDED_FLAGS:
        if path_start + _FLAG_BYTES > limit:
            return None
        extended = int.from_bytes(index[path_start : path_start + _FLAG_BYTES], "big")
        is_intent_to_add = bool(extended & _INTENT_TO_ADD_FLAG)
        path_start += _FLAG_BYTES
    decoded_path = _decode_path(index, path_start, limit, version, previous_path)
    if decoded_path is None:
        return None
    path_bytes, path_end_or_next = decoded_path
    try:
        path = path_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return None
    next_start = (
        path_end_or_next
        if version == 4
        else entry_start + ((path_end_or_next - entry_start + _ENTRY_ALIGNMENT) & -_ENTRY_ALIGNMENT)
    )
    oid = index[entry_start + _OBJECT_ID_OFFSET : entry_start + _OBJECT_ID_OFFSET + object_id_bytes].hex()
    entry = IndexEntry(
        path=path,
        mode=stat_fields[6],
        oid=oid,
        mtime_s=stat_fields[2],
        mtime_ns=stat_fields[3],
        size=stat_fields[9],
        stage=(flags >> _STAGE_SHIFT) & _STAGE_MASK,
        is_intent_to_add=is_intent_to_add,
    )
    return entry, path_bytes, next_start


def _find_link_extension(index: bytes, extensions_start: int, checksum_start: int) -> tuple[bool, bytes | None]:
    position = extensions_start
    link_payload: bytes | None = None
    while position < checksum_start:
        header = index[position : position + _EXTENSION_HEADER.size]
        if len(header) < _EXTENSION_HEADER.size:
            return False, None
        signature, size = _EXTENSION_HEADER.unpack(header)
        payload_start = position + _EXTENSION_HEADER.size
        payload_end = payload_start + size
        if payload_end > checksum_start:
            return False, None
        if signature == _SPLIT_INDEX_EXTENSION:
            link_payload = index[payload_start:payload_end]
        position = payload_end
    return position == checksum_start, link_payload


def _decode_raw_index(index: bytes, object_id_bytes: int) -> tuple[list[IndexEntry], bytes | None] | None:
    if len(index) < _HEADER.size + object_id_bytes:
        return None
    signature, version, entry_count = _HEADER.unpack_from(index)
    if signature != _SIGNATURE or version not in _SUPPORTED_VERSIONS:
        return None
    entries: list[IndexEntry] = []
    entry_start = _HEADER.size
    previous_path = b""
    for _ in range(entry_count):
        decoded = _decode_entry(index, entry_start, object_id_bytes, version, previous_path)
        if decoded is None:
            return None
        entry, previous_path, entry_start = decoded
        entries.append(entry)
    ok, link_payload = _find_link_extension(index, entry_start, len(index) - object_id_bytes)
    return (entries, link_payload) if ok else None


def shared_index_oid(index: bytes, object_id_bytes: int) -> str | None:
    decoded = _decode_raw_index(index, object_id_bytes)
    if decoded is None:
        return None
    _, link_payload = decoded
    if link_payload is None or len(link_payload) < object_id_bytes:
        return None
    return link_payload[:object_id_bytes].hex()


def _decode_ewah_bits(payload: bytes, offset: int) -> tuple[frozenset[int], int] | None:
    if offset + _EWAH_HEADER.size > len(payload):
        return None
    bit_size, word_count = _EWAH_HEADER.unpack_from(payload, offset)
    words_start = offset + _EWAH_HEADER.size
    words_end = words_start + word_count * 8
    if words_end + 4 > len(payload):
        return None
    words = struct.unpack_from(f">{word_count}Q", payload, words_start)
    bits: set[int] = set()
    word_index = 0
    bit_pos = 0
    while word_index < word_count:
        rlw = words[word_index]
        word_index += 1
        running_bit = rlw & 1
        run_bits = ((rlw >> 1) & 0xFFFFFFFF) * 64
        literal_words = rlw >> 33
        if word_index + literal_words > word_count:
            return None
        if running_bit:
            bits.update(range(bit_pos, min(bit_pos + run_bits, bit_size)))
        bit_pos += run_bits
        for word in words[word_index : word_index + literal_words]:
            remaining = word
            while remaining:
                lsb = remaining & -remaining
                bit = bit_pos + lsb.bit_length() - 1
                if bit < bit_size:
                    bits.add(bit)
                remaining ^= lsb
            bit_pos += 64
        word_index += literal_words
    return frozenset(bits), words_end + 4


def _merge_split_entries(
    base_entries: list[IndexEntry], split_entries: list[IndexEntry], link_payload: bytes, object_id_bytes: int
) -> list[IndexEntry] | None:
    delete_bits: frozenset[int] = frozenset()
    replace_bits: frozenset[int] = frozenset()
    if len(link_payload) > object_id_bytes:
        first = _decode_ewah_bits(link_payload, object_id_bytes)
        if first is None:
            return None
        delete_bits, next_offset = first
        second = _decode_ewah_bits(link_payload, next_offset)
        if second is None:
            return None
        replace_bits, _ = second
    merged = list(base_entries)
    replace_iter = iter(sorted(replace_bits))
    added: list[IndexEntry] = []
    for entry in split_entries:
        if entry.path == "":
            base_index = next(replace_iter, None)
            if base_index is None or base_index >= len(merged):
                return None
            merged[base_index] = replace(entry, path=merged[base_index].path)
        else:
            added.append(entry)
    if next(replace_iter, None) is not None:
        return None
    by_key: dict[tuple[str, int], IndexEntry] = {
        (entry.path, entry.stage): entry for idx, entry in enumerate(merged) if idx not in delete_bits
    }
    for entry in added:
        by_key[(entry.path, entry.stage)] = entry
    return list(by_key.values())


def decoded_index_entries(
    index: bytes, object_id_bytes: int, shared_content: bytes | None = None
) -> list[IndexEntry] | None:
    decoded = _decode_raw_index(index, object_id_bytes)
    if decoded is None:
        return None
    entries, link_payload = decoded
    if link_payload is None:
        return entries
    if shared_content is None or len(link_payload) < object_id_bytes:
        return None
    base_decoded = _decode_raw_index(shared_content, object_id_bytes)
    if base_decoded is None or base_decoded[1] is not None:
        return None
    return _merge_split_entries(base_decoded[0], entries, link_payload, object_id_bytes)


def staged_entry_map(
    index: bytes, object_id_bytes: int, shared_content: bytes | None = None
) -> dict[str, tuple[int, str]] | None:
    entries = decoded_index_entries(index, object_id_bytes, shared_content)
    if entries is None:
        return None
    result: dict[str, tuple[int, str]] = {}
    for entry in entries:
        if entry.stage:
            return None
        if entry.is_intent_to_add:
            continue
        result[entry.path] = (entry.mode, entry.oid)
    return result
