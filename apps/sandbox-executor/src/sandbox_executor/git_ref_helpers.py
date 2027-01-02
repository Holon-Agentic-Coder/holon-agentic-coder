from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sandbox_executor.configuration_read_retry import ConfigurationUnreadableError, run_with_configuration_retry
from sandbox_executor.git import GitRepository, changed_paths, empty_diff_summary, net_changed_paths, run_git
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.review_target_pr import ReviewTargetError, _default_run_gh, _resolve_pr, is_pr_reference
from sandbox_executor.workspace_mount import workspace_mounted

logger = logging.getLogger(__name__)

BRANCH_TIP_SUFFIX = "/_"
EXECUTION_BRANCH_MARKER = "/E-"

ORIGIN_REMOTE = "origin"
ORIGIN_REF_PREFIX = f"refs/remotes/{ORIGIN_REMOTE}/"
LOCAL_HEAD_REF_PREFIX = "refs/heads/"
GIT_REMOTE_TIMEOUT_SECONDS = 300
SHORT_SHA_LOG_LENGTH = 12

FetchRefspecsError = Callable[[str, list[str]], str | None]
UnfetchedBranchMessage = Callable[[str, list[str]], str | None]


@dataclass(frozen=True)
class OriginFetch:
    mounted: bool
    fetch_refspecs_error: FetchRefspecsError
    unfetched_branch_message: UnfetchedBranchMessage


def _integrated_plan_recorded(rows: list[dict[str, Any]], plan_branch: str) -> bool:
    return any(
        row.get("entry_type") == "summary"
        and row.get("integrated") is True
        and row.get("plan_branch") == plan_branch
        and isinstance(row.get("children"), list)
        and bool(row.get("children"))
        for row in rows
    )


def _commit_ref(repo_dir: str, ref: str) -> bool:
    return run_git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=repo_dir, check=False).returncode == 0


def _target_ref(repo_dir: str, target_branch: str, origin: OriginFetch | None) -> tuple[str | None, str]:
    if origin is None:
        local_ref = f"refs/heads/{target_branch}"
        if _commit_ref(repo_dir, local_ref):
            return local_ref, ""
        return None, f"no 'origin' remote and cannot resolve '{target_branch}' locally"
    remote_ref = f"refs/remotes/origin/{target_branch}"
    refspecs = [f"+refs/heads/{target_branch}:{remote_ref}"]
    if not origin.mounted and (fetch_error := origin.fetch_refspecs_error(repo_dir, refspecs)):
        return None, f"fetching '{target_branch}' from origin failed: {fetch_error}"
    if unfetched := origin.unfetched_branch_message(repo_dir, [target_branch]):
        return None, unfetched
    return remote_ref, ""


def _combined_diff_verdict(
    repo_dir: str, branches: tuple[str, str], target_branch: str, origin: OriginFetch | None, source: str
) -> tuple[bool | None, str]:
    exec_branch, exec_ref = branches
    target_ref, problem = _target_ref(repo_dir, target_branch, origin)
    if target_ref is None:
        return None, problem
    res = run_git(["merge-base", target_ref, exec_ref], cwd=repo_dir, check=False)
    base_sha = res.stdout.strip() if res.returncode == 0 and isinstance(res.stdout, str) else ""
    if not base_sha:
        return None, f"no merge base between '{target_branch}' and '{exec_branch}'"
    try:
        # why: a merge-inclusive diff, because the children's work reaches the execution branch only through merges.
        changed = net_changed_paths(repo_dir, base_sha, exec_ref)
    except (RuntimeError, TimeoutError) as exc:
        return None, f"diff against {target_branch}@{base_sha[:12]} failed: {redact_agent_secrets(str(exc))}"
    label = f"{target_branch}@{base_sha[:12]} (merge base of '{exec_branch}' with {target_branch})"
    if not changed:
        return False, f"{empty_diff_summary(label)} (compared on {source})"
    return True, f"{len(changed)} changed path(s) against {label} on {source}"


def _execution_parent_plan_branch(execution_branch: str) -> str | None:
    clean = execution_branch.strip()
    if EXECUTION_BRANCH_MARKER not in clean:
        return None
    return clean.split(EXECUTION_BRANCH_MARKER, 1)[0] + BRANCH_TIP_SUFFIX


def _fetch_refspecs_error(repo_dir: str, refspecs: list[str], remote: str = ORIGIN_REMOTE) -> str | None:
    res = run_git(
        ["fetch", "--no-tags", remote, *refspecs],
        cwd=repo_dir,
        check=False,
        timeout=GIT_REMOTE_TIMEOUT_SECONDS,
    )
    if res.returncode == 0:
        return None
    stderr = res.stderr.strip() if isinstance(res.stderr, str) else ""
    return redact_agent_secrets(stderr) if stderr else f"git fetch exited with code {res.returncode}"


def _resolve_branch_ref(repo_dir: str, branch: str, prefer_remote: bool = True) -> str | None:
    remote_ref = f"{ORIGIN_REF_PREFIX}{branch}"
    local_ref = f"{LOCAL_HEAD_REF_PREFIX}{branch}"
    candidates = (remote_ref, local_ref) if prefer_remote else (local_ref, remote_ref)
    for ref in candidates:
        res = run_git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=repo_dir, check=False)
        if res.returncode == 0:
            return ref
    return None


def _resolve_non_head_review_ref(repo_dir: str, target: str, fetch: bool) -> str | None:
    if is_pr_reference(target):
        try:
            return _resolve_pr(repo_dir, target, _default_run_gh).head_sha
        except ReviewTargetError as exc:
            logger.debug("Could not resolve the PR head for %s: %s", target, exc)
            return "HEAD"
    if fetch:
        run_git(
            [
                "fetch",
                "--no-tags",
                ORIGIN_REMOTE,
                f"+{LOCAL_HEAD_REF_PREFIX}{target}:{ORIGIN_REF_PREFIX}{target}",
            ],
            cwd=repo_dir,
            check=False,
            timeout=GIT_REMOTE_TIMEOUT_SECONDS,
        )
    return _resolve_branch_ref(repo_dir, target, prefer_remote=True)


