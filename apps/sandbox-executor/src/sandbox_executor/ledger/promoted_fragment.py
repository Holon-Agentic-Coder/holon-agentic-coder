from __future__ import annotations

import json
import os
import re
import subprocess
from collections import Counter
from collections.abc import Sequence

from sandbox_executor.git import run_git
from sandbox_executor.ledger.fragments import FRAGMENT_SUFFIX, LEDGER_DIR_REL, LEDGER_NAMES, PENDING_DIR_REL
from sandbox_executor.ledger.reconcile import ConflictResolutionError, _row_identity

_ROW_PREVIEW_LIMIT = 200
_BASE_ROWS_CHANGED = "ledger conflict is not append-only: {side} removed, rewrote or reordered a row of the merge base"
_EXTRA_BASE_ROW_COPY = "ledger conflict is not append-only: {side} holds an extra copy of a merge base row"
_NOT_CANONICAL = "merge base row is not in the canonical ledger"
_CANONICAL_MORE_THAN_ONCE = "row is in the canonical ledger more than once"
_CANONICAL_ONLY_AFTER_NORMALISATION = "row equals a canonical row only after normalisation"
_PENDING_FRAGMENT = re.compile(
    rf"{re.escape(PENDING_DIR_REL)}/(?P<kind>{'|'.join(name.removesuffix(FRAGMENT_SUFFIX) for name in LEDGER_NAMES)})"
    rf"/[^/]+{re.escape(FRAGMENT_SUFFIX)}"
)


class PromotedFragmentRefusal(ConflictResolutionError):
    pass


def git_blob_bytes(worktree: str, object_name: str) -> bytes | None:
    # why: a text read translates CRLF and splits on U+2028, which would rewrite rows instead of keeping their bytes
    res = subprocess.run(
        ["git", "cat-file", "blob", object_name], cwd=worktree, capture_output=True, check=False, timeout=60
    )
    return res.stdout if res.returncode == 0 else None


def ledger_rows(data: bytes) -> list[bytes]:
    rows = data.split(b"\n")
    return rows[:-1] if rows[-1] == b"" else rows


def row_preview(row: str | bytes) -> str:
    text = row.decode("utf-8", errors="replace") if isinstance(row, bytes) else row
    return text[:_ROW_PREVIEW_LIMIT]


def _row_failure(row_number: int, row: str | bytes) -> str:
    return f"row {row_number}: {row_preview(row)}"


def _is_json_object(row: bytes) -> bool:
    try:
        return isinstance(json.loads(row.decode("utf-8")), dict)
    except ValueError:
        return False


def require_parsable_rows(rows: Sequence[bytes], *, json_objects: bool) -> None:
    for number, row in enumerate(rows, start=1):
        parsable = _is_json_object(row) if json_objects else bool(row.strip())
        if not parsable:
            raise ConflictResolutionError(f"line {number} cannot be parsed: {row_preview(row)}")


def rows_added_around_base[Row: (str, bytes)](base: list[Row], side: list[Row], side_label: str) -> list[Row]:
    base_rows = set(base)
    matched_base_rows = 0
    added_rows: list[Row] = []
    extra_copy: tuple[int, Row] | None = None
    for number, row in enumerate(side, start=1):
        if matched_base_rows < len(base) and row == base[matched_base_rows]:
            matched_base_rows += 1
            continue
        if matched_base_rows < len(base) and row in base_rows and extra_copy is None:
            extra_copy = (number, row)
        added_rows.append(row)
    if matched_base_rows < len(base):
        missing = _row_failure(matched_base_rows + 1, base[matched_base_rows])
        raise ConflictResolutionError(f"{_BASE_ROWS_CHANGED.format(side=side_label)}: merge base {missing}")
    if extra_copy is not None:
        raise ConflictResolutionError(f"{_EXTRA_BASE_ROW_COPY.format(side=side_label)}: {_row_failure(*extra_copy)}")
    return added_rows


