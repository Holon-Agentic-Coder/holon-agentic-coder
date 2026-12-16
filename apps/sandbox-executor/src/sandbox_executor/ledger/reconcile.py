from __future__ import annotations

import contextlib
import json
import logging
import os
from collections import Counter
from collections.abc import Iterable
from datetime import datetime
from typing import Any, Literal, TextIO

from sandbox_executor.ledger.lock import LedgerLock, LedgerRewriteError
from sandbox_executor.ledger.order import interleave_by_instant, parse_created_at, to_utc_z

logger = logging.getLogger(__name__)


class ConflictResolutionError(RuntimeError):
    pass


class LedgerNormalisationResolutionError(ConflictResolutionError):
    pass


_CONFLICT_MARKERS = ("<<<<<<<", "|||||||", "=======", ">>>>>>>")
_SECTION_AFTER_MARKER = {"<<<<<<<": "ours", "|||||||": "base", "=======": "theirs", ">>>>>>>": "both"}
_VALID_PREFIX_SIDES = ("ours", "theirs")
_CONFLICT_MARKER_LEN = 7
_LOG_PREVIEW_LIMIT = 100

PrefixSide = Literal["ours", "theirs"]

LEDGER_REL_PATHS = (
    os.path.join("holon-knowledge", "ledger", "intents.jsonl"),
    os.path.join("holon-knowledge", "ledger", "plans.jsonl"),
    os.path.join("holon-knowledge", "ledger", "executions.jsonl"),
)


def _line_instant(line: str) -> datetime | None:
    try:
        row = json.loads(line)
    except ValueError:
        return None
    return parse_created_at(row.get("created_at")) if isinstance(row, dict) else None


def insert_incoming_lines(kept_lines: list[str], incoming_lines: list[str]) -> list[str]:
    seen = set(kept_lines)
    timed: list[tuple[datetime, str]] = []
    untimed: list[str] = []
    previous: datetime | None = None
    for line in incoming_lines:
        previous = _line_instant(line) or previous
        if line in seen:
            continue
        seen.add(line)
        if previous is None:
            untimed.append(line)
        else:
            timed.append((previous, line))
    return interleave_by_instant(kept_lines, [_line_instant(line) for line in kept_lines], timed) + untimed


_LedgerEntry = tuple[str, datetime | None, str]


def _normalised_row_key(parsed: dict[str, Any]) -> str:
    # why: timestamp-style drift (+00:00 vs Z) must compare equal or a normalisation is mis-refused
    canonical = dict(parsed)
    if isinstance(parsed.get("created_at"), str):
        canonical["created_at"] = to_utc_z(parsed["created_at"])
    return json.dumps(canonical, sort_keys=True)


def _row_identity(line: str) -> str:
    stripped = line.strip()
    try:
        parsed = json.loads(stripped)
    except ValueError:
        return f"text:{stripped}"
    if not isinstance(parsed, dict):
        return f"text:{stripped}"
    return f"row:{_normalised_row_key(parsed)}"


def _row_identity_counts(lines: Iterable[str]) -> Counter[str]:
    return Counter(_row_identity(line) for line in lines if line.strip())


def _keeps_lines_in_order(kept_lines: Iterable[str], resolved_lines: Iterable[str]) -> bool:
    remaining = iter(resolved_lines)
    return all(line in remaining for line in kept_lines if line.strip())


def _keeps_kept_rows(kept_lines: list[str], resolved_lines: list[str]) -> bool:
    # why: a normalisation adopts the other side's chronology, so kept rows may move into created_at order, never vanish
    if _keeps_lines_in_order(kept_lines, resolved_lines):
        return True
    resolved_entries = _parsed_ledger_entries(resolved_lines)
    if resolved_entries is None:
        return False
    if not [instant for _key, instant, _line in resolved_entries if instant is not None]:
        return False
    return _entries_follow_created_at(resolved_entries) and not (
        _row_identity_counts(kept_lines) - _row_identity_counts(resolved_lines)
    )


def _parsed_ledger_entries(lines: list[str]) -> list[_LedgerEntry] | None:
    entries: list[_LedgerEntry] = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except ValueError:
            return None
        if not isinstance(parsed, dict):
            return None
        entries.append((_normalised_row_key(parsed), parse_created_at(parsed.get("created_at")), stripped))
    return entries


def _entries_follow_created_at(entries: list[_LedgerEntry]) -> bool:
    instants = [instant for _key, instant, _line in entries if instant is not None]
    return instants == sorted(instants)


def _row_key_counts(entries: list[_LedgerEntry]) -> Counter[str]:
    return Counter(key for key, _instant, _line in entries)


