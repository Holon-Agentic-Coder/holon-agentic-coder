from __future__ import annotations

import json
import logging
import os
import sys
import types
from typing import Any

import sandbox_executor.flow.git_refs_child_branches as git_refs_child_branches
from sandbox_executor import git_ref_helpers
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.git_refs_branches import EXECUTOR_GIT_ENV as EXECUTOR_GIT_ENV
from sandbox_executor.flow.git_refs_branches import _matches_dispatch_suffix as _matches_dispatch_suffix
from sandbox_executor.flow.git_refs_child_branches import _discover_child_branch as _discover_child_branch
from sandbox_executor.flow.git_refs_child_branches import _list_child_branches as _list_child_branches
from sandbox_executor.flow.git_refs_child_branches import _snapshot_child_branches as _snapshot_child_branches
from sandbox_executor.flow.git_refs_ledger import DEFAULT_LEDGER_REVISION as DEFAULT_LEDGER_REVISION
from sandbox_executor.flow.git_refs_ledger import _latest_execution_summary as _latest_execution_summary
from sandbox_executor.flow.git_refs_ledger import _ledger_unique_id_keys
from sandbox_executor.flow.git_refs_ledger import _parse_ledger_revision as _parse_ledger_revision
from sandbox_executor.flow.ledger_worktree import _ledger_worktree
from sandbox_executor.git import run_git
from sandbox_executor.git_ref_helpers import BRANCH_TIP_SUFFIX as BRANCH_TIP_SUFFIX
from sandbox_executor.git_ref_helpers import EXECUTION_BRANCH_MARKER as EXECUTION_BRANCH_MARKER
from sandbox_executor.git_ref_helpers import FetchRefspecsError as FetchRefspecsError
from sandbox_executor.git_ref_helpers import OriginFetch as OriginFetch
from sandbox_executor.git_ref_helpers import UnfetchedBranchMessage as UnfetchedBranchMessage
from sandbox_executor.git_ref_helpers import _combined_diff_verdict as _combined_diff_verdict
from sandbox_executor.git_ref_helpers import _commit_ref as _commit_ref
from sandbox_executor.git_ref_helpers import _execution_effective_diff as _execution_effective_diff
from sandbox_executor.git_ref_helpers import _execution_parent_plan_branch as _execution_parent_plan_branch
from sandbox_executor.git_ref_helpers import _fetch_refspecs_error as _fetch_refspecs_error
from sandbox_executor.git_ref_helpers import _has_origin_remote as _has_origin_remote
from sandbox_executor.git_ref_helpers import _integrated_plan_recorded as _integrated_plan_recorded
from sandbox_executor.git_ref_helpers import _origin_refs_error as _origin_refs_error
from sandbox_executor.git_ref_helpers import _read_ledger_rows as _read_ledger_rows
from sandbox_executor.git_ref_helpers import _resolve_branch_ref as _resolve_branch_ref
from sandbox_executor.git_ref_helpers import _resolve_effective_diff_refs as _resolve_effective_diff_refs
from sandbox_executor.git_ref_helpers import _resolve_non_head_review_ref as _resolve_non_head_review_ref
from sandbox_executor.git_ref_helpers import _resolve_review_commit as _resolve_review_commit
from sandbox_executor.git_ref_helpers import _short_commit_sha as _short_commit_sha
from sandbox_executor.git_ref_helpers import _target_ref as _target_ref
from sandbox_executor.git_ref_helpers import _unfetched_branch_message as _unfetched_branch_message
from sandbox_executor.ledger import atomic_ledger_append, validate_ledger_file_unique_ids
from sandbox_executor.ledger.fragments import ledger_commit_paths
from sandbox_executor.ledger.lock import LedgerRewriteError
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.review_target_pr import _default_run_gh as _default_run_gh
from sandbox_executor.workspace_mount import workspace_mounted as workspace_mounted

logger = logging.getLogger(__name__)

