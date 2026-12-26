from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow.checkpoint import load_checkpoint, save_checkpoint
from sandbox_executor.flow.child_progress import _PARENT_AMENDMENT_KEY, MERGED, PROGRESS_KEY, REVIEW_DONE
from sandbox_executor.flow.context import FlowContext, FlowStage, StageStatus
from sandbox_executor.flow.github.ci_reverify import approved_head_of
from sandbox_executor.flow.review.approval_coverage import approval_covers
from sandbox_executor.flow.review.approval_revision import _newest_amendment_revision
from sandbox_executor.flow.review_restart import _AMENDED_AFTER_APPROVAL, _withdraw_uncounted_approval
from sandbox_executor.flow.stages.plan_amend_refusal import _NOTHING_WRITTEN
from sandbox_executor.flow.stages.split_amendment import (
    _SPLIT_AMENDMENT_KEY,
    _approved_checkpoint_stage,
    _checkpointed_child_context,
    _child_checkpoint_path,
    _decomposition_payload,
    _reset_rereviewed,
)
from sandbox_executor.git import run_git

_EXECUTE = FlowStage.EXECUTE.value
_REVIEW = FlowStage.REVIEW.value
_CALIBRATE = FlowStage.CALIBRATE.value
_COMPLETED = FlowStage.COMPLETED.value


def _is_amended_split_parent(context: Any) -> bool:
    if not isinstance(getattr(context, "stage_results", None), Mapping):
        return False
    payload = _decomposition_payload(context)
    if payload is None:
        return False
    intent_data = context.intent_data if isinstance(context.intent_data, Mapping) else {}
    return _PARENT_AMENDMENT_KEY in payload or _SPLIT_AMENDMENT_KEY in intent_data


def _unfinished_children(context: FlowContext) -> list[str]:
    payload = _decomposition_payload(context) or {}
    progress = [entry for entry in payload.get(PROGRESS_KEY) or [] if isinstance(entry, Mapping)]
    return [str(entry.get("slug") or entry.get("index")) for entry in progress if entry.get("status") != MERGED]


def _integration_finished(context: FlowContext) -> bool:
    result = context.stage_results.get(_EXECUTE)
    return result is not None and result.status == StageStatus.SUCCESS


def _execution_head(repo_dir: str, execution_branch: str) -> str | None:
    ref = f"refs/remotes/origin/{execution_branch}"
    proc = run_git(["rev-parse", "--verify", "-q", ref], cwd=repo_dir, check=False)
    head = str(proc.stdout or "").strip() if proc.returncode == 0 else ""
    return head or None


def _amendment_newer_than_approval(context: FlowContext) -> bool:
    if context.intent_amended or not approved_head_of(context) or not context.execution_branch:
        return True
    repo_dir = context.target_worktree or "."
    head = _execution_head(repo_dir, context.execution_branch)
    # why: a head that cannot be read cannot show that the approval saw the amendment row, so it is reviewed again
    return head is None or not approval_covers(context, repo_dir, head).covers


def _decided_stage(context: FlowContext, asked: str | None) -> tuple[str, str]:
    if unfinished := _unfinished_children(context):
        return _EXECUTE, f"sub-intent(s) {', '.join(unfinished)} are not merged yet and continue with the amended text"
    if not _integration_finished(context):
        return _EXECUTE, "every sub-intent is merged but the combined pull request is not yet integrated"
    # why: a completed parent whose approval saw the amendment row only re-checks calibration, never a full review
    if asked in (_CALIBRATE, _COMPLETED) and not _amendment_newer_than_approval(context):
        return _CALIBRATE, "the last approval already covers the newest amendment row"
    return _REVIEW, "every sub-intent is merged, so the combined pull request is corrected and reviewed in full"


def _amended_split_resume_stage(context: FlowContext, checkpoint_stage: str | None, requested_stage: str | None) -> str:
    asked = requested_stage or checkpoint_stage
    stage, reason = _decided_stage(context, asked)
    if stage == _REVIEW and approved_head_of(context) and _amendment_newer_than_approval(context):
        _withdraw_uncounted_approval(context, _AMENDED_AFTER_APPROVAL)
    context.log(
        f"Amended split flow: the resume starts at stage '{stage}' (asked: '{asked or 'none'}'): {reason}; the plan "
        "is never written again."
    )
    return stage


