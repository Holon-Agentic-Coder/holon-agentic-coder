from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.review_report import FindingRow

UNATTRIBUTED_BLOCKER = "none"
PARKED_STATUSES = frozenset({"blocked", "exhausted"})

MAX_IDS_NAMED = 5
MAX_EXCERPTS_QUOTED = 3
MAX_EXCERPT_CHARS = 600
FIX_ADVICE = "Fix the code so the failing tests pass; do not weaken, skip or delete them."
BLOCKED_ADVICE = (
    "Report this failure as blocked with the evidence above; do not mask it in code by weakening, skipping or "
    "deleting the tests."
)


def _blocked_summary_note(evidence: Mapping[str, Any]) -> str:
    blocked = evidence.get("blocked_evidence")
    if not blocked:
        return ""
    blocked_on = str(evidence.get("blocked_on") or "").strip()
    blocker_suffix = f" (blocked_on: {blocked_on})" if blocked_on else ""
    return f" Blocked, not fixable in code: {str(blocked)[:MAX_EXCERPT_CHARS]}{blocker_suffix}."


def _format_failure_excerpts(evidence: Mapping[str, Any]) -> str:
    excerpts = [
        f"`{test_id}`: {str(text)[:MAX_EXCERPT_CHARS]}"
        for test_id, text in list((evidence.get("excerpts") or {}).items())[:MAX_EXCERPTS_QUOTED]
    ]
    return " | ".join(excerpts) or "none captured"


def local_test_failure_finding(
    iteration: int, ci_status: Mapping[str, Any], failed_names: Sequence[str] = ()
) -> FindingRow | None:
    evidence = ci_status.get("test_failure")
    if not isinstance(evidence, Mapping) or not evidence.get("failing_ids"):
        return None
    ids = [str(test_id) for test_id in evidence["failing_ids"]]
    more = f" (+{len(ids) - MAX_IDS_NAMED} more)" if len(ids) > MAX_IDS_NAMED else ""
    checks = [name for name in failed_names if name != "local_tests"]
    also = f" Failed CI checks: {', '.join(checks)}." if checks else ""
    blocked_note = _blocked_summary_note(evidence)
    advice = BLOCKED_ADVICE if blocked_note else FIX_ADVICE
    return FindingRow(
        id=f"FIND-CI-{iteration:03d}",
        severity="important",
        path="",
        line=None,
        reviewers=(),
        summary=f"Local tests failed in iteration {iteration} ({evidence.get('classification') or 'unclassified'}): "
        f"{', '.join(ids[:MAX_IDS_NAMED])}{more}.{also}{blocked_note}",
        recommendation=f"{advice} Failure excerpts: {_format_failure_excerpts(evidence)}",
    )


def _is_parked_evidence(evidence: Mapping[str, Any], embedded: Any, status: str) -> bool:
    return (
        isinstance(embedded, Mapping)
        or status in PARKED_STATUSES
        or bool(evidence.get("blocked_on"))
        or bool(evidence.get("blocked_evidence"))
    )


def _parked_field(
    source: Mapping[str, Any], evidence: Mapping[str, Any], key: str, fallback_key: str | None = None
) -> Any:
    primary = source.get(key)
    if primary:
        return primary
    return evidence.get(fallback_key or key)


def _parked_blocker(source: Mapping[str, Any], evidence: Mapping[str, Any]) -> str:
    raw_blocker = _parked_field(source, evidence, "blocked_on")
    cleaned = str(raw_blocker).strip() if raw_blocker else ""
    return cleaned or UNATTRIBUTED_BLOCKER


def _normalise_parked_rows(source: Mapping[str, Any], evidence: Mapping[str, Any]) -> list[Any]:
    raw_rows = source.get("rows") if source.get("rows") is not None else evidence.get("rows")
    return [dict(row) if isinstance(row, Mapping) else row for row in (raw_rows or ())]


def parked_record_from_ci_status(
    ci_status: Mapping[str, Any], *, checkpoint_path: str | None = None
) -> dict[str, Any] | None:
    evidence = ci_status.get("test_failure")
    if not isinstance(evidence, Mapping):
        return None
    embedded = evidence.get("parked_record")
    source: Mapping[str, Any] = embedded if isinstance(embedded, Mapping) else evidence
    status = str(_parked_field(source, evidence, "status") or "")
    if not _is_parked_evidence(evidence, embedded, status):
        return None
    resolved_checkpoint = checkpoint_path or _parked_field(source, evidence, "checkpoint_path")
    failing_ids = _parked_field(source, evidence, "failing_ids") or ()
    return {
        "blocked_on": _parked_blocker(source, evidence),
        "status": status or "blocked",
        "classification": _parked_field(source, evidence, "classification"),
        "failing_ids": [str(test_id) for test_id in failing_ids],
        "signature": str(_parked_field(source, evidence, "signature") or ""),
        "evidence": str(_parked_field(source, evidence, "evidence", "blocked_evidence") or ""),
        "rows": _normalise_parked_rows(source, evidence),
        "checkpoint_path": str(resolved_checkpoint) if resolved_checkpoint else None,
        "blocked_reason": _parked_field(source, evidence, "blocked_reason"),
        "final_tier": _parked_field(source, evidence, "final_tier"),
    }
