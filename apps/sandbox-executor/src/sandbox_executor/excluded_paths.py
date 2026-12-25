from __future__ import annotations

import functools
import os
import posixpath
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from sandbox_executor.intent_payload_rules import scope_path
from sandbox_executor.touch_set import TouchSetEntry, entry_matches, normalise_touch_path

EXCLUDED_CHANGE_HEADING = "## Excluded files"
EXCLUDED_LIST_NAMES = ("out_of_scope", "reserved")
_SCOPE_LIST_NAMES = ("scope", "root_scope")
_LINE_SUFFIX_RE = re.compile(r":\d+(?::\d+)?\Z")
_GLOB_CHARACTERS = "*?["


@dataclass(frozen=True)
class ExcludedEntry:
    path: str
    listed_in: str


def normalise_excluded_path(path: str, *, fold_case: bool = False) -> str:
    clean = _LINE_SUFFIX_RE.sub("", normalise_touch_path(path))
    if not clean:
        return ""
    resolved = posixpath.normpath(clean)
    # why: a directory entry that resolves to the root covers every file, so it must not slip past as an empty path.
    if resolved == "." and clean.endswith("/"):
        return "**"
    # why: a path that climbs above the root names no repository file, so it must never match.
    if resolved in (".", "..") or resolved.startswith("../"):
        return ""
    if clean.endswith("/"):
        resolved = f"{resolved}/"
    return resolved.casefold() if fold_case else resolved


@functools.lru_cache(maxsize=64)
def file_system_folds_case(directory: str) -> bool:
    swapped = directory.swapcase()
    try:
        return swapped != directory and os.path.exists(swapped) and os.path.samefile(directory, swapped)
    except OSError:
        return False


def _folds_case(fold_case: bool | None) -> bool:
    if fold_case is None:
        return file_system_folds_case(os.getcwd())
    return fold_case


def _list_paths(intent_data: Mapping[str, Any] | None, list_name: str) -> list[str]:
    raw_list = (intent_data or {}).get(list_name)
    raw_paths = raw_list if isinstance(raw_list, list) else []
    normalised = (normalise_excluded_path(scope_path(raw)) for raw in raw_paths if isinstance(raw, str))
    return [path for path in normalised if path]


def excluded_entries(intent_data: Mapping[str, Any] | None) -> tuple[ExcludedEntry, ...]:
    entries = [
        ExcludedEntry(path, list_name)
        for list_name in EXCLUDED_LIST_NAMES
        for path in _list_paths(intent_data, list_name)
    ]
    return tuple(entries)


def _pattern_prefix(path: str) -> str | None:
    cut = min((path.find(char) for char in _GLOB_CHARACTERS if char in path), default=len(path))
    return path[:cut] if cut < len(path) or path.endswith("/") else None


def entry_overlaps_excluded(entry_path: str, excluded_path: str, *, fold_case: bool = False) -> bool:
    entry = normalise_excluded_path(entry_path, fold_case=fold_case)
    excluded = normalise_excluded_path(excluded_path, fold_case=fold_case)
    if not entry or not excluded:
        return False
    if entry_matches(TouchSetEntry(excluded), entry) or entry_matches(TouchSetEntry(entry), excluded):
        return True
    entry_prefix, excluded_prefix = _pattern_prefix(entry), _pattern_prefix(excluded)
    if entry_prefix is None or excluded_prefix is None:
        return False
    # why: two patterns can share a file neither names; nested static prefixes count as overlap, erring towards refusal.
    shorter, longer = sorted((entry_prefix, excluded_prefix), key=len)
    return longer.startswith(shorter)


def excluded_path_refusal(path: str, excluded: Iterable[ExcludedEntry], *, fold_case: bool | None = None) -> str | None:
    folds = _folds_case(fold_case)
    for entry in excluded:
        if entry_overlaps_excluded(path, entry.path, fold_case=folds):
            return f"{path} matched the intent's {entry.listed_in} list; excluded by the intent"
    return None


def excluded_cover_refusal(
    path: str, excluded: Iterable[ExcludedEntry], *, fold_case: bool | None = None
) -> str | None:
    folds = _folds_case(fold_case)
    clean = normalise_excluded_path(path, fold_case=folds)
    for entry in excluded:
        covering = normalise_excluded_path(entry.path, fold_case=folds)
        if clean and covering and entry_matches(TouchSetEntry(covering), clean):
            return f"{path} matched the intent's {entry.listed_in} list; excluded by the intent"
    return None


def unnamed_excluded_refusals(
    paths: Iterable[str], named: Iterable[str], excluded: Iterable[ExcludedEntry], *, fold_case: bool | None = None
) -> dict[str, str]:
    folds = _folds_case(fold_case)
    excluded_list = list(excluded)
    # why: only an exact file names a path; a scope directory or glob must not admit an overlapping entry.
    named_files = {
        clean
        for path in named
        if (clean := normalise_excluded_path(path, fold_case=folds)) and _pattern_prefix(clean) is None
    }
    unnamed = [path for path in paths if normalise_excluded_path(path, fold_case=folds) not in named_files]
    refusals = ((path, excluded_path_refusal(path, excluded_list, fold_case=folds)) for path in unnamed)
    return {path: refusal for path, refusal in refusals if refusal is not None}


def excluded_file_refusals(
    intent_data: Mapping[str, Any] | None, paths: Iterable[str], *, fold_case: bool | None = None
) -> dict[str, str]:
    named = [path for list_name in _SCOPE_LIST_NAMES for path in _list_paths(intent_data, list_name)]
    return unnamed_excluded_refusals(paths, named, excluded_entries(intent_data), fold_case=fold_case)