ORIGIN_REMOTE = git_ref_helpers.ORIGIN_REMOTE
ORIGIN_REF_PREFIX = git_ref_helpers.ORIGIN_REF_PREFIX
LOCAL_HEAD_REF_PREFIX = git_ref_helpers.LOCAL_HEAD_REF_PREFIX
GIT_REMOTE_TIMEOUT_SECONDS = git_ref_helpers.GIT_REMOTE_TIMEOUT_SECONDS
SHORT_SHA_LOG_LENGTH = git_ref_helpers.SHORT_SHA_LOG_LENGTH
LEDGER_DIR_PREFIX = "holon-knowledge/ledger/"


def _fetch_branch_prefix_error(repo_dir: str, prefix: str) -> str | None:
    return _fetch_refspecs_error(repo_dir, [f"+{LOCAL_HEAD_REF_PREFIX}{prefix}/*:{ORIGIN_REF_PREFIX}{prefix}/*"])


def _fetch_branch_prefix(repo_dir: str, prefix: str) -> bool:
    return _fetch_branch_prefix_error(repo_dir, prefix) is None


def _origin_has_branch(repo_dir: str, branch: str) -> bool:
    res = run_git(
        ["rev-parse", "--verify", "--quiet", f"{ORIGIN_REF_PREFIX}{branch}^{{commit}}"],
        cwd=repo_dir,
        check=False,
    )
    return res.returncode == 0


def _checked_out_branch(repo_dir: str) -> str:
    head = run_git(["symbolic-ref", "--short", "-q", "HEAD"], cwd=repo_dir, check=False)
    return head.stdout.strip() if head.returncode == 0 and isinstance(head.stdout, str) else ""


def _is_ancestor_commit(repo_dir: str, ancestor_sha: str, descendant_sha: str) -> bool:
    result = run_git(["merge-base", "--is-ancestor", ancestor_sha, descendant_sha], cwd=repo_dir, check=False)
    return result.returncode == 0


def fast_forward_local_branch(context: FlowContext, branch: str, target_sha: str) -> bool:
    repo_dir = context.target_worktree
    local = run_git(
        ["rev-parse", "--verify", "--quiet", f"{LOCAL_HEAD_REF_PREFIX}{branch}"],
        cwd=repo_dir,
        check=False,
    )
    local_sha = local.stdout.strip() if local.returncode == 0 and isinstance(local.stdout, str) else ""
    if local_sha == target_sha:
        return True
    if local_sha and not _is_ancestor_commit(repo_dir, local_sha, target_sha):
        context.log(
            f"Warning: local branch '{branch}' has diverged from origin; it was not fast-forwarded "
            f"to {target_sha[:SHORT_SHA_LOG_LENGTH]}."
        )
        return False
    if _checked_out_branch(repo_dir) == branch:
        update_result = run_git(["merge", "--ff-only", "--quiet", target_sha], cwd=repo_dir, check=False)
    else:
        update_result = run_git(["branch", "-f", "--no-track", branch, target_sha], cwd=repo_dir, check=False)
    if update_result.returncode != 0:
        context.log(f"Warning: could not fast-forward local branch '{branch}' to {target_sha[:SHORT_SHA_LOG_LENGTH]}.")
        return False
    return True


def _track_local_branch(context: FlowContext, branch: str) -> None:
    remote = run_git(
        ["rev-parse", "--verify", "--quiet", f"{ORIGIN_REF_PREFIX}{branch}^{{commit}}"],
        cwd=context.target_worktree,
        check=False,
    )
    remote_sha = remote.stdout.strip() if remote.returncode == 0 and isinstance(remote.stdout, str) else ""
    if not remote_sha:
        context.log(f"Warning: could not update local branch '{branch}' from origin; using origin/{branch}.")
        return
    fast_forward_local_branch(context, branch, remote_sha)


def _git_show_text(repo_dir: str, ref: str, path: str) -> str | None:
    res = run_git(["show", f"{ref}:{path}"], cwd=repo_dir, check=False)
    if res.returncode != 0 or not isinstance(res.stdout, str):
        return None
    return res.stdout


def _append_superseding_execution_row(
    context: FlowContext, exec_branch: str, row: dict[str, Any], base_ref: str | None = None
) -> str | None:
    message = f"execute: record {row.get('status') or 'superseding'} row for {row.get('execution_id')}"
    if base_ref is None:
        return _append_ledger_row(context, exec_branch, "executions.jsonl", row, message)
    return _append_ledger_row_at(context, (exec_branch, base_ref), "executions.jsonl", row, message)


