from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sandbox_executor.flow.admission import format_blocker_provenance, format_refusal
from sandbox_executor.flow.admission_decision import AdmissionDecision, decide_admission
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.touch_set import TouchSet


def _refusal_message(qualified: str, decision: AdmissionDecision) -> str:
    header = f"Error: --issue {qualified} cannot start: {format_refusal(decision)}"
    return "\n".join([header, *format_blocker_provenance(decision)])


def overlap_refusal(qualified: str, intent: Mapping[str, Any], target_worktree: str | None) -> str | None:
    scope = intent.get("scope")
    if not scope:
        return None
    touch_set = TouchSet.from_row(scope)
    if touch_set is None:
        return None
    # why: token_reduce=False keeps the read-only overlap check from resolving the proxy choice, as admission_check does
    # why: FlowContext defaults target_worktree to the repository root, so None becomes '.' rather than a type error
    context = FlowContext(
        target_worktree=target_worktree or ".", intent_data=dict(intent), dry_run=True, token_reduce=False
    )
    decision = decide_admission(context, None, None, own=touch_set)
    if decision.admitted:
        return None
    return _refusal_message(qualified, decision)
