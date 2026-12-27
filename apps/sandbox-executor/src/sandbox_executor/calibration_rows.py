from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from sandbox_executor.provider_limits import limit_scope_of_probe, strip_quoted_spans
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
# why: these are matched with quoted spans blanked, so the quoted branch name of the PR create form is not there.
_ENGINE_LIMIT_CAUSE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bStage\s+\S+\s+parked_quota:", re.IGNORECASE),
    re.compile(r"\bUsage limit:[^\n]{0,120}\bis\s+(?:still\s+)?out of quota on stage\b", re.IGNORECASE),
    re.compile(
        r"\bAccount limit:\s+\S+\s+/\s+\S+\s+is stopped by a limit that covers the whole account\b", re.IGNORECASE
    ),
    re.compile(r"\bModel limit:\s+\S+\s+/\s+\S+\s+is out of quota\s+\(", re.IGNORECASE),
    re.compile(
        # why: gh may print a notice above its error, and the engine closes the cause with its own verdict lists.
        r"\bPR create failed for\s*:(?:(?!;\s*(?:not approved|final verdicts):)[\s\S]){0,400}?"
        r"(?:GraphQL:\s*API rate limit|API rate limit (?:already )?exceeded|secondary rate limit"
        r"|(?:HTTP(?:/[\d.]+)?|status(?: code)?)[\s:=]*429)\b",
        re.IGNORECASE,
    ),
)
_RESOLVER_OUTPUT_TAIL_RE = re.compile(
    r"\bResolver agent exited with code -?\d+(?: \(resolver exit code -?\d+\))?;\s*output tail:", re.IGNORECASE
)
# why: the engine closes a resolver tail with its own verdict lists, so the text behind them is not resolver output.
_RESOLVER_TAIL_END_RE = re.compile(r";\s*(?:not approved|final verdicts):", re.IGNORECASE)
_HISTORICAL_QUOTA_LINE_RE = re.compile(
    r"\s*(?:error:\s*)?(?:individual|third-party)\s+quota\s+reached\b", re.IGNORECASE
)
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


def _resolver_tail_states_limit(tail: str) -> bool:
    lines = [line for line in tail.splitlines() if line.strip()]
    if not lines:
        return False
    return limit_scope_of_probe(None, tail) is not None or _HISTORICAL_QUOTA_LINE_RE.match(lines[-1]) is not None


def _has_resolver_limit_tail(text: str, unquoted: str) -> bool:
    for marker in _RESOLVER_OUTPUT_TAIL_RE.finditer(unquoted):
        tail_end = _RESOLVER_TAIL_END_RE.search(text, marker.end())
        tail = text[marker.end() : tail_end.start() if tail_end else len(text)]
        if _resolver_tail_states_limit(tail):
            return True
    return False


def _is_engine_failure_text(text: str) -> bool:
    if read_quota_stop(text) is not None:
        return True
    unquoted = strip_quoted_spans(text, keep_length=True)
    if _has_resolver_limit_tail(text, unquoted):
        return True
    if any(pattern.search(unquoted) for pattern in _ENGINE_LIMIT_CAUSE_PATTERNS):
        return True
    return any(pattern.search(text) for pattern in INFRASTRUCTURE_FAILURE_PATTERNS)


def is_infrastructure_failure(record: dict[str, Any]) -> bool:
    if _has_structured_limit_stop(record):
        return True
    return any(_is_engine_failure_text(str(record.get(field) or "")) for field in _FAILURE_TEXT_FIELDS)
