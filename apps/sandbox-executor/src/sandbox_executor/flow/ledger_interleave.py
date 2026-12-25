from __future__ import annotations

import os

from sandbox_executor.flow.ledger_reconcile import ConflictResolutionError
from sandbox_executor.git import run_git
from sandbox_executor.ledger.reconcile import (
    insert_incoming_lines,
    resolve_normalisation_conflict,
    side_reorders_base_chronologically,
)

LEDGER_DIR_PREFIX = "holon-knowledge/ledger/"


def _base_rows_changed(side: str) -> ConflictResolutionError:
    return ConflictResolutionError(
        f"ledger conflict is not append-only: {side} removed, rewrote or reordered a row of the merge base"
    )


def _appended_tail(base_lines: list[str], side_lines: list[str], side: str) -> list[str]:
    if side_lines[: len(base_lines)] != base_lines:
        raise _base_rows_changed(side)
    return side_lines[len(base_lines) :]


def _rows_added_around_base(base_lines: list[str], side_lines: list[str], side: str) -> list[str]:
    matched_base_rows = 0
    added_rows: list[str] = []
    for line in side_lines:
        if matched_base_rows < len(base_lines) and line == base_lines[matched_base_rows]:
            matched_base_rows += 1
        else:
            added_rows.append(line)
    if matched_base_rows < len(base_lines):
        raise _base_rows_changed(side)
    return added_rows


def _chronological_normalisation_resolution(
    base_lines: list[str], ours_lines: list[str], theirs_lines: list[str]
) -> list[str] | None:
    # why: a same-multiset reordering keeps its side's order; any row-content change on the other side still refuses
    # why: the normalisation path keeps the exact-prefix rule; widening it is outside the inserted-rows intent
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
    _rows_added_around_base(base_lines, ours_lines, "ours")
    return insert_incoming_lines(ours_lines, _rows_added_around_base(base_lines, theirs_lines, "theirs"))


def _staged_lines(repo_dir: str, stage: int, path: str) -> list[str]:
    res = run_git(["show", f":{stage}:{path}"], cwd=repo_dir, check=False)
    if res.returncode != 0 or not isinstance(res.stdout, str):
        return []
    return [line for line in res.stdout.splitlines() if line.strip()]


def _resolve_ledger_file(repo_dir: str, path: str) -> None:
    try:
        lines = interleave_ledger_rows(*(_staged_lines(repo_dir, stage, path) for stage in (1, 2, 3)))
    except ConflictResolutionError as exc:
        raise ConflictResolutionError(f"{path} refused: {exc}") from exc
    with open(os.path.join(repo_dir, path), "w", encoding="utf-8") as f:
        f.write("".join(f"{line}\n" for line in lines))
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
