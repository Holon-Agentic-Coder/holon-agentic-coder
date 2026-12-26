from __future__ import annotations

import contextlib
import dataclasses
import logging
import os
import subprocess
from collections.abc import Callable
from typing import Any, NotRequired, Required, TypedDict, Unpack

from sandbox_executor.calibration_format import repository_prettier_failure
from sandbox_executor.entrypoint.review_loop_prompt import FindingDisposition, _parse_touch_set
from sandbox_executor.execution_notes_format import (
    format_own_execution_notes,
    is_own_execution_notes,
    own_execution_notes_for_branch,
    resolver_stage_pathspec,
)
from sandbox_executor.failure_mode_leftovers import (
    has_changes_besides_leftovers,
    is_failure_mode_leftover,
    untracked_leftover_excludes,
)
from sandbox_executor.flow.review.git_identity import _review_git_env
from sandbox_executor.flow.review.records import _bounded_error_context
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.ledger.fragments import PENDING_EXCLUDE_PATHSPEC
from sandbox_executor.module_budget_guard import (
    MODULE_BUDGET_CONFIG,
    module_budget_change_authorised,
    refusal_message,
)
from sandbox_executor.plan_artifact_format import (
    artifact_bytes,
    format_own_plan_artifacts,
    is_markdown_file_inside,
    is_own_plan_or_legacy_artifact,
    own_plan_artifacts_for_branch,
)
from sandbox_executor.plan_ledger_agent_edit import worktree_plan_ledger_refusal
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.touch_set import entry_matches, normalise_touch_path, out_of_set_files

logger = logging.getLogger("holon.entrypoint.review_loop")

_FORBIDDEN_GIT_FLAGS = frozenset({"--force", "-f", "--force-with-lease", "--amend", "rebase"})
_SEVERITY_ORDER = {"clean": 0, "nit": 1, "important": 2, "critical": 3}
# why: the host loop's uncommitted ledger rows in the shared worktree stay out of the resolver commit
_RESOLVER_PATHSPEC = ["--", ".", ":(exclude)holon-knowledge/ledger/executions.jsonl", PENDING_EXCLUDE_PATHSPEC]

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
    restore_budget_config: Callable[[str, dict[str, Any]], str | None]
    log_stderr: Callable[[str], None]
    format_own_plan_artifacts: Callable[[str, str], Any] = format_own_plan_artifacts


# why: a TypedDict keeps callbacks typed and required without exceeding the argument-count gate
class CommitResolutionKwargs(TypedDict, total=False):
    callbacks: Required[CommitCallbacks]
    pre_resolver_head: NotRequired[str | None]
    touch_set: NotRequired[Any]


def _assert_safe_git_args(args: list[str]) -> None:
    for token in args:
        clean = token.strip()
        if clean in _FORBIDDEN_GIT_FLAGS or clean.startswith("--force"):
            raise ValueError(f"Forbidden history-rewriting or force-push git argument: {clean}")


def _worktree_changed_paths(repo_dir: str, *, callbacks: CommitCallbacks) -> list[str] | None:
    cmd = ["git", "status", "--porcelain", "-z", "--untracked-files=all", *_RESOLVER_PATHSPEC]
    status_proc = callbacks.run_cmd(cmd, cwd=repo_dir, check=False)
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
        if status == "??" and is_failure_mode_leftover(token[3:]):
            continue
        paths.append(token[3:])
        if ("R" in status or "C" in status) and idx < len(tokens):
            if tokens[idx]:
                paths.append(tokens[idx])
            idx += 1
    return list(dict.fromkeys(paths))


def _is_disallowed_flow_artifact(path: str, declared: Any, head_branch: str) -> bool:
    if not normalise_touch_path(path).startswith(("plans/", "executions/")):
        return False
    if any(entry_matches(entry, path) for entry in declared.entries):
        return False
    return not (is_own_plan_or_legacy_artifact(path, head_branch) or is_own_execution_notes(path, head_branch))


def _own_flow_markdown_paths(head_branch: str) -> tuple[str, ...]:
    paths = list(own_plan_artifacts_for_branch(head_branch))
    own_notes = own_execution_notes_for_branch(head_branch)
    if own_notes:
        paths.append(own_notes)
    return tuple(dict.fromkeys(paths))


