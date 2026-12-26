from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sandbox_executor.decomposition_rule import DECISION_DECOMPOSED, DECISION_OVER_BUDGET
from sandbox_executor.flow.checkpoint import save_checkpoint
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult
from sandbox_executor.flow.dispatch import _stage_failure
from sandbox_executor.flow.git_refs import _latest_execution_summary, _origin_has_branch
from sandbox_executor.flow.github.token_scopes import REFRESH_COMMAND
from sandbox_executor.flow.host_remote import (
    DEFAULT_REMOTE,
    _push_commit_once,
    _refuse_agent_plan_ledger_edit,
    new_local_child_branches,
    push_commit,
    remote_error,
)
from sandbox_executor.flow.partial_head import _execution_seq
from sandbox_executor.git import run_git
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.ref_names import INTENT_SUFFIX, execution_id_of

# why: a ref in the common repository survives worktree removal and branch deletion when the host push is refused
RECOVERY_REF_PREFIX = "refs/holon/recovery/"
RECOVERY_BRANCH_PREFIX = "holon-recovery/"
_COMPLETED_EXECUTION_STATUSES = frozenset({"success", "completed", DECISION_DECOMPOSED, DECISION_OVER_BUDGET})


@dataclass(frozen=True)
class RecoveredExecution:
    branch: str
    local_ref: str
    sha: str
    remote_branch: str | None


def _resolved_commit(repo_dir: str, ref: str) -> str:
    res = run_git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=repo_dir, check=False)
    return res.stdout.strip() if res.returncode == 0 and isinstance(res.stdout, str) else ""


def _pin(repo_dir: str, branch: str, source: str | None = None) -> RecoveredExecution | None:
    exec_id = execution_id_of(branch)
    sha = _resolved_commit(repo_dir, source or f"refs/heads/{branch}")
    if not sha:
        return None
    local_ref = f"{RECOVERY_REF_PREFIX}{exec_id}"
    if run_git(["update-ref", local_ref, sha], cwd=repo_dir, check=False).returncode != 0:
        return None
    # why: best effort: only a refusal tied to the branch name, not the content, lets this succeed
    remote_branch = f"{RECOVERY_BRANCH_PREFIX}{exec_id}"
    pushed = (
        remote_error(_refuse_agent_plan_ledger_edit, repo_dir, sha, branch) is None
        and remote_error(_push_commit_once, repo_dir, sha, remote_branch) is None
    )
    return RecoveredExecution(branch, local_ref, sha, remote_branch if pushed else None)


def keep_rejected_executions(repo_dir: str, plan_prefix: str, before: set[str]) -> list[RecoveredExecution]:
    branches = new_local_child_branches(repo_dir, plan_prefix, "E", before)
    return [kept for branch in branches if (kept := _pin(repo_dir, branch)) is not None]


def rejected_push_error(push_error: str, recovered: list[RecoveredExecution]) -> str:
    parts = [f"Execute stage failed: {push_error}."]
    for kept in recovered:
        where = f"the commits of '{kept.branch}' were kept on {kept.local_ref} ({kept.sha[:12]})"
        if kept.remote_branch:
            where += f" and pushed to origin {kept.remote_branch}"
        parts.append(f"{where}; republish them with: git push origin {kept.local_ref}:refs/heads/{kept.branch}")
    if not recovered:
        parts.append("No new local execution branch was found to keep.")
    lowered = push_error.lower()
    if "workflow" in lowered and "scope" in lowered:
        parts.append(f"The token lacks the 'workflow' scope; run: {REFRESH_COMMAND}")
    return " ".join(parts)


def rejected_push_recovery(
    repo_dir: str,
    plan_prefix: str,
    before: set[str],
    push_error: str | None,
    log: Callable[[str], None] | None = None,
) -> tuple[str, dict[str, Any]] | None:
    if push_error is None:
        return None
    recovered = keep_rejected_executions(repo_dir, plan_prefix, before)
    payload = {
        "recovery_refs": [kept.local_ref for kept in recovered],
        "recovery_pushed": any(kept.remote_branch for kept in recovered),
    }
    error = rejected_push_error(push_error, recovered)
    if log is not None:
        log(error)
    return error, payload


