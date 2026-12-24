from __future__ import annotations

from collections.abc import Iterable

from sandbox_executor.touch_set import TouchSetEntry, entry_matches, normalise_touch_path

GLOB_CHARACTERS = ("*", "?", "[")
HOLDS_EVERY_FILE = "**"


def _is_glob(entry: str) -> bool:
    return any(character in entry for character in GLOB_CHARACTERS)


def _as_directory(entry: str) -> str:
    return entry.rstrip("/") + "/"


def _static_prefix(glob: str) -> str:
    first_wildcard = min(glob.index(character) for character in GLOB_CHARACTERS if character in glob)
    head = glob[:first_wildcard]
    return head[: head.rfind("/") + 1]


def _on_one_path_line(left_directory: str, right_directory: str) -> bool:
    return left_directory.startswith(right_directory) or right_directory.startswith(left_directory)


def _may_name_a_directory(path: str) -> bool:
    # why: a scope may name a directory without its trailing slash; a dotless last segment reads as one
    return path.endswith("/") or "." not in path.rstrip("/").rsplit("/", 1)[-1]


def _paths_overlap(left: str, right: str) -> bool:
    if left.rstrip("/") == right.rstrip("/"):
        return True
    return _as_directory(right).startswith(_as_directory(left)) or _as_directory(left).startswith(_as_directory(right))


def _glob_overlaps_path(glob: str, path: str) -> bool:
    if entry_matches(TouchSetEntry(glob), path):
        return True
    return _may_name_a_directory(path) and _on_one_path_line(_static_prefix(glob), _as_directory(path))


def entries_overlap(left: str, right: str) -> bool:
    left, right = normalise_touch_path(left), normalise_touch_path(right)
    if not left or not right:
        return False
    if left == right:
        return True
    left_is_glob, right_is_glob = _is_glob(left), _is_glob(right)
    if not left_is_glob and not right_is_glob:
        return _paths_overlap(left, right)
    # why: an undecidable pair counts as overlapping; a missed overlap launches two flows over one file,
    # why: while a false one only queues a launch
    if (left_is_glob and not _static_prefix(left)) or (right_is_glob and not _static_prefix(right)):
        return True
    if left_is_glob and right_is_glob:
        return _on_one_path_line(_static_prefix(left), _static_prefix(right))
    glob, path = (left, right) if left_is_glob else (right, left)
    return _glob_overlaps_path(glob, path)


def scope_overlap(own: Iterable[str], other: Iterable[str]) -> list[str]:
    other_entries = tuple(normalise_touch_path(entry) for entry in other)
    matched: set[str] = set()
    for own_entry in map(normalise_touch_path, own):
        if covering := [entry for entry in other_entries if entries_overlap(own_entry, entry)]:
            matched.update([own_entry, *covering])
    return sorted(matched)


def scope_holds(held: Iterable[str], files: Iterable[str]) -> bool:
    held_entries = tuple(held)
    return any(entries_overlap(entry, path) for path in files for entry in held_entries)
