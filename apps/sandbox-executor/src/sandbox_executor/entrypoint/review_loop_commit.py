from __future__ import annotations

import contextlib
import dataclasses
import logging
import os
import subprocess
import sys
from collections.abc import Callable
from typing import Any

from sandbox_executor.entrypoint.review_loop_prompt import FindingDisposition, _parse_touch_set
from sandbox_executor.execution_notes_format import format_own_execution_notes, resolver_stage_pathspec
from sandbox_executor.flow.review.git_identity import _review_git_env
from sandbox_executor.flow.review.records import _bounded_error_context
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.ledger.fragments import PENDING_EXCLUDE_PATHSPEC
from sandbox_executor.module_budget_guard import (
    MODULE_BUDGET_CONFIG,
    module_budget_change_authorised,
    refusal_message,
)
from sandbox_executor.plan_artifact_format import format_own_plan_artifacts
from sandbox_executor.touch_set import out_of_set_files

logger = logging.getLogger("holon.entrypoint.review_loop")

_FORBIDDEN_GIT_FLAGS = frozenset({"--force", "-f", "--force-with-lease", "--amend", "rebase"})
_SEVERITY_ORDER = {"clean": 0, "nit": 1, "important": 2, "critical": 3}
# why: the host loop's uncommitted ledger rows in the shared worktree stay out of the resolver commit
_RESOLVER_PATHSPEC = ["--", ".", ":(exclude)holon-knowledge/ledger/executions.jsonl", PENDING_EXCLUDE_PATHSPEC]

_default_callbacks_provider: Callable[[], CommitCallbacks] | None = None
RunCmd = Callable[..., subprocess.CompletedProcess[str]]


@dataclasses.dataclass(frozen=True)
class CommitOptions:
    dry_run: bool = False
    pre_resolver_head: str | None = None
    intent_data: dict[str, Any] = dataclasses.field(default_factory=dict)
    touch_set: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True)
class CommitCallbacks:
    run_cmd: RunCmd
    verify_before_push: Callable[[str, int | None], tuple[bool, bool, str | None]]
    checked: Callable[[list[str], str, str], subprocess.CompletedProcess[str]]
    format_own_plan_artifacts: Callable[[str, str], Any] = format_own_plan_artifacts
    restore_budget_config: Callable[[str, dict[str, Any]], str | None] | None = None
    log_stderr: Callable[[str], None] | None = None


def _resolve_callbacks(callbacks: CommitCallbacks | None = None) -> CommitCallbacks:
    if callbacks is not None:
        return callbacks
    if _default_callbacks_provider is None:
        raise RuntimeError("CommitCallbacks not supplied and no default provider registered")
    return _default_callbacks_provider()


def _assert_safe_git_args(args: list[str]) -> None:
    for token in args:
        clean = token.strip()
        if clean in _FORBIDDEN_GIT_FLAGS or clean.startswith("--force"):
            raise ValueError(f"Forbidden history-rewriting or force-push git argument: {clean}")


def _worktree_changed_paths(repo_dir: str, run_cmd_fn: RunCmd | None = None) -> list[str] | None:
    runner = run_cmd_fn or _resolve_callbacks().run_cmd
    cmd = ["git", "status", "--porcelain", "-z", "--untracked-files=all", *_RESOLVER_PATHSPEC]
    status_proc = runner(cmd, cwd=repo_dir, check=False)
    if status_proc.returncode != 0:
        return None
    raw = status_proc.stdout or ""
    if not raw:
        return []
    tokens = raw.split("\0")
    paths: list[str] = []
    idx = 0
    while idx < len(tokens):
        token = tokens[idx]
        idx += 1
        if len(token) <= 3:
            continue
        status = token[:2]
        paths.append(token[3:])
        if ("R" in status or "C" in status) and idx < len(tokens):
            if tokens[idx]:
                paths.append(tokens[idx])
            idx += 1
    return list(dict.fromkeys(paths))


