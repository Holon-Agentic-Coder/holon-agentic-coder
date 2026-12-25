from __future__ import annotations

import functools
import json
import os
import tempfile
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.dispatch_retry import _after_engine_ready, _dispatch_with_transient_retry
from sandbox_executor.flow.test_evidence import TEST_MEASUREMENT_KEYS as TEST_MEASUREMENT_KEYS
from sandbox_executor.flow.test_evidence import _effective_exit_code, recorded_test_pass_rate
from sandbox_executor.flow.test_evidence import _recorded_test_fields as _recorded_test_fields
from sandbox_executor.git import run_git
from sandbox_executor.module_budget_guard import module_budget_flag
from sandbox_executor.plan_ledger_agent_edit import (
    PLAN_LEDGER_LOCATIONS,
    _git_text,
    plan_ledger_rows,
    plan_ledger_texts,
    restore_plan_ledger_texts,
)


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


def _test_evidence(exec_result: StageResult | None) -> tuple[float | None, int]:
    if not exec_result or not exec_result.payload:
        return None, 0
    return recorded_test_pass_rate(exec_result.payload.get("test_pass_rate")), _effective_exit_code(exec_result.payload)


def _get_dispatcher(context: FlowContext) -> Callable[..., int]:
    if context.dispatcher is not None:
        return context.dispatcher
    # why: deferred only to keep importing the flow engine light; the launcher never imports the flow engine.
    from sandbox_executor.launcher import role_dispatch

    return role_dispatch.dispatch_role_agent


# why: each flag goes only to the role whose parser accepts it; the container side holds its own literals.
_TARGETED_TEST_FLAGS = {
    "executor": ("--targeted-execute-tests", "targeted_execute_tests"),
    "review-loop": ("--targeted-review-tests", "targeted_review_tests"),
}


_BACKGROUND_MEASUREMENT_FLAGS = {"executor": "--background-test-measurement"}


def _role_arguments(context: FlowContext, role: str, positional_args: list[str]) -> list[str]:
    flag, switch = _TARGETED_TEST_FLAGS.get(role, ("", ""))
    if switch and getattr(context, switch, False) is True:
        return [*positional_args, flag]
    background_flag = _BACKGROUND_MEASUREMENT_FLAGS.get(role)
    if background_flag and context.background_measurement_active():
        return [*positional_args, background_flag]
    return positional_args


def _dispatch_role(
    context: FlowContext,
    role: str,
    positional_args: list[str],
    intent_file: str | None = None,
    result_file: str | None = None,
    **extra: Any,
) -> int:
    dispatcher = _get_dispatcher(context)
    context.log(f"Dispatching {role} agent (runner={context.agent}, model={context.model}).")
    kwargs: dict[str, Any] = {
        "target_worktree": context.target_worktree,
        "intent_file": intent_file,
        "token_reduce": bool(context.token_reduce),
        "mitm_web": bool(context.mitm_web),
    }
    if result_file is not None:
        kwargs["result_file"] = result_file
    # why: forwarded only when set, so dispatchers see the same keywords as before when it is off.
    if getattr(context, "proxy_attach", False):
        kwargs["proxy_attach"] = True
    # why: None extras are dropped so injected dispatchers without those parameters keep working.
    kwargs.update({key: value for key, value in extra.items() if value is not None})

    role_args = _role_arguments(context, role, positional_args)
    dispatch = functools.partial(dispatcher, role, context.agent, context.model, role_args, **kwargs)
    worktree = str(kwargs["target_worktree"])
    before = _snapshot_plan_ledger(worktree)
    try:
        with module_budget_flag(context.intent_data):
            if result_file is None:
                return int(dispatch())
            # why: an injected dispatcher starts no container, so there is no engine to wait for.
            attempt = _after_engine_ready(dispatch, context.log) if context.dispatcher is None else dispatch
            return int(_dispatch_with_transient_retry(attempt, role, result_file, worktree, context.log))
    finally:
        if before is not None:
            _refuse_role_plan_ledger_edit(context, role, worktree, before)


def _stage_failure(context: FlowContext, stage: FlowStage, start_time: str, error: str, **payload: Any) -> StageResult:
    context.log(error)
    result = StageResult(
        stage=stage,
        status=StageStatus.FAILED,
        start_time=start_time,
        end_time=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        payload=dict(payload),
        error=error,
    )
    context.stage_results[stage.value] = result
    return result
