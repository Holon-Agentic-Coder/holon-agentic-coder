from __future__ import annotations

import re
from collections.abc import Iterable

from sandbox_executor.touch_set import TouchSetEntry, entry_matches, is_literal_entry, normalise_touch_path

HOLDS_EVERY_FILE = "**"
_GLOB_CHARACTER = re.compile(r"[*?\[]")


def _as_directory(entry: str) -> str:
    return entry.rstrip("/") + "/"


def _static_prefix(glob: str) -> str:
    first_wildcard = _GLOB_CHARACTER.search(glob)
    head = glob[: first_wildcard.start()] if first_wildcard else glob
    return head[: head.rfind("/") + 1]


def _on_one_path_line(left_directory: str, right_directory: str) -> bool:
    shorter, longer = sorted((left_directory, right_directory), key=len)
    return longer.startswith(shorter)


def _may_name_a_directory(path: str) -> bool:
    last_segment = path.rstrip("/").rsplit("/", 1)[-1]
    # why: a scope may name a directory without its trailing slash; a dotless last segment reads as one
    return path.endswith("/") or "." not in last_segment


def _glob_overlaps_path(glob: str, path: str) -> bool:
    if entry_matches(TouchSetEntry(glob), path):
        return True
    if _static_prefix(glob).startswith(_as_directory(path)):
        return True
    return _may_name_a_directory(path) and _on_one_path_line(_static_prefix(glob), _as_directory(path))


def entries_overlap(left: str, right: str) -> bool:
    left, right = normalise_touch_path(left), normalise_touch_path(right)
    if not left or not right:
        return False
    if left == right:
        return True
    left_is_glob, right_is_glob = bool(_GLOB_CHARACTER.search(left)), bool(_GLOB_CHARACTER.search(right))
    if not left_is_glob and not right_is_glob:
        return _on_one_path_line(_as_directory(left), _as_directory(right))
    # why: an undecidable pair counts as overlapping; a missed overlap launches two flows over one file,
    # why: while a false one only queues a launch; an empty static prefix lies on every path line
    if left_is_glob and right_is_glob:
        return _on_one_path_line(_static_prefix(left), _static_prefix(right))
    glob, path = (left, right) if left_is_glob else (right, left)
    return _glob_overlaps_path(glob, path)


def scope_overlap(own: Iterable[str], other: Iterable[str]) -> list[str]:
    other_entries = tuple(normalise_touch_path(entry) for entry in other)
    matched: set[str] = set()
    for own_entry in map(normalise_touch_path, own):
        for other_entry in other_entries:
            if not entries_overlap(own_entry, other_entry):
                continue
            pair = (own_entry, other_entry)
            literal_paths = [entry for entry in pair if is_literal_entry(TouchSetEntry(entry))]
            # why: the files are what an overlap names; two directory or glob entries name only themselves
            matched.update(literal_paths or pair)
    return sorted(matched)


def scope_holds(held: Iterable[str], files: Iterable[str]) -> bool:
    held_entries = tuple(held)
    return any(entries_overlap(entry, path) for path in files for entry in held_entries)
