from __future__ import annotations

import re
from typing import Any

from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult
from sandbox_executor.flow.dispatch import _stage_failure
from sandbox_executor.flow.stages import empty_diff_outcome, touch_set_guard

MISSING_STATED_OUTCOME = "missing_stated_outcome"
_EXECUTION_RECORD_SURFACE = "execution record"
_PR_DESCRIPTION_SURFACE = "PR description"

_OUTCOME_ALIASES: dict[str, tuple[str, ...]] = {
    "confirmed cause": ("confirmed cause", "root cause"),
    "reproducing seed": ("reproducing seed",),
}

_CLAUSE_BREAK_RE = re.compile(r"[\n.!?;]")
_NEGATION_RE = re.compile(
    r"\b(?:not|no|without|never|ignore|ignoring|ignored)\b(?:\s+[\w'-]+){0,4}\s*$",
    re.IGNORECASE,
)
_HEADING_RE = re.compile(r"^\s*#{1,6}\s+(.*)$")
_LIST_MARKER_RE = re.compile(r"^\s*[-*+]\s+")
_INLINE_SEPARATOR_RE = re.compile(r"^(?:[:=\-\u2013\u2014]|\b(?:is|was)\b)\s*", re.IGNORECASE)
_EDGE_STRIP_CHARS = " \t\r\n*_`'\"[]()<>.,;:!?"
_PLACEHOLDER_VALUES = frozenset({"", "tbd", "todo", "n/a", "na", "none", "null", "unknown", "-", "?", "pending"})


def _alias_pattern(aliases: tuple[str, ...]) -> re.Pattern[str]:
    parts = [r"\b" + r"\s+".join(re.escape(word) for word in alias.split()) + r"\b" for alias in aliases]
    return re.compile("|".join(parts), re.IGNORECASE)


_OUTCOME_PATTERNS: dict[str, re.Pattern[str]] = {
    outcome: _alias_pattern(aliases) for outcome, aliases in _OUTCOME_ALIASES.items()
}


def _is_negated(text: str, start: int) -> bool:
    prefix = text[:start]
    breaks = list(_CLAUSE_BREAK_RE.finditer(prefix))
    clause = prefix[breaks[-1].end() :] if breaks else prefix
    return _NEGATION_RE.search(clause) is not None


def requested_outcomes(goal: str) -> tuple[str, ...]:
    if not goal:
        return ()
    found: list[str] = []
    for outcome, pattern in _OUTCOME_PATTERNS.items():
        if any(not _is_negated(goal, match.start()) for match in pattern.finditer(goal)):
            found.append(outcome)
    return tuple(found)


def _is_substantive_value(raw: str) -> bool:
    without_bullet = _LIST_MARKER_RE.sub("", raw)
    cleaned = without_bullet.strip(_EDGE_STRIP_CHARS).casefold()
    if not cleaned or cleaned in _PLACEHOLDER_VALUES:
        return False
    return any(char.isalnum() for char in cleaned)


def _extract_inline_value(line: str, end_pos: int) -> str:
    tail = line[end_pos:].lstrip(" \t*_`'\"")
    sep_match = _INLINE_SEPARATOR_RE.match(tail)
    if sep_match is None:
        return ""
    return tail[sep_match.end() :].lstrip(" \t*_`'\"")


def _line_has_inline_outcome(line: str, pattern: re.Pattern[str]) -> bool:
    return any(
        not _is_negated(line, match.start()) and _is_substantive_value(_extract_inline_value(line, match.end()))
        for match in pattern.finditer(line)
    )


def _table_row_has_outcome(line: str, pattern: re.Pattern[str]) -> bool:
    cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
    if len(cells) < 2:
        return False
    for index, cell in enumerate(cells[:-1]):
        if pattern.search(cell) and _is_substantive_value(cells[index + 1]):
            return True
    return False


def _section_has_substantive_body(lines: list[str], start_index: int, pattern: re.Pattern[str]) -> bool:
    for follow in lines[start_index + 1 :]:
        stripped = follow.strip()
        if not stripped:
            continue
        if _HEADING_RE.match(stripped):
            break
        if stripped.startswith("|") and stripped.endswith("|"):
            if _table_row_has_outcome(stripped, pattern):
                return True
            continue
        if pattern.search(stripped):
            if _line_has_inline_outcome(stripped, pattern):
                return True
            continue
        if _is_substantive_value(stripped):
            return True
    return False


def outcome_present(text: str, outcome: str) -> bool:
    if not text or not text.strip():
        return False
    pattern = _OUTCOME_PATTERNS.get(outcome) or _alias_pattern((outcome,))
    lines = text.splitlines()
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        heading_match = _HEADING_RE.match(stripped)
        if heading_match:
            heading_text = heading_match.group(1)
            if pattern.search(heading_text) and (
                _line_has_inline_outcome(heading_text, pattern) or _section_has_substantive_body(lines, index, pattern)
            ):
                return True
            continue
        if stripped.startswith("|") and stripped.endswith("|"):
            if _table_row_has_outcome(stripped, pattern):
                return True
            continue
        if _line_has_inline_outcome(stripped, pattern):
            return True
    return False


def missing_stated_outcomes(goal: str, execution_record: str | None, pr_description: str) -> dict[str, list[str]]:
    outcomes = requested_outcomes(goal)
    if not outcomes:
        return {}
    record_text = execution_record if isinstance(execution_record, str) else ""
    missing: dict[str, list[str]] = {}
    for outcome in outcomes:
        surfaces: list[str] = []
        if not outcome_present(record_text, outcome):
            surfaces.append(_EXECUTION_RECORD_SURFACE)
        if not outcome_present(pr_description, outcome):
            surfaces.append(_PR_DESCRIPTION_SURFACE)
        if surfaces:
            missing[outcome] = sorted(surfaces)
    return missing


def _pr_description_text(summary_row: dict[str, Any]) -> str:
    raw = summary_row.get("pr_description")
    if isinstance(raw, str) and raw.strip():
        return raw
    return str(summary_row.get("summary") or "")


def _format_missing_details(missing: dict[str, list[str]]) -> str:
    return "; ".join(f"'{outcome}' missing from {', '.join(surfaces)}" for outcome, surfaces in missing.items())


def intent_outcome_failure(
    context: FlowContext,
    start_time: str,
    exec_branch: str,
    summary_row: dict[str, Any] | None,
    base_payload: dict[str, Any],
) -> StageResult | None:
    goal = str((context.intent_data or {}).get("goal") or "")
    if not requested_outcomes(goal) or summary_row is None:
        return None
    if str(summary_row.get("status") or base_payload.get("status") or "") != "success":
        return None
    exec_id = str(base_payload.get("execution_id") or "")
    record = empty_diff_outcome._committed_execution_record(context, exec_branch, exec_id)
    pr_description = _pr_description_text(summary_row)
    missing = missing_stated_outcomes(goal, record, pr_description)
    if not missing:
        return None
    details = _format_missing_details(missing)
    summary = f"missing stated outcome(s) requested by the intent: {details}"
    message = f"Execute stage failed: {summary}; sending work back to the executor before review starts."
    payload = touch_set_guard._record_refusal(context, summary_row, base_payload, MISSING_STATED_OUTCOME, summary)
    payload["missing_stated_outcomes"] = missing
    payload["retry_executor"] = True
    return _stage_failure(context, FlowStage.EXECUTE, start_time, message, **payload)
