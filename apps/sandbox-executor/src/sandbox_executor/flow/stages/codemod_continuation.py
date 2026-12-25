from __future__ import annotations

import contextlib
import os
from dataclasses import dataclass

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.git_refs import LOCAL_HEAD_REF_PREFIX, ORIGIN_REF_PREFIX, _checked_out_branch
from sandbox_executor.flow.review.head_test_evidence import TestMeasurement
from sandbox_executor.flow.stages.codemod_ops_ast import _Codemod
from sandbox_executor.flow.stages.execute_amend import in_place_execution
from sandbox_executor.flow.stages.targeted_codemod import _codemod_test_note
from sandbox_executor.git import GitCommandError, run_git
from sandbox_executor.ledger.reconcile import reconcile_ledger_file
from sandbox_executor.plan_ev_sync import restore_files
from sandbox_executor.ref_names import execution_id_of

_CODEMOD_IDENTITY = {
    "GIT_AUTHOR_NAME": "Holon Flow Codemod Path",
    "GIT_AUTHOR_EMAIL": "flow-codemod-path@holon-agentic-coder.com",
    "GIT_COMMITTER_NAME": "Holon Flow Codemod Path",
    "GIT_COMMITTER_EMAIL": "flow-codemod-path@holon-agentic-coder.com",
}
_LEDGER_DIR = "holon-knowledge/ledger/"
_LEDGER_SUFFIX = ".jsonl"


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


def _reconcile_ledger_conflicts(repo_dir: str, env: dict[str, str]) -> str | None:
    unmerged = run_git(["diff", "--name-only", "--diff-filter=U"], cwd=repo_dir).stdout.split()
    others = [path for path in unmerged if not (path.startswith(_LEDGER_DIR) and path.endswith(_LEDGER_SUFFIX))]
    if not unmerged or others:
        return f"conflicting path(s): {', '.join(others or unmerged) or 'unknown'}"
    for path in unmerged:
        # why: the same prefix side as the agent executor's ledger reconciliation keeps both paths in step
        if not reconcile_ledger_file(os.path.join(repo_dir, path), prefix_side="theirs"):
            return f"the ledger file {path} could not be reconciled"
        run_git(["add", "--", path], cwd=repo_dir)
    run_git(["commit", "-q", "--no-edit"], cwd=repo_dir, env=env)
    return None


def _merge_plan_tip(repo_dir: str, branch: str, plan_tip: str, original_branch: str) -> None:
    merge = ["merge", "-q", "--no-edit", "-m", f"Merge the revised plan into '{branch}'", plan_tip]
    env = {**os.environ, **_CODEMOD_IDENTITY}
    try:
        run_git(merge, cwd=repo_dir, env=env)
        return
    except GitCommandError as exc:
        merge_error = exc.stderr.strip()
    try:
        # why: like the agent executor, ledger-only conflicts are reconciled and only other paths stop the run
        refusal = _reconcile_ledger_conflicts(repo_dir, env)
    except GitCommandError as exc:
        refusal = exc.stderr.strip()
    if refusal is None:
        return
    _run_rollback(repo_dir, [["merge", "--abort"], ["checkout", "-q", original_branch]])
    raise ValueError(
        f"the revised plan does not merge into the existing execution branch '{branch}': {refusal or merge_error} "
        "The merge was aborted and the branch is unchanged."
    )


def _check_out_execution_branch(repo_dir: str, target: _ExecutionTarget, original_branch: str) -> str:
    if not target.continued:
        run_git(["checkout", "-q", "-B", target.exec_branch], cwd=repo_dir)
        return run_git(["rev-parse", "HEAD"], cwd=repo_dir).stdout.strip()
    plan_tip = run_git(["rev-parse", "HEAD"], cwd=repo_dir).stdout.strip()
    _check_out_continued_branch(repo_dir, target.exec_branch, original_branch)
    tip = run_git(["rev-parse", "HEAD"], cwd=repo_dir).stdout.strip()
    # why: like the agent executor, the continued branch carries the revised plan so its pull request and gates see it
    _merge_plan_tip(repo_dir, target.exec_branch, plan_tip, original_branch)
    return tip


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


def _continued_notes_section(
    context: FlowContext, exec_branch: str, ops: list[_Codemod], measurement: TestMeasurement
) -> str:
    steps = "\n".join(f"- `{op.op}` on `{op.path}`" for op in ops)
    return f"""
## Amended Run: Codemod Fast Path

After an intent amendment, the deterministic Stage 3 codemod fast path continued execution branch `{exec_branch}` for
plan `{context.plan_branch}` and applied {len(ops)} mechanical codemod operation(s) with 0 LLM calls.

### Steps Executed

{steps}

### Tests Run

- `uv run task lint`: passed (verification gate run by the codemod fast path)
{_codemod_test_note(measurement)}
"""
