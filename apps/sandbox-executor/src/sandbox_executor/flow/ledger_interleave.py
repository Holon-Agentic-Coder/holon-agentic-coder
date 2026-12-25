from __future__ import annotations

import json
import os
import subprocess

from sandbox_executor.flow.ledger_reconcile import ConflictResolutionError
from sandbox_executor.git import run_git
from sandbox_executor.ledger.fragments import PENDING_DIR_REL
from sandbox_executor.ledger.promoted_fragment import PromotedFragmentRefused, settle_promoted_fragment
from sandbox_executor.ledger.reconcile import (
    _line_instant,
    insert_incoming_lines,
    resolve_normalisation_conflict,
    side_reorders_base_chronologically,
)

LEDGER_DIR_PREFIX = "holon-knowledge/ledger/"
_BASE_ROWS_CHANGED = "ledger conflict is not append-only: {side} removed, rewrote or reordered a row of the merge base"
_PREVIEW_LIMIT = 160


def _appended_tail(base_lines: list[str], side_lines: list[str], side: str) -> list[str]:
    if side_lines[: len(base_lines)] != base_lines:
        raise ConflictResolutionError(_BASE_ROWS_CHANGED.format(side=side))
    return side_lines[len(base_lines) :]


def _added_row_positions(base_lines: list[str], side_lines: list[str]) -> tuple[list[int], int, int]:
    matched_base_rows, last_base_position = 0, -1
    added: list[int] = []
    for position, line in enumerate(side_lines):
        if matched_base_rows < len(base_lines) and line == base_lines[matched_base_rows]:
            matched_base_rows, last_base_position = matched_base_rows + 1, position
        else:
            added.append(position)
    return added, matched_base_rows, last_base_position


def _refuse_blank_added_rows(side_lines: list[str], added: list[int], side: str) -> None:
    for position in added:
        if not side_lines[position].strip():
            raise ConflictResolutionError(f"line {position + 1} of {side} is blank and cannot be placed")


def _refuse_leading_untimed_row(side_lines: list[str], added: list[int]) -> None:
    added_positions = set(added)
    has_timed_predecessor = False
    leading_untimed: str | None = None
    for position, line in enumerate(side_lines):
        timed = _line_instant(line) is not None
        if timed and leading_untimed is not None and position in added_positions:
            preview = leading_untimed[:_PREVIEW_LIMIT]
            raise ConflictResolutionError(f"row without created_at has no predecessor on theirs: {preview}")
        if not timed and not has_timed_predecessor and leading_untimed is None and position in added_positions:
            leading_untimed = line
        has_timed_predecessor = has_timed_predecessor or timed


def _rows_added_around_base(base_lines: list[str], side_lines: list[str], side: str) -> list[int]:
    added, matched_base_rows, last_base_position = _added_row_positions(base_lines, side_lines)
    if matched_base_rows < len(base_lines):
        raise ConflictResolutionError(_BASE_ROWS_CHANGED.format(side=side))
    base_rows = set(base_lines)
    # why: a copy of a base row among the base rows is a rewrite the exact-prefix rule refused; a tail copy is not
    if any(position < last_base_position and side_lines[position] in base_rows for position in added):
        raise ConflictResolutionError(_BASE_ROWS_CHANGED.format(side=side))
    return added


def _rows_are_bare(*sides: list[str]) -> bool:
    return all(line and line == line.strip() for lines in sides for line in lines)


def _chronological_normalisation_resolution(
    base_lines: list[str], ours_lines: list[str], theirs_lines: list[str]
) -> list[str] | None:
    # why: a same-multiset reordering keeps its side's order; any row-content change on the other side still refuses
    # why: the normalisation path keeps the exact-prefix rule; widening it is outside the inserted-rows intent
    # why: normalisation rewrites rows stripped, so a side with CR bytes or blank rows must take the byte-exact path
    if not _rows_are_bare(base_lines, ours_lines, theirs_lines):
        return None
    if side_reorders_base_chronologically(base_lines, ours_lines):
        try:
            tail = _appended_tail(base_lines, theirs_lines, "theirs")
        except ConflictResolutionError:
            return None
        return resolve_normalisation_conflict(ours_lines, tail)
    if side_reorders_base_chronologically(base_lines, theirs_lines):
        try:
            tail = _appended_tail(base_lines, ours_lines, "ours")
        except ConflictResolutionError:
            return None
        return resolve_normalisation_conflict(theirs_lines, tail)
    return None


