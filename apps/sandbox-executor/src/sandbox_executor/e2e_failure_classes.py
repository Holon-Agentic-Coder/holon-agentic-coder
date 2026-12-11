from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.e2e_types import E2EMachineryError, E2EModelOutputError, FailureCategory
from sandbox_executor.flow.context import FlowStage, StageResult, StageStatus
from sandbox_executor.ledger import LedgerRewriteError
from sandbox_executor.local_llm import LocalLLMConfigError

_MACHINERY_ERROR_SNIPPETS: tuple[str, ...] = (
    "unhandled exception",
    "could not fetch",
    "host push of",
    "host fetch of",
    "could not check out",
    "without an active",
    "unique-id",
    "not valid json",
    "docker",
    "worktree",
    "refusing to reuse",
    "already exists on origin",
    "skip-push",
    "missing ticker",
    "ref too long",
    "slug too long",
    "exceeded its stage budget",
)

_MODEL_OUTPUT_ERROR_SNIPPETS: tuple[str, ...] = (
    "metrics validation failed",
    "empty or invalid plan file",
    "no planner agent produced",
    "over_budget",
    "exceeds the entropy budget",
    "touch_set_violation",
    "outside the plan's touch set",
    "empty_diff",
    "changed 0 path(s)",
    "carries no diff against",
    "produced no changes outside",
    "carries no executions.jsonl summary row",
    "executor agent recorded status 'failure'",
    "executor agent recorded status 'failed'",
    "agent exited with code",
    "model output",
)

_MODEL_OUTPUT_FAILURE_REASONS = frozenset({"empty_diff", "touch_set_violation", "over_budget"})
_NON_RETRYABLE_MACHINERY_ERRORS = (
    E2EMachineryError,
    LocalLLMConfigError,
    LedgerRewriteError,
    TypeError,
    AttributeError,
    KeyError,
    ValueError,
)
_REQUIRED_SUCCESS_STAGES = (FlowStage.INTENT.value, FlowStage.PLAN.value, FlowStage.EXECUTE.value)


def _matches_any(text: str, snippets: Sequence[str]) -> bool:
    lowered = text.lower()
    return any(snippet in lowered for snippet in snippets)


def _is_model_output_payload(payload: Mapping[str, Any]) -> bool:
    return bool(
        payload.get("over_budget")
        or payload.get("touch_set_violation")
        or payload.get("empty_diff")
        or payload.get("failure_reason") in _MODEL_OUTPUT_FAILURE_REASONS
    )


def _classify_stage_results(stage_results: Mapping[str, StageResult | dict[str, Any]]) -> FailureCategory | None:
    for raw in stage_results.values():
        payload: Mapping[str, Any]
        if isinstance(raw, StageResult):
            status, error_text, payload = raw.status.value, raw.error or "", raw.payload or {}
        elif isinstance(raw, Mapping):
            status = str(raw.get("status") or "")
            error_text = str(raw.get("error") or "")
            nested_payload = raw.get("payload")
            payload = nested_payload if isinstance(nested_payload, Mapping) else {}
        else:
            continue
        if status != StageStatus.FAILED.value and not error_text:
            continue
        if _is_model_output_payload(payload):
            return FailureCategory.MODEL_OUTPUT
        if _matches_any(error_text, _MACHINERY_ERROR_SNIPPETS):
            return FailureCategory.MACHINERY
        if _matches_any(error_text, _MODEL_OUTPUT_ERROR_SNIPPETS):
            return FailureCategory.MODEL_OUTPUT
        return FailureCategory.MACHINERY
    return None


def classify_attempt_failure(
    error: BaseException | None = None,
    stage_results: Mapping[str, StageResult | dict[str, Any]] | None = None,
) -> FailureCategory:
    if isinstance(error, E2EModelOutputError):
        return FailureCategory.MODEL_OUTPUT
    if isinstance(error, _NON_RETRYABLE_MACHINERY_ERRORS):
        return FailureCategory.MACHINERY
    if stage_results:
        from_stages = _classify_stage_results(stage_results)
        if from_stages is not None:
            return from_stages
    if error is not None:
        message = str(error)
        if _matches_any(message, _MACHINERY_ERROR_SNIPPETS):
            return FailureCategory.MACHINERY
        if _matches_any(message, _MODEL_OUTPUT_ERROR_SNIPPETS):
            return FailureCategory.MODEL_OUTPUT
    return FailureCategory.MACHINERY


def _check_stage_results_succeeded(stage_results: Mapping[str, Any]) -> None:
    for stage_name in _REQUIRED_SUCCESS_STAGES:
        if stage_name not in stage_results:
            continue
        raw = stage_results[stage_name]
        status = raw.status.value if isinstance(raw, StageResult) else str((raw or {}).get("status") or "")
        error = raw.error if isinstance(raw, StageResult) else str((raw or {}).get("error") or "")
        if status != StageStatus.SUCCESS.value:
            category = _classify_stage_results({stage_name: raw}) or FailureCategory.MACHINERY
            error_message = error or f"Stage '{stage_name}' did not succeed (status={status!r})."
            if category == FailureCategory.MODEL_OUTPUT:
                raise E2EModelOutputError(error_message)
            raise E2EMachineryError(error_message)
