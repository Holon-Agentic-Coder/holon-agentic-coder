from __future__ import annotations

import json
import os
import re
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.git_refs_branches import EXECUTOR_GIT_ENV, _matches_dispatch_suffix
from sandbox_executor.flow.git_refs_ledger import DEFAULT_LEDGER_REVISION as DEFAULT_LEDGER_REVISION
from sandbox_executor.flow.git_refs_ledger import _latest_execution_summary as _latest_execution_summary
from sandbox_executor.flow.git_refs_ledger import _ledger_unique_id_keys
from sandbox_executor.flow.git_refs_ledger import _parse_ledger_revision as _parse_ledger_revision
from sandbox_executor.flow.ledger_worktree import _ledger_worktree
from sandbox_executor.git import run_git
from sandbox_executor.git_ref_helpers import BRANCH_TIP_SUFFIX as BRANCH_TIP_SUFFIX
from sandbox_executor.git_ref_helpers import EXECUTION_BRANCH_MARKER as EXECUTION_BRANCH_MARKER
from sandbox_executor.git_ref_helpers import GIT_REMOTE_TIMEOUT_SECONDS as GIT_REMOTE_TIMEOUT_SECONDS
from sandbox_executor.git_ref_helpers import LOCAL_HEAD_REF_PREFIX as LOCAL_HEAD_REF_PREFIX
from sandbox_executor.git_ref_helpers import ORIGIN_REF_PREFIX as ORIGIN_REF_PREFIX
from sandbox_executor.git_ref_helpers import ORIGIN_REMOTE as ORIGIN_REMOTE
from sandbox_executor.git_ref_helpers import SHORT_SHA_LOG_LENGTH as SHORT_SHA_LOG_LENGTH
from sandbox_executor.git_ref_helpers import OriginFetch as OriginFetch
from sandbox_executor.git_ref_helpers import _combined_diff_verdict as _combined_diff_verdict
from sandbox_executor.git_ref_helpers import _execution_effective_diff as _execution_effective_diff
from sandbox_executor.git_ref_helpers import _execution_parent_plan_branch as _execution_parent_plan_branch
from sandbox_executor.git_ref_helpers import _fetch_refspecs_error as _fetch_refspecs_error
from sandbox_executor.git_ref_helpers import _has_origin_remote as _has_origin_remote
from sandbox_executor.git_ref_helpers import _integrated_plan_recorded as _integrated_plan_recorded
from sandbox_executor.git_ref_helpers import _origin_refs_error as _origin_refs_error
from sandbox_executor.git_ref_helpers import _resolve_branch_ref as _resolve_branch_ref
from sandbox_executor.git_ref_helpers import _resolve_effective_diff_refs as _resolve_effective_diff_refs
from sandbox_executor.git_ref_helpers import _resolve_non_head_review_ref as _resolve_non_head_review_ref
from sandbox_executor.git_ref_helpers import _resolve_review_commit as _resolve_review_commit
from sandbox_executor.git_ref_helpers import _short_commit_sha as _short_commit_sha
from sandbox_executor.git_ref_helpers import _unfetched_branch_message as _unfetched_branch_message
from sandbox_executor.ledger import atomic_ledger_append, validate_ledger_file_unique_ids
from sandbox_executor.ledger.fragments import ledger_commit_paths
from sandbox_executor.ledger.lock import LedgerRewriteError
from sandbox_executor.plan_ledger_agent_edit import PLAN_LEDGER_NAME
from sandbox_executor.redaction import redact_agent_secrets

LEDGER_DIR_PREFIX = "holon-knowledge/ledger/"


def _branch_prefix_refspec(prefix: str) -> str:
    return f"+{LOCAL_HEAD_REF_PREFIX}{prefix}/*:{ORIGIN_REF_PREFIX}{prefix}/*"


def _fetch_branch_prefix(repo_dir: str, prefix: str) -> bool:
    return _fetch_refspecs_error(repo_dir, [_branch_prefix_refspec(prefix)]) is None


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


