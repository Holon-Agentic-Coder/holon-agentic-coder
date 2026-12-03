from __future__ import annotations

import logging

from sandbox_executor.ledger.lock import assert_ledger_prefix
from sandbox_executor.ledger.reconcile import (
    _CONFLICT_MARKERS,
    _DEFAULT_RECONCILER,
    _SECTION_AFTER_MARKER,
    LEDGER_REL_PATHS,
    ConflictResolutionError,
    LedgerReconciler,
    PrefixSide,
    insert_incoming_lines,
)

logger = logging.getLogger(__name__)

__all__ = [
    "LEDGER_REL_PATHS",
    "_CONFLICT_MARKERS",
    "_SECTION_AFTER_MARKER",
    "ConflictResolutionError",
    "LedgerReconciler",
    "PrefixSide",
    "_has_conflict_marker_lines",
    "_ledgers_with_conflict_markers",
    "_resolve_conflicting_ledger",
    "_resolve_ledger_under_lock",
    "_split_conflict_sides",
    "_write_resolved_ledger",
    "assert_ledger_prefix",
    "extract_valid_ledger_rows",
    "insert_incoming_lines",
    "reconcile_jsonl_ledger_conflict",
    "reconcile_ledger_file",
    "resolve_append_only_conflict",
]


_has_conflict_marker_lines = _DEFAULT_RECONCILER._has_conflict_marker_lines
extract_valid_ledger_rows = _DEFAULT_RECONCILER.extract_valid_ledger_rows
_split_conflict_sides = _DEFAULT_RECONCILER._split_conflict_sides
resolve_append_only_conflict = _DEFAULT_RECONCILER.resolve_append_only_conflict
reconcile_jsonl_ledger_conflict = _DEFAULT_RECONCILER.reconcile_jsonl_ledger_conflict
_write_resolved_ledger = _DEFAULT_RECONCILER._write_resolved_ledger
_resolve_ledger_under_lock = _DEFAULT_RECONCILER._resolve_ledger_under_lock
reconcile_ledger_file = _DEFAULT_RECONCILER.reconcile_ledger_file
_ledgers_with_conflict_markers = _DEFAULT_RECONCILER._ledgers_with_conflict_markers
_resolve_conflicting_ledger = _DEFAULT_RECONCILER._resolve_conflicting_ledger