def _touch_set_commit_refusal(repo_dir: str, touch_set: Any, run_cmd_fn: RunCmd | None = None) -> str | None:
    declared = _parse_touch_set(touch_set)
    if declared is None:
        return None
    changed = _worktree_changed_paths(repo_dir, run_cmd_fn)
    if changed is None:
        return "touch_set_violation: failed to inspect worktree changes via git status"
    violating = sorted(dict.fromkeys(out_of_set_files(declared, changed)))
    if not violating:
        return None
    return (
        f"touch_set_violation: resolver modified {len(violating)} file(s) outside the plan's touch set: "
        f"{', '.join(violating)}"
    )


def _resolver_commit_message(iteration: int, applied_items: list[FindingDisposition]) -> str:
    ids_csv = ", ".join(d.id for d in applied_items) or f"ITER-{iteration}"
    severities = [d.severity for d in applied_items] or ["nit"]
    worst = max(severities, key=lambda s: _SEVERITY_ORDER.get(s, 1))
    return (
        f"fix(review): resolve findings {ids_csv} (iteration {iteration})\n\n"
        "Action-Origin: pr_review\n"
        f"Review-Iteration: {iteration}\n"
        f"Review-Finding-Ids: {ids_csv}\n"
        f"Review-Severity: {worst}\n"
    )


def _reset_to_pre_resolver_head(
    repo_dir: str,
    pre_resolver_head: str | None,
    callbacks: CommitCallbacks | None = None,
) -> str:
    cb = _resolve_callbacks(callbacks)
    current_head = (cb.checked(["git", "rev-parse", "HEAD"], repo_dir, "resolve").stdout or "").strip()
    if pre_resolver_head and current_head != pre_resolver_head:
        reset_cmd = ["git", "reset", "--soft", pre_resolver_head]
        _assert_safe_git_args(reset_cmd)
        cb.run_cmd(reset_cmd, cwd=repo_dir, check=True)
    return pre_resolver_head or current_head


def _stage_and_commit_resolution(
    repo_dir: str,
    head_branch: str,
    iteration: int,
    dispositions: tuple[FindingDisposition, ...],
    callbacks: CommitCallbacks | None = None,
    **kwargs: Any,
) -> tuple[tuple[FindingDisposition, ...], str | None, str | None]:
    cb = _resolve_callbacks(callbacks)
    applied_items: list[FindingDisposition] | None = kwargs.get("applied_items")
    if applied_items is None:
        applied_items = [d for d in dispositions if d.disposition == "applied"]
    stage_pathspec = resolver_stage_pathspec(head_branch, bool(applied_items), _RESOLVER_PATHSPEC)
    cb.run_cmd(["git", "add", "-A", *stage_pathspec], cwd=repo_dir, check=True)
    commit_cmd = ["git", "commit", "-m", _resolver_commit_message(iteration, applied_items)]
    _assert_safe_git_args(commit_cmd)
    # why: the review git identity reaches only the resolver commit, never the process environment
    commit_res = cb.run_cmd(commit_cmd, cwd=repo_dir, env=_review_git_env(os.environ), check=False)
    if commit_res.returncode != 0:
        raw_err = (commit_res.stderr or commit_res.stdout or "").strip() or "git commit failed"
        return dispositions, None, f"Resolver commit failed: {_bounded_error_context(raw_err)}"
    new_head = (cb.checked(["git", "rev-parse", "HEAD"], repo_dir, "resolve").stdout or "").strip()
    updated = tuple(
        dataclasses.replace(d, commit_sha=new_head) if d.disposition == "applied" else d for d in dispositions
    )
    return updated, new_head, None