def _append_ledger_row(context: FlowContext, branch: str, ledger: str, row: dict[str, Any], msg: str) -> str | None:
    return _append_ledger_row_at(context, (branch, f"{ORIGIN_REF_PREFIX}{branch}"), ledger, row, msg)


def _append_ledger_row_at(
    context: FlowContext, target: tuple[str, str], ledger: str, row: dict[str, Any], msg: str
) -> str | None:
    (branch, base_ref), repo_dir = target, context.target_worktree
    ledger_rel = f"{LEDGER_DIR_PREFIX}{ledger}"
    try:
        with _ledger_worktree(repo_dir, base_ref, run_git) as worktree:
            ledger_path = os.path.join(worktree, ledger_rel)
            os.makedirs(os.path.dirname(ledger_path), exist_ok=True)
            with atomic_ledger_append(ledger_path) as handle:
                handle.write(json.dumps(row) + "\n")
            id_key, parent_key = _ledger_unique_id_keys(ledger)
            validate_ledger_file_unique_ids(ledger_path, id_key=id_key, parent_key=parent_key)
            run_git(["add", *ledger_commit_paths(worktree, ledger)], cwd=worktree)
            commit_env = {**EXECUTOR_GIT_ENV, **os.environ, "DOCKER_CLI_HINTS": "false"}
            run_git(["commit", "-m", msg], cwd=worktree, env=commit_env)
            pushed_sha = run_git(["rev-parse", "HEAD"], cwd=worktree).stdout.strip()
            run_git(
                ["push", ORIGIN_REMOTE, f"HEAD:{LOCAL_HEAD_REF_PREFIX}{branch}"],
                cwd=worktree,
                timeout=GIT_REMOTE_TIMEOUT_SECONDS,
            )
    except LedgerRewriteError:
        raise
    except (RuntimeError, TimeoutError, OSError, ValueError) as exc:
        return redact_agent_secrets(str(exc))
    # why: the row is already pushed to origin, so a failed local ref sync must never be reported as a failed write
    _sync_local_execution_refs(context, branch, pushed_sha)
    return None


def _sync_local_execution_refs(context: FlowContext, exec_branch: str, pushed_sha: str) -> None:
    repo_dir = context.target_worktree
    remote_ref = f"{ORIGIN_REF_PREFIX}{exec_branch}"
    if run_git(["update-ref", remote_ref, pushed_sha], cwd=repo_dir, check=False).returncode != 0:
        context.log(
            f"Warning: could not update '{remote_ref}' to the pushed commit {pushed_sha[:SHORT_SHA_LOG_LENGTH]}."
        )
    fast_forward_local_branch(context, exec_branch, pushed_sha)


git_refs_child_branches._fetch_branch_prefix = _fetch_branch_prefix

_LEAF_MIRRORED_ATTRS = frozenset(
    {
        "run_git",
        "workspace_mounted",
        "_default_run_gh",
        "_execution_parent_plan_branch",
        "_integrated_plan_recorded",
        "_commit_ref",
        "_target_ref",
        "_combined_diff_verdict",
        "_fetch_refspecs_error",
        "_resolve_branch_ref",
        "_resolve_non_head_review_ref",
        "_short_commit_sha",
        "_resolve_review_commit",
        "_has_origin_remote",
        "_unfetched_branch_message",
        "_origin_refs_error",
        "_resolve_effective_diff_refs",
        "_read_ledger_rows",
        "_execution_effective_diff",
    }
)
_CHILD_BRANCH_MIRRORED_ATTRS = frozenset(
    {
        "run_git",
        "_fetch_branch_prefix",
        "_list_child_branches",
        "_snapshot_child_branches",
        "_discover_child_branch",
    }
)


class _GitRefsModule(types.ModuleType):
    # why: existing tests monkeypatch moved seams on flow.git_refs; mirror writes downward to leaf and sibling
    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        if name in _LEAF_MIRRORED_ATTRS:
            setattr(git_ref_helpers, name, value)
        if name in _CHILD_BRANCH_MIRRORED_ATTRS:
            setattr(git_refs_child_branches, name, value)


sys.modules[__name__].__class__ = _GitRefsModule
