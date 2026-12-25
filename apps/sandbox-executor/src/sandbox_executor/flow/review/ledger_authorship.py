from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.git import run_git
from sandbox_executor.out_of_touch_set_evidence import CORRECTION_RECORDED_BY
from sandbox_executor.plan_ledger_agent_edit import (
    CANONICAL_PLAN_LEDGER,
    PENDING_PLAN_LEDGER_DIR,
    PLAN_LEDGER_LOCATIONS,
    _git_text,
    _worktree_text,
    plan_ledger_rows,
    plan_ledger_texts,
    restore_plan_ledger_texts,
)
from sandbox_executor.touch_set import TouchSet, entry_matches

# why: process-wide so the record never enters the checkpointed review state; a digest names only an engine row.
_ENGINE_PLAN_ROW_DIGESTS: set[str] = set()


def _row_digest(row: Any) -> str | None:
    if not isinstance(row, dict):
        return None
    # why: the ledger router stamps created_at on a row that lacks one, so the digest leaves it out.
    canonical = json.dumps({key: value for key, value in row.items() if key != "created_at"}, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _is_engine_line(line: str) -> bool:
    try:
        digest = _row_digest(json.loads(line))
    except ValueError:
        return False
    return digest is not None and digest in _ENGINE_PLAN_ROW_DIGESTS


def _foreign_plan_ledger_paths(repo_dir: str, pending: Sequence[str]) -> list[str]:
    foreign: list[str] = []
    for path in pending:
        if path != CANONICAL_PLAN_LEDGER and not path.startswith(f"{PENDING_PLAN_LEDGER_DIR}/"):
            continue
        committed = plan_ledger_rows(_git_text(repo_dir, f"HEAD:{path}"))
        current = plan_ledger_rows(_worktree_text(repo_dir, path))
        added, removed = current - committed, committed - current
        if removed or not all(_is_engine_line(line) for line in added):
            foreign.append(path)
    return foreign


def _decided_against_entries(context: FlowContext, plan_branch: str, prior_tip: str) -> tuple[Any, ...]:
    # why: deferred so entrypoint.review_loop never loads flow.stages at import time.
    from sandbox_executor.flow.stages.recorded_touch_sets import _ranked_touch_set_at_ref, _resolve_branch_ref

    repo_dir = context.target_worktree
    refs = dict.fromkeys(ref for ref in (prior_tip, _resolve_branch_ref(repo_dir, plan_branch)) if ref)
    ranked = [found for ref in refs if (found := _ranked_touch_set_at_ref(repo_dir, ref, plan_branch)) is not None]
    return max(ranked, key=lambda found: found[0])[1].entries if ranked else ()


def _record_review_widening(context: FlowContext, row: dict[str, Any], pushed_sha: str) -> str | None:
    # why: deferred so entrypoint.review_loop never loads flow.stages at import time.
    from sandbox_executor.flow.stages.recorded_touch_sets import _effective_plan_branch, _record_host_widening

    plan_branch = _effective_plan_branch(context)
    widened = TouchSet.from_row(row.get("touch_set"))
    if not plan_branch or widened is None or row.get("correction_recorded_by") != CORRECTION_RECORDED_BY:
        return None
    known = _decided_against_entries(context, plan_branch, f"{pushed_sha}^")
    paths = [entry.path for entry in widened.entries if not any(entry_matches(item, entry.path) for item in known)]
    return _record_host_widening(context, plan_branch, paths, f"review widening of {row.get('plan_id') or plan_branch}")


def _record_engine_plan_row(context: FlowContext, row: dict[str, Any], pushed_sha: str) -> None:
    _ENGINE_PLAN_ROW_DIGESTS.add(str(_row_digest(row)))
    error = _record_review_widening(context, row, pushed_sha)
    if error is not None:
        context.log(f"Warning: {error}; the scope gate will not see this widening.")


def _engine_authored_ledger_paths(
    repo_dir: str, pending: Sequence[str], log: Callable[[str], None] | None
) -> list[str]:
    foreign = _foreign_plan_ledger_paths(repo_dir, pending)
    if foreign and log:
        log(f"[Review Loop] Left plans ledger change(s) the engine did not write unstaged: {', '.join(foreign)}.")
    return [path for path in pending if path not in foreign]


class _RolePlanLedgerEditError(RuntimeError):
    pass


@dataclass(frozen=True)
class _PlanLedgerSnapshot:
    head: str
    index: bytes
    worktree: dict[str, str]


@dataclass(frozen=True)
class _PlanLedgerTexts:
    committed: dict[str, str]
    staged: dict[str, str]
    worktree: dict[str, str]

    def uncommitted(self) -> dict[str, tuple[str | None, str | None]]:
        paths = {*self.staged, *self.worktree, *self.committed}
        states = {path: (self.staged.get(path), self.worktree.get(path)) for path in paths}
        return {path: state for path, state in states.items() if state != (self.committed.get(path),) * 2}


def _git_dir(repo_dir: str) -> str | None:
    dot_git = os.path.join(repo_dir, ".git")
    if os.path.isdir(dot_git):
        return dot_git
    try:
        with open(dot_git, encoding="utf-8") as handle:
            target = handle.read().strip().removeprefix("gitdir:").strip()
    except OSError:
        return None
    return target if os.path.isabs(target) else os.path.join(repo_dir, target)


def _read_bytes(path: str) -> bytes:
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except OSError:
        return b""


def _head_sha(git_dir: str) -> str:
    head = _read_bytes(os.path.join(git_dir, "HEAD")).decode("utf-8", "replace").strip()
    if not head.startswith("ref:"):
        return head
    ref = head.removeprefix("ref:").strip()
    common = _read_bytes(os.path.join(git_dir, "commondir")).decode("utf-8", "replace").strip()
    common_dir = os.path.normpath(os.path.join(git_dir, common)) if common else git_dir
    loose = _read_bytes(os.path.join(common_dir, ref)).decode("utf-8", "replace").strip()
    if loose:
        return loose
    packed = _read_bytes(os.path.join(common_dir, "packed-refs")).decode("utf-8", "replace").splitlines()
    return next((line.split()[0] for line in packed if line.endswith(f" {ref}")), "")


def _snapshot_plan_ledger(repo_dir: str) -> _PlanLedgerSnapshot | None:
    git_dir = _git_dir(repo_dir) if repo_dir else None
    if git_dir is None:
        return None
    return _PlanLedgerSnapshot(
        _head_sha(git_dir), _read_bytes(os.path.join(git_dir, "index")), plan_ledger_texts(repo_dir)
    )


def _index_texts(repo_dir: str, index: bytes) -> dict[str, str]:
    with tempfile.NamedTemporaryFile(prefix="holon-plans-index-", delete=False) as handle:
        handle.write(index)
    env = {**os.environ, "GIT_INDEX_FILE": handle.name}
    try:
        listed = run_git(["ls-files", "--cached", "--", *PLAN_LEDGER_LOCATIONS], cwd=repo_dir, check=False, env=env)
        paths = [line for line in (listed.stdout or "").splitlines() if line.strip()]
        shown = {path: run_git(["show", f":{path}"], cwd=repo_dir, check=False, env=env) for path in paths}
    finally:
        os.remove(handle.name)
    return {path: result.stdout or "" for path, result in shown.items() if result.returncode == 0}


def _ledger_texts(repo_dir: str, snapshot: _PlanLedgerSnapshot) -> _PlanLedgerTexts:
    listed = run_git(
        ["ls-tree", "-r", "--name-only", snapshot.head, "--", *PLAN_LEDGER_LOCATIONS], cwd=repo_dir, check=False
    )
    paths = [line for line in (listed.stdout or "").splitlines() if line.strip()] if snapshot.head else []
    committed = {path: _git_text(repo_dir, f"{snapshot.head}:{path}") for path in paths}
    return _PlanLedgerTexts(committed, _index_texts(repo_dir, snapshot.index), snapshot.worktree)


def _delta_rows(texts: _PlanLedgerTexts) -> Counter[str]:
    rows: Counter[str] = Counter()
    for path, states in sorted(texts.uncommitted().items()):
        for state in states:
            change = plan_ledger_rows(state or "")
            change.subtract(plan_ledger_rows(texts.committed.get(path, "")))
            rows.update({f"{path}\0{line}": count for line, count in change.items() if count})
    return rows


def _row_identity(line: str) -> tuple[str, str]:
    try:
        row = json.loads(line)
    except ValueError:
        row = None
    if not isinstance(row, dict):
        return "an unparseable row", "?"
    return str(row.get("plan_id") or "a row without plan_id"), str(row.get("ledger_revision") or 1)


def _plan_ledger_difference(before: _PlanLedgerTexts, after: _PlanLedgerTexts) -> str | None:
    before_rows, after_rows = _delta_rows(before), _delta_rows(after)
    added = [key.split("\0", 1)[1] for key in sorted(after_rows - before_rows)]
    removed = [key.split("\0", 1)[1] for key in sorted(before_rows - after_rows)]
    if not added and not removed:
        return None
    identity = _row_identity((added or removed)[0])
    edited_both_ways = identity in {_row_identity(line) for line in added} & {_row_identity(line) for line in removed}
    kind = "changed" if edited_both_ways else ("added" if added else "removed")
    return f"{identity[0]} revision {identity[1]} ({kind})"


def _write_index_entry(repo_dir: str, path: str, text: str) -> None:
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".jsonl", delete=False) as handle:
        handle.write(text)
    try:
        blob = run_git(["hash-object", "-w", "--", handle.name], cwd=repo_dir).stdout.strip()
    finally:
        os.remove(handle.name)
    run_git(["update-index", "--add", "--cacheinfo", f"100644,{blob},{path}"], cwd=repo_dir)


