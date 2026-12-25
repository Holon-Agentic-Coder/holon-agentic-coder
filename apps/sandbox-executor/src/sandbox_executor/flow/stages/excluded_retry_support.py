from __future__ import annotations

import os
from collections.abc import Iterable
from typing import TYPE_CHECKING, Protocol

from sandbox_executor.excluded_paths import EXCLUDED_CHANGE_HEADING, excluded_file_refusals, file_system_folds_case
from sandbox_executor.flow.git_refs import _resolve_branch_ref
from sandbox_executor.git import changed_paths

if TYPE_CHECKING:
    from sandbox_executor.flow.context import FlowContext

# why: transient like the target merge notice; never checkpointed, so FlowContext and its schema stay unchanged.
_EXCLUDED_RETRY_FILES_ATTR = "_excluded_retry_files"


class _ContinuedRun(Protocol):
    repo_dir: str
    continued_branch: str


def _context_excluded_refusals(context: FlowContext, paths: Iterable[str]) -> dict[str, str]:
    worktree = os.path.abspath(context.target_worktree or os.getcwd())
    return excluded_file_refusals(context.intent_data, paths, fold_case=file_system_folds_case(worktree))


def _carry_excluded_retry_files(context: FlowContext, files: Iterable[str]) -> None:
    carried = getattr(context, _EXCLUDED_RETRY_FILES_ATTR, ())
    setattr(context, _EXCLUDED_RETRY_FILES_ATTR, tuple(dict.fromkeys((*carried, *files))))


def _continued_branch_excluded_files(context: FlowContext, state: _ContinuedRun) -> list[str]:
    if not state.continued_branch:
        return []
    plan_ref = _resolve_branch_ref(state.repo_dir, str(context.plan_branch))
    branch_ref = _resolve_branch_ref(state.repo_dir, state.continued_branch)
    try:
        if not plan_ref or not branch_ref:
            raise RuntimeError("the plan or execution branch is not available locally or on origin")
        changed = changed_paths(state.repo_dir, plan_ref, branch_ref)
    except (RuntimeError, TimeoutError) as exc:
        context.log(
            f"Stage 3: could not read the changes on '{state.continued_branch}' ({exc}); the executor is told only "
            "about excluded files carried from the re-plan."
        )
        return []
    return list(_context_excluded_refusals(context, changed))


def _excluded_retry_instruction(context: FlowContext, state: _ContinuedRun) -> str:
    carried = getattr(context, _EXCLUDED_RETRY_FILES_ATTR, ())
    files = list(dict.fromkeys((*carried, *_continued_branch_excluded_files(context, state))))
    if not files:
        return ""
    # why: an amendment may clear the excluded list after the refusal, and the instruction must still name every file
    named = {path: f"{path} is excluded by the intent" for path in files}
    refusals = {**named, **_context_excluded_refusals(context, files)}
    lines = [
        f"- Do the work without `{path}` ({refusal}), and revert any change to it that is already on the execution "
        "branch with a new commit; never rewrite the branch history."
        for path, refusal in refusals.items()
    ]
    intro = "The intent excludes these files. Do not change them in this run:"
    return "\n".join([EXCLUDED_CHANGE_HEADING, "", intro, "", *lines])
