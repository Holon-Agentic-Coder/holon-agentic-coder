from __future__ import annotations

import functools
import os
import shutil
import tempfile
from dataclasses import dataclass, replace

from sandbox_executor.flow.git_refs import LEDGER_DIR_PREFIX, _fetch_refspecs_error
from sandbox_executor.flow.github.merge import PROTECTED_BRANCHES, _bare_branch
from sandbox_executor.flow.host_remote import push_commit
from sandbox_executor.flow.ledger_interleave import _resolve_ledger_file
from sandbox_executor.flow.ledger_reconcile import ConflictResolutionError
from sandbox_executor.flow.review.git_identity import REVIEW_GIT_ENV
from sandbox_executor.git import run_git
from sandbox_executor.ledger import LedgerRewriteError
from sandbox_executor.merge_commit_guard import GitCommand, merge_parents_error
from sandbox_executor.redaction import redact_agent_secrets


@dataclass(frozen=True)
class _MergeOutcome:
    merged: bool
    ledger_only: bool = False
    conflicting_paths: tuple[str, ...] = ()
    error: str = ""
    head_sha: str = ""


def _merge_target_ledger_only(worktree: str, target_ref: str, message: str) -> _MergeOutcome:
    env = {**os.environ, **REVIEW_GIT_ENV}
    merge = run_git(["merge", "--no-ff", "-m", message, target_ref], cwd=worktree, check=False, env=env)
    if merge.returncode == 0:
        return _MergeOutcome(merged=True)
    unmerged = run_git(["diff", "--name-only", "--diff-filter=U"], cwd=worktree, check=False).stdout or ""
    paths = tuple(line.strip() for line in unmerged.splitlines() if line.strip())
    if not paths or not all(path.startswith(LEDGER_DIR_PREFIX) and path.endswith(".jsonl") for path in paths):
        run_git(["merge", "--abort"], cwd=worktree, check=False)
        error = "" if paths else redact_agent_secrets((merge.stderr or merge.stdout or "").strip())
        return _MergeOutcome(merged=False, conflicting_paths=paths, error=error)
    # why: ledger rows reconcile mechanically by created_at, so a ledger-only merge runs no tests.
    error = _ledger_reconciliation_error(worktree, paths)
    if error:
        run_git(["merge", "--abort"], cwd=worktree, check=False)
        return _MergeOutcome(merged=False, conflicting_paths=paths, error=error)
    run_git(["commit", "-m", message], cwd=worktree, env=env)
    return _MergeOutcome(merged=True, ledger_only=True, conflicting_paths=paths)


def _ledger_reconciliation_error(worktree: str, paths: tuple[str, ...]) -> str:
    for path in paths:
        try:
            _resolve_ledger_file(worktree, path)
        except ConflictResolutionError as exc:
            return str(exc)
    return ""


def _merge_commit_error(git: GitCommand, branch_tip: str, target_tip: str) -> str | None:
    head = git(["rev-parse", "--verify", "HEAD"]).stdout.strip()
    # why: a target the branch already holds gives no merge commit; the ancestor check proves it, not an exit code
    if head and head == branch_tip and git(["merge-base", "--is-ancestor", target_tip, head]).returncode == 0:
        return None
    return merge_parents_error(git, branch_tip, target_tip)


def _follow_merged_head(repo_dir: str, branch: str, merged_sha: str) -> None:
    # why: following the pushed merge lets the next ledger commit push as a fast-forward; Stage 5 syncs a diverged one.
    ref = f"refs/heads/{branch}"
    old = run_git(["rev-parse", "--verify", "--quiet", ref], cwd=repo_dir, check=False).stdout.strip()
    if not old or run_git(["merge-base", "--is-ancestor", old, merged_sha], cwd=repo_dir, check=False).returncode:
        return
    if run_git(["symbolic-ref", "--quiet", "HEAD"], cwd=repo_dir, check=False).stdout.strip() == ref:
        run_git(["merge", "--ff-only", "-q", merged_sha], cwd=repo_dir, check=False)
    else:
        run_git(["update-ref", ref, merged_sha, old], cwd=repo_dir, check=False)


def _merge_and_push(repo_dir: str, branch: str, target_branch: str, trailers: str = "") -> _MergeOutcome:
    if _bare_branch(branch) in PROTECTED_BRANCHES:
        return _MergeOutcome(merged=False, error=f"refusing to push to protected branch '{branch}'")
    fetch_error = _fetch_refspecs_error(
        repo_dir, [f"+refs/heads/{b}:refs/remotes/origin/{b}" for b in (target_branch, branch)]
    )
    if fetch_error:
        return _MergeOutcome(merged=False, error=f"fetching '{target_branch}' and '{branch}' failed: {fetch_error}")
    message = f"Merge {target_branch} into {branch} (conflict gate)" + (f"\n\n{trailers}" if trailers else "")
    tmp_root = tempfile.mkdtemp(prefix="holon-conflict-gate-")
    worktree = os.path.join(tmp_root, "worktree")
    try:
        run_git(["worktree", "add", "--detach", worktree, f"refs/remotes/origin/{branch}"], cwd=repo_dir)
        git = functools.partial(run_git, cwd=worktree, check=False)
        target_ref = f"refs/remotes/origin/{target_branch}"
        branch_tip, target_tip = (
            git(["rev-parse", "--verify", f"{ref}^{{commit}}"]).stdout.strip() for ref in ("HEAD", target_ref)
        )
        outcome = _merge_target_ledger_only(worktree, target_ref, message)
        parents_error = _merge_commit_error(git, branch_tip, target_tip) if outcome.merged else None
        if parents_error:
            # why: a commit that is not the merge of both tips is not pushed; the worktree with it is thrown away
            return _MergeOutcome(merged=False, error=parents_error)
        if outcome.merged:
            merged_sha = run_git(["rev-parse", "HEAD"], cwd=worktree).stdout.strip()
            push_commit(repo_dir, merged_sha, branch)
            run_git(["update-ref", f"refs/remotes/origin/{branch}", merged_sha], cwd=repo_dir, check=False)
            _follow_merged_head(repo_dir, branch, merged_sha)
            return replace(outcome, head_sha=merged_sha)
        return outcome
    except LedgerRewriteError:
        raise
    except (RuntimeError, TimeoutError, OSError, ValueError) as exc:
        return _MergeOutcome(merged=False, error=redact_agent_secrets(str(exc)))
    finally:
        run_git(["worktree", "remove", "--force", worktree], cwd=repo_dir, check=False)
        run_git(["worktree", "prune"], cwd=repo_dir, check=False)
        shutil.rmtree(tmp_root, ignore_errors=True)
