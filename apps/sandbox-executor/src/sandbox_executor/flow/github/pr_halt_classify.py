from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from sandbox_executor.flow.context import FlowContext, FlowStage

_CODE_DEFECT_REASON = "no resourcing, scope, or design signal found; treat as a code, test, or review defect"


class HaltRootCause(StrEnum):
    RESOURCING = "resourcing"
    CODE_DEFECT = "code_defect"
    DESIGN_OR_SCOPE = "design_or_scope"


@dataclass(frozen=True)
class HaltClassification:
    root_cause: HaltRootCause
    auto_continuable: bool
    revert_to_draft: bool
    reason: str


# why: these phrases only occur in flow-internal verdicts or routing text, never in review prose.
_RESOURCING_SIGNALS: tuple[tuple[str, str], ...] = (
    (r"pending_ci", "pending CI verdict"),
    (r"wait budget ran out", "pending CI wait budget expired"),
    (r"ci budget", "pending CI budget expiry"),
    (r"still pending", "final-head CI still pending"),
    (r"capacity cancel", "pre-step capacity cancel"),
    (r"noise_cancelled", "cancelled-run noise class"),
    (r"noise_infra", "runner-failure noise class"),
)

# why: review prose can quote infra failures, so loose tokens count only against infrastructure evidence.
_LOOSE_RESOURCING_SIGNALS: tuple[tuple[str, str], ...] = (
    (r"out of memory", "runner out of memory"),
    (r"\boom\b", "runner OOM"),
    (r"exit(?: code)? 137", "runner exit 137"),
    (r"timed out", "transient runner timeout"),
    (r"\btimeout\b", "transient runner timeout"),
    (r"connection (?:reset|refused|aborted|closed)", "runner connection reset"),
    (r"runner queue", "runner queue delay"),
)

_INFRA_EVIDENCE_STAGES: tuple[str, ...] = (FlowStage.EXECUTE.value, FlowStage.CALIBRATE.value)

_SCOPE_SIGNALS: tuple[tuple[str, str], ...] = (
    (r"touch_set_violation", "touch set violation"),
    (r"touch set", "changed files outside the plan touch set"),
    (r"scope violation", "intent scope violation"),
    (r"\bdesign\b", "design or approach block"),
    (r"\bapproach\b", "design or approach block"),
)


def _ci_verdict_texts(payload: Any) -> list[str]:
    if not isinstance(payload, dict):
        return []
    verdict = payload.get("ci_verdict")
    if not isinstance(verdict, dict):
        return []
    return [str(verdict.get("report") or ""), str(verdict.get("verdict") or "")]


def _halt_evidence(context: FlowContext, cause_key: str, description: str) -> str:
    parts = [cause_key, description]
    for result in context.stage_results.values():
        parts.append(str(result.error or ""))
        parts.extend(_ci_verdict_texts(result.payload))
    return " ".join(parts).lower()


def _infrastructure_evidence(context: FlowContext, cause_key: str) -> str:
    parts = [cause_key]
    for stage in _INFRA_EVIDENCE_STAGES:
        result = context.stage_results.get(stage)
        if result is not None:
            parts.append(str(result.error or ""))
    for result in context.stage_results.values():
        parts.extend(_ci_verdict_texts(result.payload))
    return " ".join(parts).lower()


def _matching_signal(text: str, signals: tuple[tuple[str, str], ...]) -> str | None:
    for pattern, label in signals:
        if re.search(pattern, text):
            return label
    return None


def classify_halt_cause(context: FlowContext, cause_key: str, description: str) -> HaltClassification:
    evidence = _halt_evidence(context, cause_key, description)
    scope_signal = _matching_signal(evidence, _SCOPE_SIGNALS)
    if scope_signal is not None:
        return HaltClassification(
            HaltRootCause.DESIGN_OR_SCOPE, False, True, f"scope or design signal detected: {scope_signal}"
        )
    infrastructure_signal = _matching_signal(_infrastructure_evidence(context, cause_key), _LOOSE_RESOURCING_SIGNALS)
    resourcing_signal = infrastructure_signal or _matching_signal(evidence, _RESOURCING_SIGNALS)
    if resourcing_signal is not None:
        return HaltClassification(
            HaltRootCause.RESOURCING, True, False, f"resourcing signal detected: {resourcing_signal}"
        )
    return HaltClassification(HaltRootCause.CODE_DEFECT, False, True, _CODE_DEFECT_REASON)