def _list_child_branches(repo_dir: str, parent_prefix: str, marker: str) -> set[str]:
    pattern = re.compile(rf"^{re.escape(parent_prefix)}/{re.escape(marker)}-\d+-[^/]+{re.escape(BRANCH_TIP_SUFFIX)}$")
    res = run_git(
        ["for-each-ref", "--format=%(refname)", f"{ORIGIN_REF_PREFIX}{parent_prefix}/"],
        cwd=repo_dir,
        check=False,
    )
    stdout = res.stdout if isinstance(res.stdout, str) else ""
    names = (line.strip().removeprefix(ORIGIN_REF_PREFIX) for line in stdout.splitlines())
    return {name for name in names if pattern.match(name)}


def _snapshot_child_branches(repo_dir: str, parent_prefix: str, marker: str) -> set[str] | None:
    if not _fetch_branch_prefix(repo_dir, parent_prefix):
        return None
    return _list_child_branches(repo_dir, parent_prefix, marker)


def _discover_child_branch(
    repo_dir: str,
    parent_prefix: str,
    marker: str,
    before: set[str],
    preferred_suffix: str,
) -> tuple[str | None, str | None]:
    new_branches = sorted(_list_child_branches(repo_dir, parent_prefix, marker) - before)
    if not new_branches:
        return None, None
    matching = [branch for branch in new_branches if _matches_dispatch_suffix(branch, preferred_suffix)]
    if not matching:
        return None, (
            f"new {marker}-branches under {parent_prefix} do not match the dispatched runner/model "
            f"('{preferred_suffix.lstrip('-')}'): {', '.join(new_branches)}; refusing to adopt another run's branch"
        )
    if len(matching) > 1:
        return None, (
            f"ambiguous {marker}-branches under {parent_prefix}: {len(matching)} appeared during dispatch "
            f"({', '.join(matching)}); refusing to guess which one this run produced"
        )
    return matching[0], None


def _git_show_text(repo_dir: str, ref: str, path: str) -> str | None:
    res = run_git(["show", f"{ref}:{path}"], cwd=repo_dir, check=False)
    if res.returncode != 0 or not isinstance(res.stdout, str):
        return None
    return res.stdout


def _append_superseding_execution_row(
    context: FlowContext, exec_branch: str, row: dict[str, Any], base_ref: str | None = None
) -> str | None:
    message = f"execute: record {row.get('status') or 'superseding'} row for {row.get('execution_id')}"
    target = exec_branch if base_ref is None else (exec_branch, base_ref)
    return _append_ledger_row(context, target, "executions.jsonl", row, message)


def _append_ledger_row(
    context: FlowContext, target: str | tuple[str, str], ledger: str, row: dict[str, Any], msg: str
) -> str | None:
    branch, base_ref = target if isinstance(target, tuple) else (target, f"{ORIGIN_REF_PREFIX}{target}")
    repo_dir = context.target_worktree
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
    if ledger == PLAN_LEDGER_NAME:
        # why: deferred because flow.review imports this module.
        from sandbox_executor.flow.review.ledger_authorship import _record_engine_plan_row

        # why: a correction row the scope gate cannot see would cycle the loop, so its state failure is returned.
        return _record_engine_plan_row(context, row, pushed_sha)
    return None


def _sync_local_execution_refs(context: FlowContext, exec_branch: str, pushed_sha: str) -> None:
    repo_dir = context.target_worktree
    remote_ref = f"{ORIGIN_REF_PREFIX}{exec_branch}"
    if run_git(["update-ref", remote_ref, pushed_sha], cwd=repo_dir, check=False).returncode != 0:
        context.log(
            f"Warning: could not update '{remote_ref}' to the pushed commit {pushed_sha[:SHORT_SHA_LOG_LENGTH]}."
        )
    fast_forward_local_branch(context, exec_branch, pushed_sha)
