from __future__ import annotations

import posixpath
from collections.abc import Mapping, Sequence

from scripts.ci_bookkeeping_api import GateClient
from scripts.ci_bookkeeping_chain import Decision
from scripts.ci_merge_push_imports import MAX_BLOB_READS, BlobReader, imports_of

SYMLINK_MODE = "120000"
Entry = tuple[str, str, str]


def filter_related_paths(paths: Sequence[str], roots: Sequence[str]) -> list[str]:
    prefixes = tuple(f"{root}/" for root in roots)
    return [path for path in paths if path.startswith(prefixes)]


def is_analysable_entry(path: str, entry: Entry | None) -> bool:
    regular = entry is not None and entry[1] == "blob" and entry[0] != SYMLINK_MODE
    return regular and path.endswith(".py") and posixpath.basename(path) != "conftest.py"


def resolve_side_entries(
    paths: Sequence[str],
    merged: Mapping[str, Entry],
    side: Mapping[str, Entry],
    base: Mapping[str, Entry],
) -> dict[str, Entry | None]:
    return {path: merged.get(path) or side.get(path) or base.get(path) for path in paths}


def find_unanalysable_path(entries: Mapping[str, Entry | None]) -> str | None:
    for path, entry in entries.items():
        if not is_analysable_entry(path, entry):
            return path
    return None


def load_imports_for_entries(
    entries: Mapping[str, Entry | None],
    client: GateClient,
    scan_too_large_rule: str,
    unanalysable_rule: str,
) -> dict[str, frozenset[str]] | Decision:
    reader = BlobReader(client)
    imports: dict[str, frozenset[str]] = {}
    for path, entry in entries.items():
        source = reader.source(path, entry[2]) if entry else None
        if source is None:
            return Decision(False, scan_too_large_rule, f"more than {MAX_BLOB_READS} blob reads")
        found = imports_of(path, source)
        if found is None:
            return Decision(False, unanalysable_rule, f"{path} does not parse")
        imports[path] = found
    return imports
