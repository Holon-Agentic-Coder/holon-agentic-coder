from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.ledger_commit import (
    _commit_ledger_rows,
    _ledger_branch,
    _LedgerCommit,
    _push_ledger_commit,
)
from sandbox_executor.git import run_git
from sandbox_executor.git_repository import GitCommandError
from sandbox_executor.ledger.fragments import LEDGER_DIR_REL, pending_rel_dir
from sandbox_executor.redaction import redact_agent_secrets

_INTENT_FRAGMENT_DIR = f"{pending_rel_dir('intents.jsonl')}/"
_CANONICAL_INTENTS = f"{LEDGER_DIR_REL}/intents.jsonl"


@dataclass(frozen=True)
class _DuplicateRepair:
    removed: tuple[str, ...] = ()
    skipped_reason: str | None = None
    commit_sha: str | None = None


@dataclass(frozen=True)
class _FragmentScan:
    later_copies: tuple[int, ...] = ()
    doubtful_copies: int = 0
    unparsable: bool = False

    @property
    def needs_attention(self) -> bool:
        return bool(self.later_copies or self.doubtful_copies)


def _intent_row_signature(raw: bytes) -> str | None:
    try:
        payload = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    payload.pop("created_at", None)
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _created_at(raw: bytes) -> datetime | None:
    try:
        stamp = json.loads(raw).get("created_at")
        instant = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except (ValueError, AttributeError, TypeError):
        return None
    return instant if instant.tzinfo else instant.replace(tzinfo=UTC)


def _ledger_rows(data: bytes) -> list[bytes]:
    lines = data.split(b"\n")
    # why: git blobs arrive through text-mode output that folds CRLF, while worktree rows are raw bytes.
    return [line.removesuffix(b"\r") for line in (lines[:-1] if lines[-1] == b"" else lines)]


def _is_unparsable(raw: bytes) -> bool:
    if not raw.strip():
        return False
    try:
        json.loads(raw)
    except ValueError:
        return True
    return False


def _is_later_copy(row: bytes, kept: bytes) -> bool:
    row_instant, kept_instant = _created_at(row), _created_at(kept)
    return row_instant is not None and kept_instant is not None and row_instant >= kept_instant


def _first_copies(rows: Sequence[bytes]) -> dict[str, bytes]:
    first: dict[str, bytes] = {}
    for row in rows:
        signature = _intent_row_signature(row)
        if signature is not None:
            first.setdefault(signature, row)
    return first


def _later_copies(
    fragment_rows: Sequence[bytes], kept_rows: Sequence[bytes], protected_rows: set[bytes]
) -> _FragmentScan:
    kept = _first_copies(kept_rows)
    marked: list[int] = []
    doubtful = 0
    for index, row in enumerate(fragment_rows):
        signature = _intent_row_signature(row)
        if signature is None:
            continue
        first = kept.setdefault(signature, row)
        if first == row:
            continue
        if row in protected_rows:
            doubtful += first not in protected_rows
        elif _is_later_copy(row, first):
            marked.append(index)
        else:
            doubtful += 1
    unparsable = any(_is_unparsable(row) for row in fragment_rows)
    return _FragmentScan(later_copies=tuple(marked), doubtful_copies=doubtful, unparsable=unparsable)


def _fragment_paths_at(repo: str, rev: str, run: Callable[..., Any]) -> list[str]:
    res = run(["ls-tree", "-r", "-z", "--name-only", rev, "--", _INTENT_FRAGMENT_DIR], cwd=repo, check=False)
    if res.returncode != 0:
        return []
    names = str(res.stdout or "").split("\0")
    return [name for name in names if name.startswith(_INTENT_FRAGMENT_DIR) and name.endswith(".jsonl")]


def _blob(repo: str, rev: str, path: str, run: Callable[..., Any]) -> bytes:
    res = run(["cat-file", "blob", f"{rev}:{path}"], cwd=repo, check=False)
    return str(res.stdout or "").encode("utf-8") if res.returncode == 0 else b""


def _verified_commit(repo: str, ref: str, run: Callable[..., Any]) -> str:
    res = run(["rev-parse", "--verify", "-q", f"{ref}^{{commit}}"], cwd=repo, check=False)
    return str(res.stdout or "").strip() if res.returncode == 0 else ""


def _head_branch(repo: str, run: Callable[..., Any]) -> str | None:
    res = run(["symbolic-ref", "--short", "-q", "HEAD"], cwd=repo, check=False)
    return str(res.stdout or "").strip() if res.returncode == 0 else None


def _scan_all(
    fragments: Mapping[str, bytes], canonical_rows: list[bytes], protected: Callable[[str], set[bytes]]
) -> dict[str, _FragmentScan]:
    return {
        path: _later_copies(_ledger_rows(data), canonical_rows, protected(path)) for path, data in fragments.items()
    }


def _target_and_merge_base(repo: str, target_branch: str, run: Callable[..., Any]) -> tuple[str, str] | str:
    target = _verified_commit(repo, f"refs/remotes/origin/{target_branch}", run) or _verified_commit(
        repo, f"refs/heads/{target_branch}", run
    )
    if not target:
        return f"target branch '{target_branch}' not found"
    res = run(["merge-base", "HEAD", target], cwd=repo, check=False)
    merge_base = str(res.stdout or "").strip() if res.returncode == 0 else ""
    return (target, merge_base) if merge_base else f"no merge base with '{target_branch}'"


