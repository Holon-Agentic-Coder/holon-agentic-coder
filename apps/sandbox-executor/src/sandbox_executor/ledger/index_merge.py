from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from sandbox_executor.ledger.fragments import FRAGMENT_SUFFIX, LEDGER_DIR_REL, PENDING_DIR_REL
from sandbox_executor.ledger.order import interleave_by_instant
from sandbox_executor.ledger.promoted_fragment import (
    PREVIEW_LIMIT,
    PromotedFragmentRefused,
    _fragment_conflict,
    is_json_object,
    kept_fragment_rows,
    settle_promoted_fragment,
)
from sandbox_executor.ledger.reconcile import (
    _CONFLICT_MARKERS,
    ConflictResolutionError,
    _line_instant,
)
from sandbox_executor.ledger.row_clash import refuse_clashing_rows

LEDGER_DIR_PREFIX = f"{LEDGER_DIR_REL}/"
_PENDING_DIR_PREFIX = f"{PENDING_DIR_REL}/"
_BASE_ROWS_CHANGED = "ledger conflict is not append-only: {side} removed, rewrote or reordered a row of the merge base"
_ROW_ORDERS_DISAGREE = "ledger conflict is not append-only: the rows of theirs cannot keep their order next to ours"
_STAGE_NAMES = {1: "the merge base", 2: "ours", 3: "theirs"}
_GIT_TIMEOUT_SECONDS = 60
_CONFLICT_MARKER_BYTES = tuple(marker.encode() for marker in _CONFLICT_MARKERS)
_PLACED_LAST = datetime.max.replace(tzinfo=UTC)


