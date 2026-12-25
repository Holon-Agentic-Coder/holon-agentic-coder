from __future__ import annotations

import contextlib
import json
import os
import subprocess
from collections import Counter
from dataclasses import dataclass
from typing import Literal

from sandbox_executor.ledger.fragments import FRAGMENT_SUFFIX, LEDGER_DIR_REL, LEDGER_NAMES, PENDING_DIR_REL
from sandbox_executor.ledger.reconcile import _row_identity

DeletedSide = Literal["ours", "theirs"]

_SIDE_LABELS: dict[DeletedSide, str] = {
    "ours": "the side merged into (ours)",
    "theirs": "the side merged in (theirs)",
}
_PREVIEW_LIMIT = 160
_GIT_TIMEOUT_SECONDS = 60


class PromotedFragmentRefused(ValueError):
    pass


def canonical_ledger_of(path: str) -> str | None:
    kind_dir, _, file_name = path.rpartition("/")
    pending_dir, _, kind = kind_dir.rpartition("/")
    ledger_name = f"{kind}{FRAGMENT_SUFFIX}"
    if pending_dir != PENDING_DIR_REL or ledger_name not in LEDGER_NAMES or not file_name.endswith(FRAGMENT_SUFFIX):
        return None
    return f"{LEDGER_DIR_REL}/{ledger_name}"


@dataclass(frozen=True)
class FragmentConflict:
    path: str
    base: bytes
    changed: bytes
    canonical: bytes | None
    deleted_side: DeletedSide

    @property
    def canonical_path(self) -> str:
        return canonical_ledger_of(self.path) or f"the canonical ledger of {self.path}"

    def refusal(self, reason: str) -> PromotedFragmentRefused:
        label = _SIDE_LABELS[self.deleted_side]
        return PromotedFragmentRefused(f"{self.path} refused: the fragment was deleted on {label}; {reason}")


def _split_rows(data: bytes) -> list[bytes]:
    # why: rows are compared byte for byte, so only the newline byte splits; CR, blank rows and U+2028 stay in a row
    rows = data.split(b"\n")
    return rows[:-1] if rows[-1] == b"" else rows


def _row_text(row: bytes) -> str:
    return row.decode("utf-8", errors="replace")


def _preview(row: bytes) -> str:
    return _row_text(row)[:_PREVIEW_LIMIT]


def _is_json_object(row: bytes) -> bool:
    try:
        return isinstance(json.loads(row.decode("utf-8")), dict)
    except ValueError:
        return False


def _require_parseable_rows(conflict: FragmentConflict, rows: list[bytes], side_name: str) -> None:
    for number, row in enumerate(rows, start=1):
        if not _is_json_object(row):
            raise conflict.refusal(f"line {number} of {side_name} cannot be parsed: {_preview(row)!r}")


def _require_base_prefix(conflict: FragmentConflict, base_rows: list[bytes], changed_rows: list[bytes]) -> None:
    for index, row in enumerate(base_rows):
        if index >= len(changed_rows) or changed_rows[index] != row:
            reason = f"merge base row {index + 1} was changed, removed or reordered on the changed side"
            raise conflict.refusal(f"{reason}: {_preview(row)!r}")


def _require_base_canonical_once(conflict: FragmentConflict, base_rows: list[bytes], canonical: Counter[bytes]) -> None:
    for row in base_rows:
        if canonical[row] == 0:
            raise conflict.refusal(f"merge base row is not canonical in {conflict.canonical_path}: {_preview(row)!r}")
        if canonical[row] > 1:
            reason = f"merge base row is canonical more than once in {conflict.canonical_path}"
            raise conflict.refusal(f"{reason}: {_preview(row)!r}")


def _kept_added_rows(conflict: FragmentConflict, added_rows: list[bytes], canonical_rows: list[bytes]) -> list[bytes]:
    canonical = Counter(canonical_rows)
    canonical_identities = {_row_identity(_row_text(row)) for row in canonical_rows}
    kept: list[bytes] = []
    for row in added_rows:
        if canonical[row] > 1:
            reason = f"added row is canonical more than once in {conflict.canonical_path}"
            raise conflict.refusal(f"{reason}: {_preview(row)!r}")
        if canonical[row] == 1:
            continue
        if _row_identity(_row_text(row)) in canonical_identities:
            reason = f"added row equals a row of {conflict.canonical_path} only after normalisation"
            raise conflict.refusal(f"{reason}: {_preview(row)!r}")
        kept.append(row)
    return kept


def kept_fragment_rows(conflict: FragmentConflict) -> list[bytes]:
    if conflict.canonical is None:
        raise conflict.refusal(f"the canonical ledger {conflict.canonical_path} cannot be read on that side")
    base_rows, changed_rows = _split_rows(conflict.base), _split_rows(conflict.changed)
    _require_parseable_rows(conflict, base_rows, "the merge base")
    _require_parseable_rows(conflict, changed_rows, "the changed side")
    _require_base_prefix(conflict, base_rows, changed_rows)
    canonical_rows = _split_rows(conflict.canonical)
    _require_base_canonical_once(conflict, base_rows, Counter(canonical_rows))
    return _kept_added_rows(conflict, changed_rows[len(base_rows) :], canonical_rows)


def _git(worktree: str, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", *args], cwd=worktree, capture_output=True, check=False, timeout=_GIT_TIMEOUT_SECONDS)


def _git_blob(worktree: str, spec: str) -> bytes | None:
    res = _git(worktree, "cat-file", "blob", spec)
    return res.stdout if res.returncode == 0 else None


def _fragment_conflict(worktree: str, path: str) -> FragmentConflict | None:
    canonical_path = canonical_ledger_of(path)
    if canonical_path is None:
        return None
    base, ours, theirs = (_git_blob(worktree, f":{stage}:{path}") for stage in (1, 2, 3))
    if base is None or (ours is None) == (theirs is None):
        return None
    deleted_side: DeletedSide = "ours" if ours is None else "theirs"
    # why: the deleting side carries the target's promotion; the changed side's canonical ledger predates it
    canonical_ref = "HEAD" if deleted_side == "ours" else "MERGE_HEAD"
    canonical = _git_blob(worktree, f"{canonical_ref}:{canonical_path}")
    return FragmentConflict(path, base, ours or theirs or b"", canonical, deleted_side)


def _stage_kept_rows(worktree: str, conflict: FragmentConflict, kept: list[bytes]) -> None:
    target = os.path.join(worktree, conflict.path)
    if kept:
        with open(target, "wb") as handle:
            handle.write(b"".join(row + b"\n" for row in kept))
        staged = _git(worktree, "add", "--", conflict.path)
    else:
        staged = _git(worktree, "rm", "-q", "--cached", "--ignore-unmatch", "--", conflict.path)
        with contextlib.suppress(FileNotFoundError):
            os.remove(target)
    if staged.returncode != 0 or _git(worktree, "ls-files", "-u", "--", conflict.path).stdout:
        raise conflict.refusal("the kept rows could not be staged")


def settle_promoted_fragment(worktree: str, path: str) -> bool:
    conflict = _fragment_conflict(worktree, path)
    if conflict is None:
        return False
    _stage_kept_rows(worktree, conflict, kept_fragment_rows(conflict))
    return True