def _commit_resolution(
    repo_dir: str,
    head_branch: str,
    iteration: int,
    dispositions: tuple[FindingDisposition, ...],
    options: CommitOptions | None = None,
    **kwargs: Any,
) -> tuple[tuple[FindingDisposition, ...], str, bool, bool, str | None]:
    cb = _resolve_callbacks(kwargs.get("callbacks"))
    opts = options or CommitOptions()
    pre_resolver_head: str | None = kwargs.get("pre_resolver_head", opts.pre_resolver_head)
    touch_set = kwargs.get("touch_set", opts.touch_set)
    initial_head = _reset_to_pre_resolver_head(repo_dir, pre_resolver_head, cb)
    if opts.dry_run:
        return dispositions, initial_head, False, False, None

    if cb.restore_budget_config is not None and cb.restore_budget_config is not _restore_budget_config:
        budget_refusal = cb.restore_budget_config(repo_dir, opts.intent_data)
    else:
        budget_refusal = _restore_budget_config(repo_dir, opts.intent_data, cb.run_cmd, cb.log_stderr)
    # why: the flow wrote its execution notes itself, so a hygiene failure on them is repaired here instead of looping
    own_notes_formatted = format_own_execution_notes(repo_dir, head_branch)
    status_proc = cb.run_cmd(["git", "status", "--porcelain", *_RESOLVER_PATHSPEC], cwd=repo_dir, check=False)
    has_worktree_changes = bool((status_proc.stdout or "").strip())
    applied_items = [d for d in dispositions if d.disposition == "applied"]

    if (not applied_items and not own_notes_formatted) or not has_worktree_changes:
        return dispositions, initial_head, False, False, budget_refusal

    touch_refusal = _touch_set_commit_refusal(repo_dir, touch_set, cb.run_cmd)
    if touch_refusal:
        (cb.log_stderr or (lambda m: print(m, file=sys.stderr)))(f"Resolver: {touch_refusal}")
        return dispositions, initial_head, False, False, touch_refusal

    # why: the flow wrote these files itself, so their fences are repaired here and never fail the lint that follows
    cb.format_own_plan_artifacts(repo_dir, head_branch)
    lint_ok, tests_ok, verify_err = cb.verify_before_push(repo_dir, iteration)
    # why: a verification failure, a missing verification tool included, never stages, commits or pushes anything
    if not lint_ok or not tests_ok:
        return dispositions, initial_head, lint_ok, tests_ok, verify_err

    updated, new_head, commit_err = _stage_and_commit_resolution(
        repo_dir, head_branch, iteration, dispositions, cb, applied_items=applied_items
    )
    return updated, new_head or initial_head, True, True, commit_err


def _intent_row(repo_dir: str, head_branch: str) -> dict[str, Any]:
    intent_data: dict[str, Any] = {}
    try:
        for d in read_merged_rows(os.path.join(repo_dir, "holon-knowledge/ledger/intents.jsonl")):
            b = d.get("branch", "")
            if b and (head_branch == b or head_branch.startswith(f"{b}/")):
                intent_data = d
    except (OSError, ValueError) as exc:
        logger.debug("Non-fatal error reading intents ledger: %s", exc)
    return intent_data


def _restore_budget_config(
    repo_dir: str,
    intent_data: dict[str, Any],
    run_cmd_fn: RunCmd | None = None,
    log_stderr_fn: Callable[[str], None] | None = None,
) -> str | None:
    if module_budget_change_authorised(intent_data):
        return None
    runner = run_cmd_fn or _resolve_callbacks().run_cmd
    status = runner(["git", "status", "--porcelain", "--", MODULE_BUDGET_CONFIG], cwd=repo_dir, check=False)
    if not (status.stdout or "").strip():
        return None
    tracked = runner(["git", "cat-file", "-e", f"HEAD:{MODULE_BUDGET_CONFIG}"], cwd=repo_dir, check=False)
    if tracked.returncode == 0:
        restore = ["git", "restore", "--source=HEAD", "--staged", "--worktree", "--", MODULE_BUDGET_CONFIG]
        runner(restore, cwd=repo_dir, check=True)
    else:
        rm_cmd = ["git", "rm", "-q", "--cached", "--ignore-unmatch", "--", MODULE_BUDGET_CONFIG]
        runner(rm_cmd, cwd=repo_dir, check=True)
        with contextlib.suppress(FileNotFoundError):
            os.remove(os.path.join(repo_dir, MODULE_BUDGET_CONFIG))
    refusal = refusal_message()
    (log_stderr_fn or (lambda m: print(m, file=sys.stderr)))(f"Resolver: {refusal}")
    return refusal