def _ledger_is_dirty(repo: str, run: Callable[..., Any]) -> bool:
    res = run(["status", "--porcelain", "--untracked-files=all", "--", LEDGER_DIR_REL], cwd=repo, check=False)
    return res.returncode != 0 or bool(str(res.stdout or "").strip())


def _skip_notes(scans: Mapping[str, _FragmentScan]) -> str | None:
    notes = [f"{path}: unparsable row" for path, scan in scans.items() if scan.unparsable and scan.later_copies]
    notes += [
        f"{path}: {scan.doubtful_copies} copy(ies) not provably later"
        for path, scan in scans.items()
        if scan.doubtful_copies
    ]
    return "; ".join(notes) or None


def _without_lines(data: bytes, marked: Sequence[int]) -> bytes:
    dropped = set(marked)
    return b"\n".join(line for index, line in enumerate(data.split(b"\n")) if index not in dropped)


def _rewrite_fragments(repo: str, removable: Mapping[str, _FragmentScan]) -> list[str] | None:
    expected: dict[str, bytes] = {}
    for path, scan in removable.items():
        worktree_file = Path(repo) / path
        original = worktree_file.read_bytes()
        expected[path] = _without_lines(original, scan.later_copies)
        # why: the dropped copy is absent from the merge base and the target, so no row of shared history is edited.
        worktree_file.write_bytes(expected[path])
    if any((Path(repo) / path).read_bytes() != data for path, data in expected.items()):
        return None
    return [f"{path}:{index + 1}" for path, scan in removable.items() for index in scan.later_copies]


def _publish_repair(context: FlowContext, commit: _LedgerCommit, branch: str, run: Callable[..., Any]) -> None:
    if context.skip_push or not _verified_commit(context.target_worktree, f"refs/remotes/origin/{branch}", run):
        return
    _push_ledger_commit(context, commit, branch)


def _commit_rewritten(context: FlowContext, branch: str, removed: Sequence[str]) -> _LedgerCommit | None:
    message = f"ledger: drop {len(removed)} duplicate intent row(s) differing only in created_at"
    return _commit_ledger_rows(context.target_worktree, branch, message, context.log)


def _commit_repair(
    context: FlowContext, branch: str, removable: Mapping[str, _FragmentScan], run: Callable[..., Any]
) -> _DuplicateRepair:
    repo = context.target_worktree
    restore_fragments = ["checkout", "HEAD", "--", *removable]
    try:
        removed = _rewrite_fragments(repo, removable)
        commit = _commit_rewritten(context, branch, removed) if removed is not None else None
    except (GitCommandError, OSError):
        run(restore_fragments, cwd=repo, check=False)
        raise
    if removed is None or commit is None:
        run(restore_fragments, cwd=repo, check=False)
        reason = "ledger commit refused" if removed else "rewritten fragment did not match the planned removal"
        return _DuplicateRepair(skipped_reason=reason)
    _publish_repair(context, commit, branch, run)
    return _DuplicateRepair(removed=tuple(removed), commit_sha=commit.sha)


def _shared_rows(
    repo: str, revs: tuple[str, str], canonical_set: set[bytes], run: Callable[..., Any], path: str
) -> set[bytes]:
    target_rows = _ledger_rows(_blob(repo, revs[0], path, run))
    merge_base_rows = _ledger_rows(_blob(repo, revs[1], path, run))
    return canonical_set | set(target_rows) | set(merge_base_rows)


def _repair_on_branch(context: FlowContext, run: Callable[..., Any]) -> _DuplicateRepair:
    branch = _ledger_branch(context)
    repo = context.target_worktree
    if branch is None or _head_branch(repo, run) != branch:
        return _DuplicateRepair()
    fragments = {path: _blob(repo, "HEAD", path, run) for path in _fragment_paths_at(repo, "HEAD", run)}
    canonical_rows = _ledger_rows(_blob(repo, "HEAD", _CANONICAL_INTENTS, run))
    canonical_set = set(canonical_rows)
    if not any(scan.needs_attention for scan in _scan_all(fragments, canonical_rows, lambda _: canonical_set).values()):
        return _DuplicateRepair()
    if _ledger_is_dirty(repo, run):
        return _DuplicateRepair(skipped_reason="dirty worktree")
    revs = _target_and_merge_base(repo, context.target_branch, run)
    if isinstance(revs, str):
        return _DuplicateRepair(skipped_reason=revs)
    worktree_fragments = {path: (Path(repo) / path).read_bytes() for path in fragments}
    protected = partial(_shared_rows, repo, revs, canonical_set, run)
    scans = _scan_all(worktree_fragments, canonical_rows, protected)
    removable = {path: scan for path, scan in scans.items() if scan.later_copies and not scan.unparsable}
    notes = _skip_notes(scans)
    if not removable:
        return _DuplicateRepair(skipped_reason=notes)
    repair = _commit_repair(context, branch, removable, run)
    return _DuplicateRepair(repair.removed, repair.skipped_reason or notes, repair.commit_sha)


def _repair_duplicate_intent_rows(context: FlowContext, *, run: Callable[..., Any] = run_git) -> _DuplicateRepair:
    try:
        return _repair_on_branch(context, run)
    except (GitCommandError, OSError, ValueError) as exc:
        return _DuplicateRepair(skipped_reason=redact_agent_secrets(str(exc)))