@dataclass(frozen=True)
class LedgerGit:
    options: tuple[str, ...] = ()
    env: Mapping[str, str] | None = None

    def output(self, repo_dir: str, *args: str) -> bytes | None:
        res = subprocess.run(
            ["git", *self.options, *args],
            cwd=repo_dir,
            env=self.env,
            capture_output=True,
            check=False,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
        return res.stdout if res.returncode == 0 else None


INHERITED_GIT = LedgerGit()


def ledger_name_of_path(path: str) -> str | None:
    directory, _, file_name = path.rpartition("/")
    if not file_name.endswith(FRAGMENT_SUFFIX) or ".." in directory.split("/"):
        return None
    if directory in (LEDGER_DIR_REL, PENDING_DIR_REL):
        return file_name
    if directory.startswith(_PENDING_DIR_PREFIX):
        kind = directory.removeprefix(_PENDING_DIR_PREFIX).partition("/")[0]
        return f"{kind}{FRAGMENT_SUFFIX}"
    return None


def is_ledger_path(path: str) -> bool:
    return ledger_name_of_path(path) is not None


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


def _refuse_added_rows_ending_in_carriage_return(side_lines: list[str], added: list[int], side: str) -> None:
    for position in added:
        if side_lines[position].endswith("\r"):
            raise ConflictResolutionError(f"line {position + 1} of {side} ends in a carriage return")


def _refuse_leading_untimed_row(side_lines: list[str], added: list[int]) -> None:
    added_positions = set(added)
    has_timed_predecessor = False
    leading_untimed: str | None = None
    for position, line in enumerate(side_lines):
        timed = _line_instant(line) is not None
        if timed and leading_untimed is not None and position in added_positions:
            preview = leading_untimed[:PREVIEW_LIMIT]
            raise ConflictResolutionError(f"row without created_at has no predecessor on theirs: {preview}")
        if not timed and not has_timed_predecessor and leading_untimed is None and position in added_positions:
            leading_untimed = line
        # why: insertion only sees added rows, so a base row is no timed predecessor for an added untimed row
        has_timed_predecessor = has_timed_predecessor or (timed and position in added_positions)


def _rows_added_around_base(base_lines: list[str], side_lines: list[str], side: str) -> list[int]:
    added, matched_base_rows, last_base_position = _added_row_positions(base_lines, side_lines)
    if matched_base_rows < len(base_lines):
        raise ConflictResolutionError(_BASE_ROWS_CHANGED.format(side=side))
    base_rows = set(base_lines)
    # why: a copy of a base row among the base rows is a rewrite the exact-prefix rule refused; a tail copy is not
    if any(position < last_base_position and side_lines[position] in base_rows for position in added):
        raise ConflictResolutionError(_BASE_ROWS_CHANGED.format(side=side))
    _refuse_blank_added_rows(side_lines, added, side)
    _refuse_added_rows_ending_in_carriage_return(side_lines, added, side)
    return added


def _latest_instants(lines: list[str]) -> list[datetime | None]:
    latest: datetime | None = None
    reached: list[datetime | None] = []
    for line in lines:
        instant = _line_instant(line)
        if instant is not None and (latest is None or instant > latest):
            latest = instant
        reached.append(latest)
    return reached


def _insert_in_their_order(ours_lines: list[str], theirs_lines: list[str], incoming: list[int]) -> list[str]:
    held = set(ours_lines)
    ours_latest, theirs_latest = _latest_instants(ours_lines), _latest_instants(theirs_lines)
    first_timed_incoming = next(
        (position for position in incoming if _line_instant(theirs_lines[position]) is not None), len(theirs_lines)
    )
    merged: list[str] = []
    settled: set[str] = set()
    gap_start = 0
    gap_rows: list[tuple[datetime, str]] = []
    for position, line in enumerate(theirs_lines):
        if line in settled:
            continue
        settled.add(line)
        if line not in held:
            # why: a row is placed at the latest instant theirs reached, so no row of theirs overtakes an earlier one
            latest = theirs_latest[position] if position >= first_timed_incoming else None
            gap_rows.append((latest or _PLACED_LAST, line))
            continue
        try:
            shared_at = ours_lines.index(line, gap_start)
        except ValueError:
            # why: ours holds this row only above a row theirs holds before it, which the order check below refuses
            continue
        # why: created_at places a row only between the rows both sides hold around it, so it crosses neither of them
        merged += interleave_by_instant(ours_lines[gap_start:shared_at], ours_latest[gap_start:shared_at], gap_rows)
        merged.append(line)
        gap_start, gap_rows = shared_at + 1, []
    merged += interleave_by_instant(ours_lines[gap_start:], ours_latest[gap_start:], gap_rows)
    remaining = iter(merged)
    # why: a merge that moved a row of theirs fails the append-only check against theirs and the next merge with it
    if not all(line in remaining for line in dict.fromkeys(theirs_lines)):
        raise ConflictResolutionError(_ROW_ORDERS_DISAGREE)
    return merged


def interleave_ledger_rows(
    base_lines: list[str], ours_lines: list[str], theirs_lines: list[str], ledger_name: str | None = None
) -> list[str]:
    # why: ours stays in place, but a changed merge-base row on ours must still refuse resolution
    kept = _rows_added_around_base(base_lines, ours_lines, "ours")
    incoming = _rows_added_around_base(base_lines, theirs_lines, "theirs")
    # why: an incoming untimed row without a timed predecessor goes last, so a later timed row would overtake it
    _refuse_leading_untimed_row(theirs_lines, incoming)
    incoming_rows = [theirs_lines[position] for position in incoming]
    if ledger_name is not None:
        refuse_clashing_rows(ledger_name, [ours_lines[position] for position in kept], incoming_rows)
    return _insert_in_their_order(ours_lines, theirs_lines, incoming)


def _staged_rows(git: LedgerGit, repo_dir: str, stage: int, path: str) -> list[str] | None:
    # why: rows are read as bytes and split on the newline byte only, so CR bytes and U+2028 stay inside their row
    data = git.output(repo_dir, "cat-file", "blob", f":{stage}:{path}")
    if data is None:
        return None
    rows = data.split(b"\n")
    try:
        lines = [row.decode("utf-8") for row in (rows[:-1] if rows[-1] == b"" else rows)]
    except UnicodeDecodeError as exc:
        raise ConflictResolutionError(f"{path} refused: {_STAGE_NAMES[stage]} is not UTF-8 text") from exc
    for number, line in enumerate(lines, start=1):
        # why: blank rows are left to the blank-row and merge-base rules, which name the side that added them
        if line.strip() and not is_json_object(line):
            raise ConflictResolutionError(
                f"{path} refused: line {number} of {_STAGE_NAMES[stage]} is not a JSON object"
            )
    return lines


def merged_ledger_bytes(repo_dir: str, path: str, git: LedgerGit = INHERITED_GIT) -> bytes:
    ledger_name = ledger_name_of_path(path)
    if ledger_name is None:
        raise ConflictResolutionError(f"{path} refused: not a ledger path")
    base, ours, theirs = (_staged_rows(git, repo_dir, stage, path) for stage in _STAGE_NAMES)
    if ours is None and theirs is None:
        raise ConflictResolutionError(f"{path} refused: no unmerged index entry, so it has no two sides to merge")
    if ours is None or theirs is None:
        raise ConflictResolutionError(f"{path} refused: modify/delete conflict")
    try:
        merged = interleave_ledger_rows(base or [], ours, theirs, ledger_name)
    except ConflictResolutionError as exc:
        raise ConflictResolutionError(f"{path} refused: {exc}") from exc
    return b"".join(f"{line}\n".encode() for line in merged)


def _merged_unless_promoted(repo_dir: str, path: str, git: LedgerGit) -> bytes | None:
    # why: settling a promoted fragment runs plain git, so only the inherited environment may reach it
    promoted = _fragment_conflict(repo_dir, path) if git == INHERITED_GIT else None
    if promoted is None:
        return merged_ledger_bytes(repo_dir, path, git)
    try:
        kept_fragment_rows(promoted)
    except PromotedFragmentRefused as exc:
        raise ConflictResolutionError(str(exc)) from exc
    return None


def _write_and_stage(repo_dir: str, path: str, merged: bytes | None, git: LedgerGit) -> None:
    if merged is None:
        try:
            settle_promoted_fragment(repo_dir, path)
        except PromotedFragmentRefused as exc:
            raise ConflictResolutionError(str(exc)) from exc
        return
    with open(os.path.join(repo_dir, path), "wb") as f:
        f.write(merged)
    if git.output(repo_dir, "add", "--", path) is None:
        raise ConflictResolutionError(f"{path} could not be staged after resolution")


def resolve_ledger_conflicts(repo_dir: str, paths: Sequence[str], git: LedgerGit = INHERITED_GIT) -> None:
    # why: every merge is computed before the first write, so a refused ledger leaves the others untouched
    merged_by_path = {path: _merged_unless_promoted(repo_dir, path, git) for path in paths}
    for path, merged in merged_by_path.items():
        _write_and_stage(repo_dir, path, merged, git)


def _resolve_ledger_file(repo_dir: str, path: str) -> None:
    merged = _merged_unless_promoted(repo_dir, path, INHERITED_GIT)
    _write_and_stage(repo_dir, path, merged, INHERITED_GIT)


def unmerged_paths(repo_dir: str, git: LedgerGit = INHERITED_GIT) -> list[str]:
    listed = git.output(repo_dir, "diff", "--name-only", "--diff-filter=U") or b""
    return [path for path in listed.decode("utf-8", errors="surrogateescape").splitlines() if path.strip()]


def holds_conflict_markers(repo_dir: str, path: str) -> bool:
    try:
        with open(os.path.join(repo_dir, path), "rb") as checked_out:
            rows = checked_out.read().split(b"\n")
    except OSError:
        return False
    return any(row.startswith(_CONFLICT_MARKER_BYTES) for row in rows)


def resolve_ledger_only_conflicts(repo_dir: str) -> bool:
    paths = unmerged_paths(repo_dir)
    if not paths:
        return False
    outside_ledger = sorted(path for path in paths if not is_ledger_path(path))
    if outside_ledger:
        raise ConflictResolutionError(f"outside holon-knowledge/ledger/*.jsonl: {', '.join(outside_ledger)}")
    resolve_ledger_conflicts(repo_dir, paths)
    return True