def is_chronological_normalisation(kept_lines: list[str], other_lines: list[str]) -> bool:
    kept_entries = _parsed_ledger_entries(kept_lines)
    other_entries = _parsed_ledger_entries(other_lines)
    if kept_entries is None or other_entries is None:
        return False
    kept_in_order = _entries_follow_created_at(kept_entries)
    other_in_order = _entries_follow_created_at(other_entries)
    if kept_in_order == other_in_order:
        return False
    normalised, other = (kept_entries, other_entries) if kept_in_order else (other_entries, kept_entries)
    return not (_row_key_counts(normalised) - _row_key_counts(other))


def resolve_normalisation_conflict(kept_lines: list[str], other_lines: list[str]) -> list[str]:
    kept_entries = _parsed_ledger_entries(kept_lines)
    other_entries = _parsed_ledger_entries(other_lines)
    if kept_entries is None or other_entries is None:
        raise LedgerNormalisationResolutionError("normalisation merge refused unparseable ledger lines")
    kept_keys = {key for key, _instant, _line in kept_entries}
    timed: list[tuple[datetime, str]] = []
    untimed: list[str] = []
    for key, instant, line in other_entries:
        if key in kept_keys:
            continue
        if instant is None:
            untimed.append(line)
        else:
            timed.append((instant, line))
    kept = [line for _key, _instant, line in kept_entries]
    kept_instants = [instant for _key, instant, _line in kept_entries]
    return interleave_by_instant(kept, kept_instants, timed) + untimed


def side_reorders_base_chronologically(base_lines: list[str], side_lines: list[str]) -> bool:
    base_entries = _parsed_ledger_entries(base_lines)
    side_entries = _parsed_ledger_entries(side_lines)
    if base_entries is None or side_entries is None:
        return False
    if _entries_follow_created_at(base_entries) or not _entries_follow_created_at(side_entries):
        return False
    return not (_row_key_counts(base_entries) - _row_key_counts(side_entries))


def _chronologically_normalised_first(first_lines: list[str], second_lines: list[str]) -> tuple[list[str], list[str]]:
    entries = _parsed_ledger_entries(first_lines)
    if entries is not None and _entries_follow_created_at(entries):
        return first_lines, second_lines
    return second_lines, first_lines


def _assert_chronological_resolution(kept: str, resolved: str) -> None:
    kept_entries = _parsed_ledger_entries(kept.splitlines())
    resolved_entries = _parsed_ledger_entries(resolved.splitlines())
    if kept_entries is None or resolved_entries is None:
        return
    if _row_key_counts(kept_entries) - _row_key_counts(resolved_entries):
        raise LedgerNormalisationResolutionError("resolution drops a row of the kept side")
    if _entries_follow_created_at(kept_entries) and not _entries_follow_created_at(resolved_entries):
        raise LedgerNormalisationResolutionError("resolution leaves the ledger out of created_at order")


def assert_resolution_keeps_rows(path: str, kept: str, resolved: str) -> None:
    with open(path, encoding="utf-8", newline="") as f:
        written = f.read()
    if written != resolved or not _keeps_kept_rows(kept.splitlines(), written.splitlines()):
        raise LedgerRewriteError(f"Ledger {path} was rewritten: a kept row was dropped or moved")


