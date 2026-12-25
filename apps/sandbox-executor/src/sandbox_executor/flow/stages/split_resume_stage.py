from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sandbox_executor.flow.child_progress import _PARENT_AMENDMENT_KEY, MERGED, PROGRESS_KEY
from sandbox_executor.flow.context import FlowContext, FlowStage, StageStatus
from sandbox_executor.flow.github.ci_reverify import approved_head_of
from sandbox_executor.flow.review.approval_fingerprint import _adds_amendment_row, _own_amendment_branches
from sandbox_executor.flow.stages.split_amendment import _SPLIT_AMENDMENT_KEY, _decomposition_payload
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


def _execution_head(context: FlowContext) -> str | None:
    ref = f"refs/remotes/origin/{context.execution_branch}"
    proc = run_git(["rev-parse", "--verify", "-q", ref], cwd=context.target_worktree or ".", check=False)
    head = str(proc.stdout or "").strip() if proc.returncode == 0 else ""
    return head or None


def _amendment_newer_than_approval(context: FlowContext) -> bool:
    approved = approved_head_of(context)
    if context.intent_amended or not approved or not context.execution_branch:
        return True
    head = _execution_head(context)
    # why: a head that cannot be read cannot show that the approval saw the amendment row, so it is reviewed again
    return head is None or (
        head != approved
        and _adds_amendment_row(context.target_worktree or ".", approved, head, _own_amendment_branches(context))
    )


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
    context.log(
        f"Amended split flow: the resume starts at stage '{stage}' (asked: '{asked or 'none'}'): {reason}; the plan "
        "is never written again."
    )
    return stage