def _saved_child(context: FlowContext, entry: Mapping[str, Any]) -> FlowContext | None:
    path = _child_checkpoint_path(context, entry)
    if not os.path.exists(path):
        return None
    try:
        return _checkpointed_child_context(context, path)
    except (OSError, ValueError):
        return None


def _child_approval_withdrawal(context: FlowContext, entry: Mapping[str, Any], child: FlowContext | None) -> str | None:
    repo_dir = context.target_worktree or "."
    branch = str((child.execution_branch if child is not None else None) or entry.get("execution_branch") or "")
    head = _execution_head(repo_dir, branch) if branch else None
    if head is None:
        return "its execution head on origin cannot be read"
    if child is None:
        unsaved = FlowContext(target_worktree=repo_dir, intent_branch=str(entry.get("intent_branch") or ""))
        # why: the approval record is gone with the checkpoint, so only a ledger with no amendment row keeps it
        if _newest_amendment_revision(unsaved, repo_dir, head) is None:
            return None
        return "its intent was amended or its ledger cannot be read, and its approval record is gone"
    coverage = approval_covers(child, repo_dir, head)
    return None if coverage.covers else f"its approval does not cover head {head[:12]} ({coverage.how})"


def _unmerged_children(context: FlowContext) -> list[tuple[dict[str, Any], FlowContext | None]]:
    payload = _decomposition_payload(context) or {}
    unmerged = [entry for entry in payload.get(PROGRESS_KEY) or [] if isinstance(entry, dict)]
    return [(entry, _saved_child(context, entry)) for entry in unmerged if entry.get("status") != MERGED]


def _refuse_unresumable_reviewed_children(context: FlowContext) -> None:
    for entry, child in _unmerged_children(context):
        if entry.get("status") != REVIEW_DONE:
            if child is not None:
                _refuse_unresumable_reviewed_children(child)
            continue
        withdrawn = None if child is not None else _child_approval_withdrawal(context, entry, None)
        if withdrawn is not None:
            raise CliRefusal(
                f"Error: sub-intent '{entry.get('slug')}' finished its review, but {withdrawn}, and it has no "
                f"readable checkpoint at {_child_checkpoint_path(context, entry)} to resume its review from, so it "
                f"can be neither merged as reviewed nor reviewed again. {_NOTHING_WRITTEN} Fetch its branches and "
                "restore that checkpoint, or start a fresh flow."
            )


# why: a withdrawn approval saved at its review is already being reviewed again, so only one that still stands is judged
def _merges_on_its_saved_approval(path: str, child: FlowContext) -> bool:
    stage = _approved_checkpoint_stage(path)
    return stage == FlowStage.COMPLETED or (stage is not None and approved_head_of(child) is not None)


# why: a loaded split merges a review-done sub-intent, and one whose own checkpoint holds an approval, without a review
# why: of this run, so its approval is judged here
def _review_uncounted_children_again(context: FlowContext) -> bool:
    payload = _decomposition_payload(context)
    reset: list[str] = []
    for entry, child in _unmerged_children(context):
        if child is None:
            continue
        path = _child_checkpoint_path(context, entry)
        if entry.get("status") != REVIEW_DONE and not _merges_on_its_saved_approval(path, child):
            if _review_uncounted_children_again(child):
                stage = load_checkpoint(path).current_stage
                save_checkpoint(child, path, in_flight_stage=None if stage == FlowStage.COMPLETED else stage)
            continue
        withdrawn = _child_approval_withdrawal(context, entry, child)
        if withdrawn is None:
            continue
        _withdraw_uncounted_approval(child, withdrawn)
        save_checkpoint(child, path, in_flight_stage=FlowStage.REVIEW)
        reset.append(str(entry.get("slug") or ""))
        context.log(
            f"Resumed split flow: sub-intent '{entry.get('slug')}' finished its review, but {withdrawn}; it is "
            "reviewed again before its merge."
        )
    if payload is not None:
        _reset_rereviewed(payload, reset)
    return bool(reset)