class LedgerReconciler:
    @staticmethod
    def extract_valid_ledger_rows(content: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for line in content.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith(_CONFLICT_MARKERS):
                continue
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    rows.append(parsed)
                else:
                    logger.warning("Skipping non-dictionary JSON ledger line: %s", stripped[:_LOG_PREVIEW_LIMIT])
            except Exception:
                logger.debug("Skipping unparseable ledger line: %s", stripped[:_LOG_PREVIEW_LIMIT])
        return rows

    @staticmethod
    def _has_conflict_marker_lines(content: str) -> bool:
        return any(line.startswith(_CONFLICT_MARKERS) for line in content.splitlines())

    @staticmethod
    def _split_conflict_sides(content: str) -> tuple[list[str], list[str]]:
        ours: list[str] = []
        theirs: list[str] = []
        section = "both"
        for line in content.splitlines(keepends=True):
            marker = line[:_CONFLICT_MARKER_LEN]
            if marker in _SECTION_AFTER_MARKER:
                section = _SECTION_AFTER_MARKER[marker]
                continue
            if section in ("both", "ours"):
                ours.append(line)
            if section in ("both", "theirs"):
                theirs.append(line)
        return ours, theirs

    @staticmethod
    def _insertion_union(prefix_lines: list[str], other_lines: list[str]) -> str:
        kept = [line.rstrip("\r\n") for line in prefix_lines]
        incoming = [line.rstrip("\r\n") for line in other_lines if line.strip()]
        return "".join(f"{line}\n" for line in insert_incoming_lines(kept, incoming))

    @staticmethod
    def _normalisation_union(prefix_lines: list[str], other_lines: list[str]) -> str:
        normalised, other = _chronologically_normalised_first(prefix_lines, other_lines)
        return "".join(f"{line}\n" for line in resolve_normalisation_conflict(normalised, other))

    def resolve_append_only_conflict(self, content: str, prefix_side: PrefixSide = "ours") -> tuple[str, str]:
        if prefix_side not in _VALID_PREFIX_SIDES:
            raise ValueError(f"prefix_side must be 'ours' or 'theirs', not {prefix_side!r}")
        ours, theirs = self._split_conflict_sides(content)
        prefix_lines, other_lines = (theirs, ours) if prefix_side == "theirs" else (ours, theirs)
        if is_chronological_normalisation(prefix_lines, other_lines):
            return "".join(prefix_lines), self._normalisation_union(prefix_lines, other_lines)
        return "".join(prefix_lines), self._insertion_union(prefix_lines, other_lines)

    def reconcile_jsonl_ledger_conflict(self, content: str, prefix_side: PrefixSide = "ours") -> str:
        if not self._has_conflict_marker_lines(content):
            return content
        return self.resolve_append_only_conflict(content, prefix_side)[1]

    def _write_resolved_ledger(self, locked: TextIO, file_path: str, prefix: str, resolved: str) -> None:
        if not _keeps_kept_rows(prefix.splitlines(), resolved.splitlines()):
            raise LedgerRewriteError(f"Resolution of {file_path} drops or moves a row of the kept side")
        _assert_chronological_resolution(prefix, resolved)
        locked.flush()
        locked.buffer.truncate(0)
        locked.buffer.write(resolved.encode("utf-8"))
        locked.flush()
        assert_resolution_keeps_rows(file_path, prefix, resolved)

    def _resolve_ledger_under_lock(self, file_path: str, prefix_side: PrefixSide) -> None:
        with LedgerLock(file_path) as locked:
            with open(file_path, encoding="utf-8", newline="") as f:
                content = f.read()
            if self._has_conflict_marker_lines(content):
                prefix, resolved = self.resolve_append_only_conflict(content, prefix_side)
                self._write_resolved_ledger(locked, file_path, prefix, resolved)

    def reconcile_ledger_file(self, file_path: str, prefix_side: PrefixSide = "ours") -> bool:
        if not os.path.exists(file_path):
            logger.error("Failed to reconcile ledger file '%s': it does not exist", file_path)
            return False
        try:
            self._resolve_ledger_under_lock(file_path, prefix_side)
            return True
        except (LedgerRewriteError, LedgerNormalisationResolutionError):
            raise
        except Exception as exc:
            logger.error("Failed to reconcile ledger file '%s': %s", file_path, exc)
            return False

    def reconcile_ledgers(self, repo_dir: str, prefix_side: PrefixSide = "ours") -> list[str]:
        resolved: list[str] = []
        for rel_path in LEDGER_REL_PATHS:
            full_path = os.path.join(repo_dir, rel_path)
            try:
                with open(full_path, encoding="utf-8") as f:
                    content = f.read()
            except (OSError, UnicodeDecodeError):
                continue
            if self._has_conflict_marker_lines(content) and self.reconcile_ledger_file(full_path, prefix_side):
                resolved.append(rel_path)
        return resolved

    def _ledgers_with_conflict_markers(self, repo_dir: str) -> list[str]:
        found: list[str] = []
        for rel_path in LEDGER_REL_PATHS:
            full_path = os.path.join(repo_dir, rel_path)
            with contextlib.suppress(OSError, UnicodeDecodeError), open(full_path, encoding="utf-8") as f:
                if self._has_conflict_marker_lines(f.read()):
                    found.append(rel_path)
        return found

    def _resolve_conflicting_ledger(self, repo_dir: str, rel_path: str) -> bool:
        full_path = os.path.join(repo_dir, rel_path)
        return os.path.exists(full_path) and self.reconcile_ledger_file(full_path)


_DEFAULT_RECONCILER = LedgerReconciler()

extract_valid_ledger_rows = _DEFAULT_RECONCILER.extract_valid_ledger_rows
_has_conflict_marker_lines = _DEFAULT_RECONCILER._has_conflict_marker_lines
_split_conflict_sides = _DEFAULT_RECONCILER._split_conflict_sides
_insertion_union = _DEFAULT_RECONCILER._insertion_union
resolve_append_only_conflict = _DEFAULT_RECONCILER.resolve_append_only_conflict
reconcile_jsonl_ledger_conflict = _DEFAULT_RECONCILER.reconcile_jsonl_ledger_conflict
reconcile_ledger_file = _DEFAULT_RECONCILER.reconcile_ledger_file
reconcile_ledgers = _DEFAULT_RECONCILER.reconcile_ledgers
_write_resolved_ledger = _DEFAULT_RECONCILER._write_resolved_ledger
_resolve_ledger_under_lock = _DEFAULT_RECONCILER._resolve_ledger_under_lock
_ledgers_with_conflict_markers = _DEFAULT_RECONCILER._ledgers_with_conflict_markers
_resolve_conflicting_ledger = _DEFAULT_RECONCILER._resolve_conflicting_ledger