def rejected_push_failure(
    context: FlowContext,
    start_time: str,
    recovery: tuple[str, dict[str, Any]] | None,
    exit_code: int,
    execution_branch: str | None = None,
) -> StageResult | None:
    if recovery is None:
        return None
    error, payload = recovery
    if execution_branch is not None:
        context.execution_branch = execution_branch
        payload = {**payload, "execution_branch": execution_branch}
    return _stage_failure(context, FlowStage.EXECUTE, start_time, error, exit_code=exit_code, **payload)


def _record_execution_before_push(context: FlowContext, plan_prefix: str, before: set[str]) -> str | None:
    branches = new_local_child_branches(context.target_worktree, plan_prefix, "E", before)
    if not branches:
        return None
    # why: persist on disk before the push without leaving in-memory context set if later adoption fails
    branch = max(branches, key=_execution_seq)
    previous = context.execution_branch
    try:
        context.execution_branch = branch
        save_checkpoint(context, context.checkpoint_path)
    except OSError as exc:
        context.log(f"Stage 3: could not record '{branch}' in the checkpoint before the host push: {exc}")
    finally:
        context.execution_branch = previous
    return branch


def _republish_source(repo_dir: str, branch: str) -> tuple[str, str] | None:
    local_ref = f"refs/heads/{branch}"
    if _resolved_commit(repo_dir, local_ref):
        return local_ref, local_ref
    recovery_ref = f"{RECOVERY_REF_PREFIX}{execution_id_of(branch)}"
    sha = _resolved_commit(repo_dir, recovery_ref)
    return (sha, recovery_ref) if sha else None


def _produced_before_amendment(context: FlowContext, branch: str) -> bool:
    superseded = context.amendment_superseded_execution
    return superseded is not None and _execution_seq(branch) <= _execution_seq(superseded)


def _reusable_execution(context: FlowContext, plan_prefix: str, existing: set[str]) -> tuple[str, str, str] | None:
    branch, repo_dir = context.execution_branch, context.target_worktree
    # why: a branch already on origin keeps the resume-from-partial path, and a branch with no row must never reach it
    if not branch or not branch.startswith(f"{plan_prefix}/E-") or branch in existing:
        return None
    if _produced_before_amendment(context, branch):
        return None
    if _origin_has_branch(repo_dir, branch):
        return None
    found = _republish_source(repo_dir, branch)
    if found is None:
        return None
    source, label = found
    rows = read_merged_rows_at_ref(repo_dir, source, "executions.jsonl")
    if _latest_execution_summary(rows, execution_id_of(branch), branch) is None:
        return None
    return branch, source, label


def _summary_status(repo_dir: str, ref: str, branch: str) -> tuple[bool, str]:
    rows = read_merged_rows_at_ref(repo_dir, ref, "executions.jsonl")
    summary = _latest_execution_summary(rows, execution_id_of(branch), branch)
    if summary is None:
        return False, ""
    return True, str(summary.get("status") or "")


def _log_not_adopted(context: FlowContext, branch: str, label: str, summary: tuple[bool, str]) -> None:
    present, status = summary
    if not present:
        context.log(
            f"Stage 3 resume: candidate execution branch {branch} from {label} has no completed run "
            "(missing execution summary row); handing it to the unrecorded-branch check."
        )
        return
    context.log(
        f"Stage 3 resume: not adopting candidate execution branch {branch} from {label} "
        f"(non-completed status '{status or 'unknown'}')."
    )


def _push_reusable_execution(context: FlowContext, branch: str, source: str, label: str) -> tuple[str, str | None]:
    repo_dir = context.target_worktree
    context.log(f"Stage 3 resume: re-pushing recorded execution branch {branch} from {label}.")
    push_error = remote_error(_refuse_agent_plan_ledger_edit, repo_dir, source, branch) or remote_error(
        push_commit, repo_dir, source, branch, DEFAULT_REMOTE, context.log
    )
    if push_error is None:
        if source != f"refs/heads/{branch}":
            run_git(["update-ref", f"refs/heads/{branch}", source, ""], cwd=repo_dir, check=False)
        return branch, None
    kept = _pin(repo_dir, branch, source)
    error = rejected_push_error(push_error, [kept] if kept else [])
    context.log(error)
    return branch, error


def _republish_recorded_execution(
    context: FlowContext, plan_prefix: str, existing: set[str]
) -> tuple[str | None, str | None]:
    reusable = _reusable_execution(context, plan_prefix, existing)
    if reusable is None:
        return None, None
    branch, source, label = reusable
    return _push_reusable_execution(context, branch, source, label)


