from __future__ import annotations

import os

from sandbox_executor.flow.context import FlowContext, FlowStage
from sandbox_executor.flow.review.resolver_partial_edits import (
    _git_or_raise,
    _PartialEditsError,
    _save_partial_edits,
    _uncommitted_resolver_paths,
)

_BACKUP_FAILURES = (_PartialEditsError, OSError, UnicodeError)
_BACKUP_FAILED_ATTR = "_worktree_edit_backup_failed"


def _back_up_uncommitted_worktree_edits(context: FlowContext, resumed_from: FlowStage | None) -> None:
    setattr(context, _BACKUP_FAILED_ATTR, False)
    worktree = context.target_worktree
    if resumed_from is None or context.dry_run or not os.path.isdir(worktree):
        return
    try:
        uncommitted_paths = _uncommitted_resolver_paths(worktree)
    except _BACKUP_FAILURES as read_failure:
        setattr(context, _BACKUP_FAILED_ATTR, True)
        context.log(
            "Warning: the uncommitted changes in the worktree could not be read before the resumed stage "
            f"'{resumed_from.value}' ({read_failure}); no copy of them was saved. The run continues."
        )
        return
    if not uncommitted_paths:
        return
    finding = (
        "Warning: uncommitted changes were found in the worktree before the resumed stage "
        f"'{resumed_from.value}' ({', '.join(uncommitted_paths)})"
    )
    try:
        head_commit = _git_or_raise(["rev-parse", "--short", "HEAD"], worktree).strip()
        patch_path = _save_partial_edits(worktree, context.review_iterations_done, uncommitted_paths).patch_path
    except _BACKUP_FAILURES as save_failure:
        setattr(context, _BACKUP_FAILED_ATTR, True)
        context.log(f"{finding}; no copy of them could be saved ({save_failure}). The run continues.")
        return
    context.log(
        f"{finding}; a copy is saved at {patch_path} (`git apply {patch_path}` restores it on commit {head_commit})."
    )