def interleave_ledger_rows(base_lines: list[str], ours_lines: list[str], theirs_lines: list[str]) -> list[str]:
    # why: ours stays in place, but a changed merge-base row on ours must still refuse resolution
    normalisation = _chronological_normalisation_resolution(base_lines, ours_lines, theirs_lines)
    if normalisation is not None:
        return normalisation
    _refuse_blank_added_rows(ours_lines, _rows_added_around_base(base_lines, ours_lines, "ours"), "ours")
    incoming = _rows_added_around_base(base_lines, theirs_lines, "theirs")
    _refuse_blank_added_rows(theirs_lines, incoming, "theirs")
    # why: an incoming untimed row without a timed predecessor goes last, so a later timed row would overtake it
    _refuse_leading_untimed_row(theirs_lines, incoming)
    return insert_incoming_lines(ours_lines, [theirs_lines[position] for position in incoming])


def _staged_rows(repo_dir: str, stage: int, path: str) -> list[str] | None:
    # why: rows are read as bytes and split on the newline byte only, so CR bytes and U+2028 stay inside their row
    res = subprocess.run(
        ["git", "cat-file", "blob", f":{stage}:{path}"], cwd=repo_dir, capture_output=True, check=False, timeout=60
    )
    if res.returncode != 0:
        return None
    rows = res.stdout.split(b"\n")
    try:
        return [row.decode("utf-8") for row in (rows[:-1] if rows[-1] == b"" else rows)]
    except UnicodeDecodeError as exc:
        raise ConflictResolutionError(f"{path} refused: stage {stage} is not UTF-8 text") from exc


def _is_json_object(line: str) -> bool:
    try:
        return isinstance(json.loads(line), dict)
    except ValueError:
        return False


def _refuse_broken_pending_rows(path: str, base_lines: list[str], side_lines: list[str], side: str) -> None:
    for position in _added_row_positions(base_lines, side_lines)[0]:
        if not _is_json_object(side_lines[position]):
            raise ConflictResolutionError(f"{path} refused: line {position + 1} of {side} is not a JSON object")


def _settled_as_promoted_fragment(repo_dir: str, path: str) -> bool:
    try:
        return settle_promoted_fragment(repo_dir, path)
    except PromotedFragmentRefused as exc:
        raise ConflictResolutionError(str(exc)) from exc


def _interleaved_stages(repo_dir: str, path: str) -> list[str]:
    base, ours, theirs = (_staged_rows(repo_dir, stage, path) for stage in (1, 2, 3))
    if ours is None or theirs is None:
        raise ConflictResolutionError(f"{path} refused: modify/delete conflict")
    base = base or []
    if path.startswith(f"{PENDING_DIR_REL}/"):
        _refuse_broken_pending_rows(path, base, ours, "ours")
        _refuse_broken_pending_rows(path, base, theirs, "theirs")
    try:
        return interleave_ledger_rows(base, ours, theirs)
    except ConflictResolutionError as exc:
        raise ConflictResolutionError(f"{path} refused: {exc}") from exc


def _resolve_ledger_file(repo_dir: str, path: str) -> None:
    if _settled_as_promoted_fragment(repo_dir, path):
        return
    lines = _interleaved_stages(repo_dir, path)
    with open(os.path.join(repo_dir, path), "wb") as f:
        f.write(b"".join(f"{line}\n".encode() for line in lines))
    if run_git(["add", path], cwd=repo_dir, check=False).returncode != 0:
        raise ConflictResolutionError(f"{path} could not be staged after resolution")


def resolve_ledger_only_conflicts(repo_dir: str) -> bool:
    res = run_git(["diff", "--name-only", "--diff-filter=U"], cwd=repo_dir, check=False)
    paths = [p.strip() for p in (res.stdout or "").splitlines() if p.strip()] if res.returncode == 0 else []
    if not paths:
        return False
    outside_ledger = sorted(p for p in paths if not (p.startswith(LEDGER_DIR_PREFIX) and p.endswith(".jsonl")))
    if outside_ledger:
        raise ConflictResolutionError(f"outside holon-knowledge/ledger/*.jsonl: {', '.join(outside_ledger)}")
    for path in paths:
        _resolve_ledger_file(repo_dir, path)
    return True
