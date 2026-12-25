from __future__ import annotations

import contextlib
import os
from dataclasses import dataclass

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.git_refs import LOCAL_HEAD_REF_PREFIX, ORIGIN_REF_PREFIX, _checked_out_branch
from sandbox_executor.flow.stages.execute_amend import in_place_execution
from sandbox_executor.git import GitCommandError, run_git
from sandbox_executor.plan_ev_sync import restore_files
from sandbox_executor.ref_names import execution_id_of


@dataclass(frozen=True)
class _ExecutionTarget:
    exec_id: str
    exec_branch: str
    continued: bool = False

    @property
    def notes_path(self) -> str:
        return f"executions/{self.exec_id}.md"


def _continued_execution_target(context: FlowContext) -> _ExecutionTarget | None:
    execution = in_place_execution(context)
    if execution is None or execution.is_completed or execution.is_unpublished:
        return None
    return _ExecutionTarget(execution_id_of(execution.branch), execution.branch, continued=True)


def _has_local_branch(repo_dir: str, branch: str) -> bool:
    probe = ["rev-parse", "--verify", "--quiet", f"{LOCAL_HEAD_REF_PREFIX}{branch}^{{commit}}"]
    return run_git(probe, cwd=repo_dir, check=False).returncode == 0


def _check_out_continued_branch(repo_dir: str, branch: str, original_branch: str) -> None:
    origin_ref = f"{ORIGIN_REF_PREFIX}{branch}"
    if not _has_local_branch(repo_dir, branch):
        run_git(["checkout", "-q", "-b", branch, origin_ref], cwd=repo_dir)
        return
    run_git(["checkout", "-q", branch], cwd=repo_dir)
    try:
        run_git(["merge", "-q", "--ff-only", origin_ref], cwd=repo_dir)
    except GitCommandError:
        # why: a local branch that diverged from origin is never overwritten; the caller reports the refusal
        run_git(["checkout", "-q", original_branch], cwd=repo_dir)
        raise


def _check_out_execution_branch(repo_dir: str, target: _ExecutionTarget, original_branch: str) -> str:
    if target.continued:
        _check_out_continued_branch(repo_dir, target.exec_branch, original_branch)
    else:
        run_git(["checkout", "-q", "-B", target.exec_branch], cwd=repo_dir)
    return run_git(["rev-parse", "HEAD"], cwd=repo_dir).stdout.strip()


def _run_rollback(repo_dir: str, commands: list[list[str]]) -> None:
    for args in commands:
        with contextlib.suppress(GitCommandError):
            run_git(args, cwd=repo_dir)


def _remove_notes(repo_dir: str, target: _ExecutionTarget) -> None:
    with contextlib.suppress(FileNotFoundError):
        os.remove(os.path.join(repo_dir, target.notes_path))


def _restore_continued_branch(repo_dir: str, target: _ExecutionTarget, original_branch: str, tip: str) -> None:
    # why: the continued branch carries the open pull request, so a failed run resets it and never deletes it
    if _checked_out_branch(repo_dir) == target.exec_branch:
        _remove_notes(repo_dir, target)
        _run_rollback(repo_dir, [["reset", "-q", "--hard", tip]])
    _run_rollback(repo_dir, [["checkout", "-q", original_branch]])


def _restore_execution_tree(
    repo_dir: str, target: _ExecutionTarget, original_branch: str, tip: str, before: dict[str, bytes | None]
) -> None:
    if target.continued:
        _restore_continued_branch(repo_dir, target, original_branch, tip)
        restore_files(before, list(before))
        return
    # why: mirror the plan fast path rollback so a failed run never strands the shared worktree on an E-* branch
    restore_files(before, list(before))
    _remove_notes(repo_dir, target)
    _run_rollback(repo_dir, [["checkout", "-q", original_branch], ["branch", "-D", target.exec_branch]])
