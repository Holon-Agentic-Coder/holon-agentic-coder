from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from sandbox_executor.provider_limits import limit_scope_in_text
from sandbox_executor.quota_park import PARKED_QUOTA, PAYLOAD_KEY, read_quota_stop

ROW_STAGE_EXECUTION = "execution"
ROW_STAGE_REVIEW = "review"
ROW_STAGE_CALIBRATE = "calibrate"
ROW_STAGE_OTHER = "other"

_STAGE_BY_ID_PREFIX: tuple[tuple[str, str], ...] = (
    ("REV-", ROW_STAGE_REVIEW),
    ("CAL-", ROW_STAGE_CALIBRATE),
    ("E-", ROW_STAGE_EXECUTION),
)
_KNOWN_STAGES = frozenset({ROW_STAGE_EXECUTION, ROW_STAGE_REVIEW, ROW_STAGE_CALIBRATE})

# why: harness phrases only; a bare failed, error or timed out is the delivery's own failure.
INFRASTRUCTURE_FAILURE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"container dispatch (?:exited|failed)", re.IGNORECASE),
    re.compile(r"\b(?:harness|turn) time(?:d)?[ -]?out", re.IGNORECASE),
    re.compile(r"\bbudget of [\d.]+ ?s exceeded", re.IGNORECASE),
)
_ENGINE_LIMIT_CAUSE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bStage\s+\S+\s+parked_quota:", re.IGNORECASE),
    re.compile(r"\bUsage limit:[^\n]{0,120}\bis\s+(?:still\s+)?out of quota on stage\b", re.IGNORECASE),
    re.compile(
        r"\bPR create failed for '[^']+'[^\n]{0,200}(?:GraphQL:\s*API rate limit|API rate limit already exceeded)\b",
        re.IGNORECASE,
    ),
)
_RESOLVER_OUTPUT_TAIL_RE = re.compile(
    r"\bResolver agent exited with code -?\d+(?: \(resolver exit code -?\d+\))?;\s*"
    r"output tail:\s*(?P<tail>.+?)(?:;\s*not approved:|$)",
    re.IGNORECASE | re.DOTALL,
)
_HISTORICAL_QUOTA_TAIL_RE = re.compile(r"\b(?:individual|third-party)\s+quota\s+reached\b", re.IGNORECASE)
_FAILURE_TEXT_FIELDS: tuple[str, ...] = ("summary", "error", "failure_reason")
_LIMIT_WAIT_KEY = "limit_wait"
_LIMIT_WAIT_STATUSES = frozenset({"waiting", "beyond_window", "no_reset_time", "repeated_reset"})
_QUOTA_FAILURE_REASONS = frozenset({PARKED_QUOTA, "quota_exhausted"})


def row_stage(record: dict[str, Any], execution_id: str = "") -> str:
    explicit = str(record.get("stage") or "").strip().lower()
    if explicit:
        return explicit if explicit in _KNOWN_STAGES else ROW_STAGE_OTHER
    row_id = str(record.get("execution_id") or "")
    if not row_id or (execution_id and row_id == execution_id):
        return ROW_STAGE_EXECUTION
    return next((stage for prefix, stage in _STAGE_BY_ID_PREFIX if row_id.startswith(prefix)), ROW_STAGE_OTHER)


def is_execution_row(record: dict[str, Any], execution_id: str = "") -> bool:
    return row_stage(record, execution_id) == ROW_STAGE_EXECUTION


def _has_limit_marker(mapping: Mapping[str, Any]) -> bool:
    quota_park = mapping.get(PAYLOAD_KEY)
    if isinstance(quota_park, Mapping) and quota_park.get("status") == PARKED_QUOTA:
        return True
    limit_wait = mapping.get(_LIMIT_WAIT_KEY)
    return isinstance(limit_wait, Mapping) and limit_wait.get("status") in _LIMIT_WAIT_STATUSES


def _has_structured_limit_stop(record: Mapping[str, Any]) -> bool:
    if str(record.get("status") or "").strip().lower() == PARKED_QUOTA:
        return True
    if str(record.get("failure_reason") or "").strip().lower() in _QUOTA_FAILURE_REASONS:
        return True
    if _has_limit_marker(record):
        return True
    payload = record.get("payload")
    return isinstance(payload, Mapping) and _has_limit_marker(payload)


def _has_resolver_limit_tail(text: str) -> bool:
    for match in _RESOLVER_OUTPUT_TAIL_RE.finditer(text):
        tail = match.group("tail")
        if limit_scope_in_text(tail) is not None or _HISTORICAL_QUOTA_TAIL_RE.search(tail) is not None:
            return True
    return False


def is_infrastructure_failure(record: dict[str, Any]) -> bool:
    if _has_structured_limit_stop(record):
        return True
    if any(read_quota_stop(record.get(field)) is not None for field in _FAILURE_TEXT_FIELDS):
        return True
    text = " ".join(str(record.get(field) or "") for field in _FAILURE_TEXT_FIELDS)
    if _has_resolver_limit_tail(text):
        return True
    if any(pattern.search(text) for pattern in _ENGINE_LIMIT_CAUSE_PATTERNS):
        return True
    return any(pattern.search(text) for pattern in INFRASTRUCTURE_FAILURE_PATTERNS)