def _canonical_ledger_of(path: str) -> str | None:
    match = _PENDING_FRAGMENT.fullmatch(path)
    return f"{LEDGER_DIR_REL}/{match['kind']}{FRAGMENT_SUFFIX}" if match else None


def _utf8_text(data: bytes | None) -> str | None:
    try:
        return data.decode("utf-8") if data is not None else None
    except UnicodeDecodeError:
        return None


def _canonical_rows(worktree: str, deleting_rev: str, canonical_path: str) -> list[bytes]:
    # why: the deleting commit carries the promotion; the changed side and the merged index never prove a row canonical
    data = git_blob_bytes(worktree, f"{deleting_rev}:{canonical_path}")
    if data is None or _utf8_text(data) is None:
        raise ConflictResolutionError(f"the canonical ledger {canonical_path} at {deleting_rev} cannot be read")
    return ledger_rows(data)


def _row_refusal(reason: str, changed: list[bytes], row: bytes) -> ConflictResolutionError:
    return ConflictResolutionError(f"{reason}: {_row_failure(changed.index(row) + 1, row)}")


def _base_rows_canonical_once(base: list[bytes], changed: list[bytes], canonical_counts: Counter[bytes]) -> None:
    for row in base:
        if canonical_counts[row] == 0:
            raise _row_refusal(_NOT_CANONICAL, changed, row)
        if canonical_counts[row] > 1:
            raise _row_refusal(_CANONICAL_MORE_THAN_ONCE, changed, row)


def _kept_added_rows(added: list[bytes], changed: list[bytes], canonical: list[bytes]) -> list[bytes]:
    canonical_counts = Counter(canonical)
    canonical_identities = {_row_identity(row.decode("utf-8")) for row in canonical}
    kept: list[bytes] = []
    for row in added:
        if canonical_counts[row] > 1:
            raise _row_refusal(_CANONICAL_MORE_THAN_ONCE, changed, row)
        if canonical_counts[row] == 1:
            continue
        if _row_identity(row.decode("utf-8")) in canonical_identities:
            raise _row_refusal(_CANONICAL_ONLY_AFTER_NORMALISATION, changed, row)
        kept.append(row)
    return kept


def _kept_rows(worktree: str, path: str, deleting_rev: str, base_data: bytes, changed_data: bytes) -> list[bytes]:
    canonical_path = _canonical_ledger_of(path)
    if canonical_path is None:
        raise ConflictResolutionError("only a promoted pending fragment resolves a modify/delete conflict")
    canonical = _canonical_rows(worktree, deleting_rev, canonical_path)
    base, changed = ledger_rows(base_data), ledger_rows(changed_data)
    require_parsable_rows(base, json_objects=True)
    require_parsable_rows(changed, json_objects=True)
    added = rows_added_around_base(base, changed, "the changed side")
    _base_rows_canonical_once(base, changed, Counter(canonical))
    return _kept_added_rows(added, changed, canonical)


def _stage_kept_rows(worktree: str, path: str, kept: list[bytes]) -> None:
    if kept:
        target = os.path.join(worktree, path)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as handle:
            handle.write(b"".join(row + b"\n" for row in kept))
        staged = run_git(["add", "--", path], cwd=worktree, check=False)
    else:
        staged = run_git(["rm", "-q", "-f", "--", path], cwd=worktree, check=False)
    if staged.returncode != 0:
        raise ConflictResolutionError("the resolved fragment could not be staged")


def resolve_promoted_fragment(worktree: str, path: str) -> bool:
    base, ours, theirs = (git_blob_bytes(worktree, f":{stage}:{path}") for stage in (1, 2, 3))
    if base is None or (ours is None) == (theirs is None):
        return False
    deleting_rev, label = ("HEAD", "the side merged into") if ours is None else ("MERGE_HEAD", "the side merged in")
    changed = theirs if ours is None else ours
    try:
        kept = _kept_rows(worktree, path, deleting_rev, base, changed or b"")
        _stage_kept_rows(worktree, path, kept)
    except ConflictResolutionError as exc:
        raise PromotedFragmentRefusal(f"{path} refused (deleted on {label}): {exc}") from exc
    return True