def _with_pending(committed: dict[str, str], pending: dict[str, str | None]) -> dict[str, str]:
    target = dict(committed)
    for path, text in pending.items():
        if text is None:
            target.pop(path, None)
        else:
            target[path] = text
    return target


def _restore_plan_ledger(
    repo_dir: str, pending: dict[str, tuple[str | None, str | None]], current: _PlanLedgerTexts
) -> None:
    staged = _with_pending(current.committed, {path: state[0] for path, state in pending.items()})
    for path in set(current.staged) - set(staged):
        run_git(["update-index", "--force-remove", "--", path], cwd=repo_dir)
    for path, text in staged.items():
        if current.staged.get(path) != text:
            _write_index_entry(repo_dir, path, text)
    restore_plan_ledger_texts(repo_dir, _with_pending(current.committed, {p: s[1] for p, s in pending.items()}))


def _refuse_role_plan_ledger_edit(context: FlowContext, role: str, repo_dir: str, before: _PlanLedgerSnapshot) -> None:
    after = _snapshot_plan_ledger(repo_dir)
    if after is None or after == before:
        return
    before_texts, after_texts = _ledger_texts(repo_dir, before), _ledger_texts(repo_dir, after)
    edit = _plan_ledger_difference(before_texts, after_texts)
    if edit is None:
        return
    _restore_plan_ledger(repo_dir, before_texts.uncommitted(), after_texts)
    message = f"role {role} changed the plans ledger: {edit}; restored"
    context.log(f"Halting: {message}")
    raise _RolePlanLedgerEditError(message)
