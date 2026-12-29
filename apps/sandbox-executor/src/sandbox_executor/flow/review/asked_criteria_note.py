from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

from sandbox_executor.acceptance_contract import normalised_criterion
from sandbox_executor.flow.criterion_evidence import AskedIssueState
from sandbox_executor.flow.review.split_acceptance import SPLIT_PART_KEY, evaluated_asked_record, met_note

_UNASKED_CRITERIA_KEY = "unasked_criteria"
_RESULT_PREFIX = "[Review Loop] Acceptance check: "


def _counted_record(
    record: dict[str, Any], issue_state: AskedIssueState, head_sha: str, unmet: Iterable[tuple[str, str]]
) -> dict[str, Any]:
    evaluated = evaluated_asked_record(record, issue_state, head_sha, unmet)
    if issue_state.split_part:
        # why: a part is not judged against the whole card, so a list an earlier evaluation left is not its own
        return {key: value for key, value in evaluated.items() if key != _UNASKED_CRITERIA_KEY}
    unasked = [[str(box["text"]), str(box["reason"])] for box in issue_state.unasked]
    return {**evaluated, _UNASKED_CRITERIA_KEY: unasked}


def _recorded_unasked(record: dict[str, Any] | None) -> list[tuple[str, str]] | None:
    listed = (record or {}).get(_UNASKED_CRITERIA_KEY)
    if not isinstance(listed, list):
        return None
    named_with_reason = [
        (str(entry[0]), str(entry[1]))
        for entry in listed
        if isinstance(entry, (list, tuple)) and len(entry) == 2 and all(isinstance(part, str) for part in entry)
    ]
    return named_with_reason if len(named_with_reason) == len(listed) else None


def _asked_of_total(record: dict[str, Any] | None) -> str:
    unasked = _recorded_unasked(record)
    # why: a record saved before the count existed does not know what was left out, so it is given no count
    if record is None or unasked is None:
        return ""
    recorded_criteria = record.get("criteria")
    asked = {normalised_criterion(str(text)) for text in recorded_criteria or ()}
    counted = f" Asked {len(asked)} of {len(asked) + len(unasked)} criteria of the linked issue"
    if not unasked:
        return f"{counted}."
    named = "; ".join(f"{criterion} ({reason})" for criterion, reason in unasked)
    return f"{counted}; not asked: {named}."


def _met_line(record: dict[str, Any] | None, head_sha: str | None) -> str:
    asked_of_total = _asked_of_total(record)
    if record is None or record.get(SPLIT_PART_KEY) or not asked_of_total:
        return met_note(record, head_sha)
    if not record.get("criteria"):
        return f"{_RESULT_PREFIX}no criterion was asked at {head_sha}, so none was judged.{asked_of_total}"
    return f"{met_note(record, head_sha)}{asked_of_total}"


def _unmet_line(unmet_words: str, record: dict[str, Any] | None) -> str:
    return f"{_RESULT_PREFIX}{unmet_words}.{_asked_of_total(record)}"


def _result_line(record: dict[str, Any] | None, unmet: Sequence[tuple[str, str]], head_sha: str | None) -> str:
    if not unmet:
        return _met_line(record, head_sha)
    named = "; ".join(f"{criterion} ({reason})" for criterion, reason in unmet)
    return _unmet_line(f"{len(unmet)} acceptance criteria unmet: {named}", record)
