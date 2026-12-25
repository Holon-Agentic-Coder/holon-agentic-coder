from __future__ import annotations

import os
from dataclasses import dataclass
from enum import Enum

from sandbox_executor.flow.conflict_classes import ConflictClass, classify_path
from sandbox_executor.flow.conflict_classes_resolve import resolve_path
from sandbox_executor.flow.ledger_reconcile import _CONFLICT_MARKERS, ConflictResolutionError
from sandbox_executor.ledger.index_merge import is_ledger_path, resolve_ledger_conflicts, unmerged_paths

_MARKERS_WITHOUT_SIDES = (
    "{path} refused: the file holds conflict markers but has no unmerged index entry, so it has no two sides to merge"
)
_CONFLICT_MARKER_BYTES = tuple(marker.encode() for marker in _CONFLICT_MARKERS)


@dataclass(frozen=True)
class ConflictDetection:
    conflicting_files: list[str]
    probed_files: frozenset[str]
    probe_branch: str


# why: kept for the stage callers; the mechanical members mirror ConflictClass by value
class ConflictKind(Enum):
    CODE = ConflictClass.CODE.value
    LEDGER = ConflictClass.LEDGER.value
    KB_TIMESTAMP_ONLY = ConflictClass.KB_TIMESTAMP_ONLY.value
    DELETE_VS_TOUCH = ConflictClass.DELETE_VS_TOUCH.value
    APPENDED_LIST = ConflictClass.APPENDED_LIST.value
    DEFERRED_LEDGER = "deferred_ledger"


def _classify_conflict(path: str, detection: ConflictDetection, repo_dir: str) -> tuple[str, ConflictKind]:
    normalised = path.replace("\\", "/")
    if not is_ledger_path(normalised):
        if not repo_dir or path in detection.probed_files:
            # why: a probed-only path is not unmerged in this checkout, so it has no index stages to classify
            return path, ConflictKind.CODE
        return path, ConflictKind(classify_path(repo_dir, path).value)
    if detection.probe_branch != "HEAD" and path in detection.probed_files:
        # why: the probed branch is not checked out, so the working-tree copy is not its ledger; append-only
        # why: ledgers reconcile at merge time and must not be rewritten in the operator's checkout here
        return path, ConflictKind.DEFERRED_LEDGER
    return normalised, ConflictKind.LEDGER


def classify_conflicts(detection: ConflictDetection, repo_dir: str = "") -> list[tuple[str, ConflictKind]]:
    return [_classify_conflict(path, detection, repo_dir) for path in detection.conflicting_files]


def _holds_conflict_markers(repo_dir: str, path: str) -> bool:
    try:
        with open(os.path.join(repo_dir, path), "rb") as ledger_file:
            rows = ledger_file.read().split(b"\n")
    except OSError:
        return False
    return any(row.startswith(_CONFLICT_MARKER_BYTES) for row in rows)


def _settled_ledgers(repo_dir: str, ledgers: list[str]) -> list[str]:
    if not ledgers:
        return []
    unmerged = set(unmerged_paths(repo_dir))
    for path in ledgers:
        if path not in unmerged and _holds_conflict_markers(repo_dir, path):
            raise ConflictResolutionError(_MARKERS_WITHOUT_SIDES.format(path=path))
    resolve_ledger_conflicts(repo_dir, [path for path in ledgers if path in unmerged])
    # why: a ledger only the upstream probe reported is merged at merge time, so its checked-out copy stays as it is
    return [path for path in ledgers if path in unmerged or os.path.exists(os.path.join(repo_dir, path))]


def resolve_classified_conflicts(
    repo_dir: str, classified: list[tuple[str, ConflictKind]]
) -> tuple[list[str], list[str]]:
    # why: every ledger is merged before any other file of this check is written, so a refused ledger changes nothing
    settled_ledgers = _settled_ledgers(repo_dir, [path for path, kind in classified if kind is ConflictKind.LEDGER])
    resolved: list[str] = []
    unresolved: list[str] = []
    for path, kind in classified:
        if kind is ConflictKind.CODE:
            unresolved.append(path)
        elif kind is ConflictKind.LEDGER:
            (resolved if path in settled_ledgers else unresolved).append(path)
        elif kind is not ConflictKind.DEFERRED_LEDGER:
            # why: a mechanical path whose resolver fails counts as unresolved so the caller fails closed on it
            (resolved if resolve_path(repo_dir, path, ConflictClass(kind.value)) else unresolved).append(path)
    return resolved, unresolved