def _short_commit_sha(repo_dir: str, rev: str) -> str:
    proc = run_git(["rev-parse", "--short", "--verify", f"{rev}^{{commit}}"], cwd=repo_dir, check=False)
    return proc.stdout.strip() if proc.returncode == 0 and isinstance(proc.stdout, str) else ""


def _resolve_review_commit(repo_dir: str, review_target: str, fetch: bool = True) -> str:
    clean_target = review_target.strip()
    is_explicit_target = bool(clean_target) and clean_target != "HEAD"
    rev = "HEAD"
    if is_explicit_target:
        resolved_ref = _resolve_non_head_review_ref(repo_dir, clean_target, fetch)
        if resolved_ref is None:
            return clean_target
        rev = resolved_ref
    short_sha = _short_commit_sha(repo_dir, rev)
    return short_sha or (clean_target if is_explicit_target else "HEAD")


def _has_origin_remote(repo_dir: str) -> bool:
    return run_git(["remote", "get-url", ORIGIN_REMOTE], cwd=repo_dir, check=False).returncode == 0


def _fetched_ref_problem(repo_dir: str, branch: str) -> str | None:
    read_ref = ["rev-parse", "--verify", "--quiet", f"{ORIGIN_REF_PREFIX}{branch}"]
    try:
        res = run_with_configuration_retry(lambda: run_git(read_ref, cwd=repo_dir, check=False))
    except ConfigurationUnreadableError as exc:
        return f"cannot be read: {redact_agent_secrets(str(exc))}"
    if res.returncode == 0:
        return None
    # why: --quiet prints nothing for a missing ref, so any text names another fault
    if stderr := res.stderr.strip() if isinstance(res.stderr, str) else "":
        return f"cannot be read: {redact_agent_secrets(stderr)}"
    return "is not fetched from origin; the host must fetch it before dispatch"


def _unfetched_branch_message(repo_dir: str, branches: list[str], role: str = "") -> str | None:
    for branch in branches:
        if problem := _fetched_ref_problem(repo_dir, branch):
            return f"{role} '{branch}' {problem}" if role else f"'{branch}' {problem}"
    return None


def _origin_refs_error(repo_dir: str, plan_branch: str, execution_branch: str) -> str | None:
    branches = [plan_branch, execution_branch]
    if workspace_mounted():
        return _unfetched_branch_message(repo_dir, branches)
    fetch_error = _fetch_refspecs_error(
        repo_dir,
        [f"+{LOCAL_HEAD_REF_PREFIX}{branch}:{ORIGIN_REF_PREFIX}{branch}" for branch in branches],
    )
    if fetch_error:
        return f"fetching '{plan_branch}' and '{execution_branch}' from origin failed: {fetch_error}"
    return None


def _resolve_effective_diff_refs(
    repo_dir: str, plan_branch: str, execution_branch: str
) -> tuple[str | None, str | None, str, str | None]:
    if _has_origin_remote(repo_dir):
        origin_error = _origin_refs_error(repo_dir, plan_branch, execution_branch)
        if origin_error:
            return None, None, ORIGIN_REMOTE, origin_error
        return (
            f"{ORIGIN_REF_PREFIX}{plan_branch}",
            f"{ORIGIN_REF_PREFIX}{execution_branch}",
            ORIGIN_REMOTE,
            None,
        )
    plan_ref = _resolve_branch_ref(repo_dir, plan_branch, prefer_remote=False)
    exec_ref = _resolve_branch_ref(repo_dir, execution_branch, prefer_remote=False)
    if not plan_ref or not exec_ref:
        return (
            None,
            None,
            "",
            f"no '{ORIGIN_REMOTE}' remote and cannot resolve '{plan_branch}' and '{execution_branch}' locally",
        )
    return plan_ref, exec_ref, f"local branches (no '{ORIGIN_REMOTE}' remote)", None


def _execution_effective_diff(
    repo_dir: str, execution_branch: str, target_branch: str = "main"
) -> tuple[bool | None, str]:
    plan_branch = _execution_parent_plan_branch(execution_branch)
    if plan_branch is None:
        return True, "not an execution branch"
    plan_ref, exec_ref, source, ref_error = _resolve_effective_diff_refs(repo_dir, plan_branch, execution_branch)
    if ref_error or not plan_ref or not exec_ref:
        return None, ref_error or f"cannot resolve '{plan_branch}' and '{execution_branch}'"
    if _integrated_plan_recorded(read_merged_rows_at_ref(repo_dir, exec_ref, "executions.jsonl"), plan_branch):
        mounted = workspace_mounted() if source == ORIGIN_REMOTE else None
        origin = None if mounted is None else OriginFetch(mounted, _fetch_refspecs_error, _unfetched_branch_message)
        return _combined_diff_verdict(repo_dir, (execution_branch, exec_ref), target_branch, origin, source)
    try:
        repo = GitRepository(repo_dir)
        changed = changed_paths(
            repo_dir,
            plan_ref,
            exec_ref,
            git_runner=lambda args: run_with_configuration_retry(lambda: repo.run(args)).stdout,
        )
    except (RuntimeError, TimeoutError) as exc:
        return None, f"diff against {plan_branch} failed: {redact_agent_secrets(str(exc))}"
    empty = f"{empty_diff_summary(plan_branch)} (compared on {source})"
    return bool(changed), f"{len(changed)} changed path(s) on {source}" if changed else empty
