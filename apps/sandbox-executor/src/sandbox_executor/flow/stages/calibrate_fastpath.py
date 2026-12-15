from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sandbox_executor.flow.context import FlowContext, StageStatus
from sandbox_executor.flow.stage5_ledger import _has_failure_or_recovery_rows

_RECOVERY_CONSENSUS_FLAGS = ("withdrawn", "pipeline_defect", "restarted")


@dataclass(frozen=True)
class _Stage5FastPathEligibility:
    eligible: bool
    reason: str


def _coerce_non_negative_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return 0


def _stage_payload(context: FlowContext, stage_name: str) -> dict[str, Any]:
    stage = context.stage_results.get(stage_name)
    return stage.payload if stage is not None and isinstance(stage.payload, dict) else {}


def _review_consensus(context: FlowContext) -> dict[str, Any]:
    consensus = _stage_payload(context, "review").get("consensus")
    return consensus if isinstance(consensus, dict) else {}


def _effective_review_iterations(context: FlowContext) -> int:
    review_payload = _stage_payload(context, "review")
    consensus = _review_consensus(context)
    candidates = (
        _coerce_non_negative_int(context.review_iterations_done),
        _coerce_non_negative_int(consensus.get("iterations")),
        _coerce_non_negative_int(review_payload.get("total_iterations")),
    )
    return max(candidates)


def _is_review_approved(context: FlowContext) -> bool:
    review = context.stage_results.get("review")
    if review is None or review.status != StageStatus.APPROVED:
        return False
    return _review_consensus(context).get("approved") is not False


def _is_mechanical_flow(context: FlowContext) -> bool:
    intent = context.intent_data if isinstance(context.intent_data, dict) else {}
    codemods = intent.get("codemods")
    if intent.get("mechanical") is True or (isinstance(codemods, list) and bool(codemods)):
        return True
    exec_payload = _stage_payload(context, "execute")
    return exec_payload.get("mechanical") is True or exec_payload.get("mode") == "codemod"


def _has_recovery_signals(context: FlowContext) -> bool:
    intent = context.intent_data if isinstance(context.intent_data, dict) else {}
    if context.replan_attempts > 0 or bool(context.carried_review_findings) or bool(intent.get("replan_feedback")):
        return True
    execute = context.stage_results.get("execute")
    if execute is not None and execute.status != StageStatus.SUCCESS:
        return True
    consensus = _review_consensus(context)
    return any(bool(consensus.get(flag)) for flag in _RECOVERY_CONSENSUS_FLAGS)


def _clean_review_eligibility(context: FlowContext, ledger_path: str | None) -> _Stage5FastPathEligibility:
    if _has_recovery_signals(context):
        return _Stage5FastPathEligibility(False, "recovery_signals_present")
    if (
        ledger_path
        and context.execution_branch
        and _has_failure_or_recovery_rows(ledger_path, str(context.execution_branch))
    ):
        return _Stage5FastPathEligibility(False, "ledger_failure_or_recovery_rows")
    if _is_review_approved(context) and _effective_review_iterations(context) == 1:
        return _Stage5FastPathEligibility(True, "clean_single_iteration")
    return _Stage5FastPathEligibility(False, "multi_iteration_or_unverified_review")


def _stage5_fastpath_eligibility(
    context: FlowContext,
    verdict: str | None,
    ledger_path: str | None = None,
) -> _Stage5FastPathEligibility:
    intent = context.intent_data if isinstance(context.intent_data, dict) else {}
    if intent.get("kb_extract") is True:
        return _Stage5FastPathEligibility(False, "explicit_kb_extract")
    if verdict != "success":
        return _Stage5FastPathEligibility(False, "non_success_verdict")
    if _is_mechanical_flow(context):
        return _Stage5FastPathEligibility(True, "mechanical_flow")
    return _clean_review_eligibility(context, ledger_path)


def _fastpath_stage_payload(outcome: Any) -> dict[str, Any]:
    return {
        "calibration_fast_path": bool(getattr(outcome, "fast_path", False)),
        "calibration_fast_path_reason": str(getattr(outcome, "fast_path_reason", "")),
    }


def _log_calibration_complete(context: FlowContext, calibrated_head: str | None) -> None:
    if context.calibrated_branch:
        covering = f" covering execution head {calibrated_head[:12]}" if calibrated_head else ""
        msg = f"Stage 5 completed: Calibration analysis generated on branch '{context.calibrated_branch}'{covering}."
        context.log(msg)
    else:
        context.log("Stage 5 completed: Calibration analysis generated in working tree (uncommitted).")