def _recovery_ref_candidates(repo_dir: str, plan_prefix: str) -> set[str]:
    res = run_git(["for-each-ref", "--format=%(refname)", RECOVERY_REF_PREFIX], cwd=repo_dir, check=False)
    if res.returncode != 0 or not isinstance(res.stdout, str):
        return set()
    expected_plan_branch = f"{plan_prefix}{INTENT_SUFFIX}"
    candidates: set[str] = set()
    for line in res.stdout.splitlines():
        ref = line.strip()
        if not ref.startswith(RECOVERY_REF_PREFIX):
            continue
        exec_id = ref[len(RECOVERY_REF_PREFIX) :]
        if not exec_id.startswith("E-"):
            continue
        branch = f"{plan_prefix}/{exec_id}{INTENT_SUFFIX}"
        rows = read_merged_rows_at_ref(repo_dir, ref, "executions.jsonl")
        summary = _latest_execution_summary(rows, exec_id, branch)
        if summary is not None and str(summary.get("plan_branch") or "") == expected_plan_branch:
            candidates.add(branch)
    return candidates


def _candidate_execution_branches(context: FlowContext, plan_prefix: str, existing: set[str]) -> set[str]:
    repo_dir = context.target_worktree
    candidates = set(existing) | set(new_local_child_branches(repo_dir, plan_prefix, "E", set()))
    candidates |= _recovery_ref_candidates(repo_dir, plan_prefix)
    recorded = context.execution_branch
    if recorded and recorded.startswith(f"{plan_prefix}/E-"):
        candidates.add(recorded)
    return candidates


def _log_skipped_candidates(
    context: FlowContext, invalid: list[str], newest: str | None, superseded: list[str]
) -> None:
    for branch in invalid:
        context.log(f"Stage 3 resume: not adopting candidate execution branch {branch} (invalid execution sequence).")
    if newest is None or not superseded:
        return
    for branch in superseded:
        context.log(f"Stage 3 resume: not adopting candidate execution branch {branch} (superseded by {newest}).")
    ordered = sorted(superseded, key=lambda branch: (_execution_seq(branch), branch))
    context.log(f"Stage 3 recovery summary: superseded execution branches eligible for cleanup: {', '.join(ordered)}.")


def _inspect_newest_candidate(context: FlowContext, branch: str, existing: set[str]) -> tuple[str | None, str | None]:
    if _produced_before_amendment(context, branch):
        context.log(
            f"Stage 3 resume: not adopting candidate execution branch {branch} "
            "(the intent was amended after it completed)."
        )
        return None, None
    repo_dir = context.target_worktree
    if branch in existing or _origin_has_branch(repo_dir, branch):
        present, status = _summary_status(repo_dir, f"refs/remotes/origin/{branch}", branch)
        if present and status in _COMPLETED_EXECUTION_STATUSES:
            context.log(f"Stage 3 resume: adopting completed execution branch {branch} from origin.")
            return branch, None
        _log_not_adopted(context, branch, "origin", (present, status))
        return None, None
    found = _republish_source(repo_dir, branch)
    if found is None:
        context.log(
            f"Stage 3 resume: not adopting candidate execution branch {branch} "
            "(neither a local branch nor a refs/holon/recovery/ ref was found)."
        )
        return None, None
    source, label = found
    present, status = _summary_status(repo_dir, source, branch)
    if not (present and status in _COMPLETED_EXECUTION_STATUSES):
        _log_not_adopted(context, branch, label, (present, status))
        return None, None
    return _push_reusable_execution(context, branch, source, label)


def _adopt_completed_execution(
    context: FlowContext, plan_prefix: str, existing: set[str]
) -> tuple[str | None, str | None]:
    candidates = _candidate_execution_branches(context, plan_prefix, existing)
    invalid = sorted(branch for branch in candidates if _execution_seq(branch) < 0)
    valid = sorted(
        (branch for branch in candidates if _execution_seq(branch) >= 0),
        key=lambda branch: (_execution_seq(branch), branch),
        reverse=True,
    )
    newest = valid[0] if valid else None
    superseded = valid[1:]
    _log_skipped_candidates(context, invalid, newest, superseded)
    if newest is None:
        return None, None
    return _inspect_newest_candidate(context, newest, existing)