def _own_markdown_repair_targets(
    head_branch: str,
    dispositions: tuple[FindingDisposition, ...],
) -> tuple[str, ...]:
    own_paths = _own_flow_markdown_paths(head_branch)
    if not own_paths:
        return ()
    targeted: list[str] = []
    for item in dispositions:
        item_path = normalise_touch_path(item.path)
        summary_lower = item.summary.lower()
        is_ci_md = item.id.startswith("FIND-CI") and any(
            marker in summary_lower for marker in ("lint-md", "lint-docs", "prettier")
        )
        targeted.extend(
            own_path for own_path in own_paths if item_path == own_path or own_path in item.summary or is_ci_md
        )
    return tuple(dict.fromkeys(targeted))


def _prettier_format_own_flow_markdown(
    repo_dir: str,
    head_branch: str,
    targets: tuple[str, ...] | None = None,
) -> list[str]:
    paths = _own_flow_markdown_paths(head_branch) if targets is None else targets
    formatted: list[str] = []
    for rel_path in paths:
        if not is_markdown_file_inside(rel_path, repo_dir):
            continue
        before = artifact_bytes(rel_path, repo_dir)
        failure = repository_prettier_failure(rel_path, repo_dir)
        if failure is not None:
            logger.warning("Prettier formatting failed for %s: %s", rel_path, redact_agent_secrets(failure))
        if artifact_bytes(rel_path, repo_dir) != before:
            formatted.append(rel_path)
    return formatted


def _touch_set_commit_refusal(
    repo_dir: str,
    touch_set: Any,
    *,
    callbacks: CommitCallbacks,
    head_branch: str = "",
) -> str | None:
    declared = _parse_touch_set(touch_set)
    if declared is None:
        return None
    changed = _worktree_changed_paths(repo_dir, callbacks=callbacks)
    if changed is None:
        return "touch_set_violation: failed to inspect worktree changes via git status"
    violating_paths = list(out_of_set_files(declared, changed))
    if head_branch:
        violating_paths.extend(path for path in changed if _is_disallowed_flow_artifact(path, declared, head_branch))
    violating = sorted(dict.fromkeys(violating_paths))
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
    *,
    callbacks: CommitCallbacks,
) -> str:
    cb = callbacks
    current_head = (cb.checked(["git", "rev-parse", "HEAD"], repo_dir, "resolve").stdout or "").strip()
    if pre_resolver_head and current_head != pre_resolver_head:
        reset_cmd = ["git", "reset", "--soft", pre_resolver_head]
        _assert_safe_git_args(reset_cmd)
        cb.run_cmd(reset_cmd, cwd=repo_dir, check=True)
    return pre_resolver_head or current_head


def _stage_pathspec(repo_dir: str, head_branch: str, applied_any: bool) -> list[str]:
    if applied_any:
        return _RESOLVER_PATHSPEC
    existing_own = [p for p in _own_flow_markdown_paths(head_branch) if is_markdown_file_inside(p, repo_dir)]
    return ["--", *existing_own] if existing_own else resolver_stage_pathspec(head_branch, False, _RESOLVER_PATHSPEC)


