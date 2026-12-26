from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from sandbox_executor.acceptance_contract import (
    ACCEPTANCE_RECORD_KEY,
    AcceptanceReplyFailure,
    criteria_verdicts,
    unmet_criteria,
)
from sandbox_executor.flow.context import FlowContext, FlowStage
from sandbox_executor.flow.review.acceptance_check import review_consensus
from sandbox_executor.redaction import redact_agent_secrets

_CODE_DEFECT_REASON = "no resourcing, scope, or design signal found; treat as a code, test, or review defect"
_ACCEPTANCE_CAUSE_KEYS = frozenset({"acceptance-unmet", "acceptance-check-failed", "acceptance-unverified"})
_UNMET_CLAUSE_RE = re.compile(r"acceptance criteri(?:on|a) unmet:.*", re.IGNORECASE | re.DOTALL)


class HaltRootCause(StrEnum):
    RESOURCING = "resourcing"
    CODE_DEFECT = "code_defect"
    DESIGN_OR_SCOPE = "design_or_scope"


@dataclass(frozen=True)
class HoldCause:
    cause_key: str
    description: str
    reason: str
    unmet_criteria: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class HaltClassification:
    root_cause: HaltRootCause
    auto_continuable: bool
    revert_to_draft: bool
    reason: str


_RESOURCING_SIGNALS: tuple[tuple[str, str], ...] = (
    (r"pending_ci", "pending CI verdict"),
    (r"wait budget ran out", "pending CI wait budget expired"),
    (r"ci budget", "pending CI budget expiry"),
    (r"still pending", "final-head CI still pending"),
    (r"capacity cancel", "pre-step capacity cancel"),
    (r"noise_cancelled", "cancelled-run noise class"),
    (r"noise_infra", "runner-failure noise class"),
)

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


def last_record_unmet_criteria(context: FlowContext) -> tuple[tuple[str, str], ...]:
    record = review_consensus(context).get(ACCEPTANCE_RECORD_KEY)
    if not isinstance(record, dict):
        return ()
    criteria = record.get("criteria")
    verdicts = criteria_verdicts(record.get("verdicts"), criteria if isinstance(criteria, list) else [])
    return () if isinstance(verdicts, AcceptanceReplyFailure) else tuple(unmet_criteria(verdicts))


def format_on_hold_body(
    description: str,
    reason: str,
    unmet: Sequence[tuple[str, str]],
    max_chars: int,
) -> str:
    header = (
        "**On Hold (Holon Flow Halted)**\n\n"
        f"This PR was reverted to draft because `holon flow` {reason}.\n\n"
        "- **Cause:** "
    )
    unmet_block = ""
    if unmet:
        lines = [
            f"  - {redact_agent_secrets(criterion)}: {redact_agent_secrets(detail)}" for criterion, detail in unmet
        ]
        unmet_block = "\n\n- **Unmet acceptance criteria:**\n" + "\n".join(lines)
    safe_description = redact_agent_secrets(description)
    # why: all unmet criteria must remain intact in the PR comment before any other text is cut for length
    available = max_chars - len(header) - len(unmet_block)
    if len(safe_description) > available:
        safe_description = f"{safe_description[: available - 3]}..." if available >= 4 else ""
    return f"{header}{safe_description}{unmet_block}"


def _ci_verdict_texts(payload: Any) -> list[str]:
    if not isinstance(payload, dict):
        return []
    verdict = payload.get("ci_verdict")
    if not isinstance(verdict, dict):
        return []
    return [str(verdict.get("report") or ""), str(verdict.get("verdict") or "")]


def _structured_halt_kind(context: FlowContext, cause_key: str) -> HaltRootCause | None:
    if cause_key in _ACCEPTANCE_CAUSE_KEYS:
        return HaltRootCause.CODE_DEFECT
    consensus = review_consensus(context)
    raw_kind = consensus.get("halt_kind")
    if not isinstance(raw_kind, str):
        for result in context.stage_results.values():
            if isinstance(result.payload, dict) and isinstance(result.payload.get("halt_kind"), str):
                raw_kind = result.payload["halt_kind"]
                break
    if isinstance(raw_kind, str):
        try:
            return HaltRootCause(raw_kind)
        except ValueError:
            return None
    if consensus.get("status") == "pending_ci" or consensus.get("ensemble_verdict") == "PENDING_CI":
        return HaltRootCause.RESOURCING
    return None


def _infrastructure_evidence(context: FlowContext, cause_key: str) -> str:
    parts = [cause_key]
    for stage in _INFRA_EVIDENCE_STAGES:
        result = context.stage_results.get(stage)
        if result is not None:
            parts.append(str(result.error or ""))
    for result in context.stage_results.values():
        parts.extend(_ci_verdict_texts(result.payload))
    return " ".join(parts).lower()


def _scope_evidence(context: FlowContext, cause_key: str) -> str:
    parts = [cause_key]
    for result in context.stage_results.values():
        # why: criterion wording embedded in a halt error must never steer halt classification
        parts.append(_UNMET_CLAUSE_RE.sub("", str(result.error or "")))
    return " ".join(parts).lower()


def _matching_signal(text: str, signals: tuple[tuple[str, str], ...]) -> str | None:
    for pattern, label in signals:
        if re.search(pattern, text):
            return label
    return None


def _classification_for(root_cause: HaltRootCause, reason: str) -> HaltClassification:
    is_resourcing = root_cause is HaltRootCause.RESOURCING
    return HaltClassification(root_cause, is_resourcing, not is_resourcing, reason)


def classify_halt_cause(context: FlowContext, cause_key: str, _description: str) -> HaltClassification:
    structured = _structured_halt_kind(context, cause_key)
    if structured is not None:
        return _classification_for(structured, f"structured halt kind: {structured.value}")
    scope_signal = _matching_signal(_scope_evidence(context, cause_key), _SCOPE_SIGNALS)
    if scope_signal is not None:
        return _classification_for(HaltRootCause.DESIGN_OR_SCOPE, f"scope or design signal detected: {scope_signal}")
    infra = _infrastructure_evidence(context, cause_key)
    resourcing_signal = _matching_signal(infra, _LOOSE_RESOURCING_SIGNALS) or _matching_signal(
        infra, _RESOURCING_SIGNALS
    )
    if resourcing_signal is not None:
        return _classification_for(HaltRootCause.RESOURCING, f"resourcing signal detected: {resourcing_signal}")
    return _classification_for(HaltRootCause.CODE_DEFECT, _CODE_DEFECT_REASON)