def _stage_and_commit_resolution(
    repo_dir: str,
    head_branch: str,
    iteration: int,
    dispositions: tuple[FindingDisposition, ...],
    *,
    callbacks: CommitCallbacks,
) -> tuple[tuple[FindingDisposition, ...], str | None, str | None]:
    cb = callbacks
    applied_items = [d for d in dispositions if d.disposition == "applied"]
    stage_pathspec = _stage_pathspec(repo_dir, head_branch, bool(applied_items))
    # why: only untracked failure mode leftovers stay out; tracked failure mode edits are committed like any fix
    status_cmd = ["git", "status", "--porcelain", "--untracked-files=all", *stage_pathspec]
    status_res = cb.run_cmd(status_cmd, cwd=repo_dir, check=False)
    if status_res.returncode != 0:
        raw_err = (status_res.stderr or status_res.stdout or "").strip() or "git status failed"
        return dispositions, None, f"Resolver status failed: {_bounded_error_context(raw_err)}"
    leftover_excludes = untracked_leftover_excludes(status_res.stdout)
    cb.run_cmd(["git", "add", "-A", *stage_pathspec, *leftover_excludes], cwd=repo_dir, check=True)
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
    **kwargs: Unpack[CommitResolutionKwargs],
) -> tuple[tuple[FindingDisposition, ...], str, bool, bool, str | None]:
    if "callbacks" not in kwargs:
        raise TypeError("_commit_resolution() missing required keyword-only argument: 'callbacks'")
    cb = kwargs["callbacks"]
    opts = options or CommitOptions()
    pre_resolver_head: str | None = kwargs.get("pre_resolver_head", opts.pre_resolver_head)
    touch_set = kwargs.get("touch_set", opts.touch_set)
    initial_head = _reset_to_pre_resolver_head(repo_dir, pre_resolver_head, callbacks=cb)
    if opts.dry_run:
        return dispositions, initial_head, False, False, None

    # why: an early warning only; the host snapshot restores plans rows after the role and refuses the push
    if ledger_warning := worktree_plan_ledger_refusal(repo_dir):
        cb.log_stderr(f"Resolver: warning: {ledger_warning}")
    budget_refusal = cb.restore_budget_config(repo_dir, opts.intent_data)
    # why: the flow wrote its execution notes itself, so a hygiene failure on them is repaired here instead of looping
    own_notes_formatted = format_own_execution_notes(repo_dir, head_branch)
    repair_targets = _own_markdown_repair_targets(head_branch, dispositions)
    own_markdown_formatted = _prettier_format_own_flow_markdown(repo_dir, head_branch, repair_targets)
    status_cmd = ["git", "status", "--porcelain", "--untracked-files=all", *_RESOLVER_PATHSPEC]
    has_worktree_changes = has_changes_besides_leftovers(cb.run_cmd(status_cmd, cwd=repo_dir, check=False).stdout)
    applied_items = [d for d in dispositions if d.disposition == "applied"]

    if (not applied_items and not own_notes_formatted and not own_markdown_formatted) or not has_worktree_changes:
        return dispositions, initial_head, False, False, budget_refusal

    touch_refusal = _touch_set_commit_refusal(repo_dir, touch_set, callbacks=cb, head_branch=head_branch)
    if touch_refusal:
        cb.log_stderr(f"Resolver: {touch_refusal}")
        return dispositions, initial_head, False, False, touch_refusal

    # why: the flow wrote these files itself, so their fences are repaired here and never fail the lint that follows
    cb.format_own_plan_artifacts(repo_dir, head_branch)
    lint_ok, tests_ok, verify_err = cb.verify_before_push(repo_dir, iteration)
    # why: a verification failure, a missing verification tool included, never stages, commits or pushes anything
    if not lint_ok or not tests_ok:
        return dispositions, initial_head, lint_ok, tests_ok, verify_err

    updated, new_head, commit_err = _stage_and_commit_resolution(
        repo_dir, head_branch, iteration, dispositions, callbacks=cb
    )
    return updated, new_head or initial_head, True, True, commit_err


def _intent_row(repo_dir: str, head_branch: str) -> dict[str, Any]:
    intent_data: dict[str, Any] = {}
    try:
        for d in read_merged_rows(os.path.join(repo_dir, "holon-knowledge/ledger/intents.jsonl")):
            b = d.get("branch", "")
            if b and (head_branch == b or head_branch.startswith(f"{b}/")):
                intent_data = d
    # why: an unreadable or malformed ledger only costs the intent's budget authorisation, never the commit
    except (OSError, ValueError) as exc:
        logger.debug("Non-fatal error reading intents ledger: %s", exc)
    return intent_data


def _restore_budget_config(
    repo_dir: str,
    intent_data: dict[str, Any],
    *,
    callbacks: CommitCallbacks,
) -> str | None:
    if module_budget_change_authorised(intent_data):
        return None
    runner = callbacks.run_cmd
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
    callbacks.log_stderr(f"Resolver: {refusal}")
    return refusal
