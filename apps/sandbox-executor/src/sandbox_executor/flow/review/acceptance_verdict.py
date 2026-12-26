from __future__ import annotations

import re
from collections.abc import Iterable

from sandbox_executor.acceptance_contract import (
    MET,
    NOT_SHOWN_BY_DIFF,
    UNMET,
    CriterionVerdict,
    not_shown_criteria,
)

OPEN_FOR_PERSON_REASON = "open for a person"
CI_DECIDED_NOT_GREEN_REASON = "ci_not_green"
_NON_CI_QUALIFIER_RE = re.compile(r"\b(?:live|manual|staging|production|deploy|deployed|deployment|smoke)\b")
_CI_PASSING_SUBJECT_RE = re.compile(
    r"\b(?:pytest|ci|lint|linters|ruff|tests)\b|\buv\s+run\s+(?:pytest|task\s+(?:test|lint|check))\b"
    r"|\btest/ci\b|\btest\s+suite\b|\blint\s+task\b"
)
_CI_PASSING_OUTCOME_RE = re.compile(
    r"\b(?:pass|passes|passing|passed|green|succeed|succeeds|succeeding|succeeded|clean)\b"
)


def is_ci_passing_criterion(text: str) -> bool:
    plain = text.replace("`", "").lower()
    if _NON_CI_QUALIFIER_RE.search(plain) is not None:
        return False
    return _CI_PASSING_SUBJECT_RE.search(plain) is not None and _CI_PASSING_OUTCOME_RE.search(plain) is not None


def open_for_person_criteria(verdicts: Iterable[CriterionVerdict]) -> tuple[tuple[str, str], ...]:
    return tuple(
        (criterion, reason)
        for criterion, reason in not_shown_criteria(verdicts)
        if not is_ci_passing_criterion(criterion)
    )


def decide_not_shown_verdict(criterion: str, reason: str, ci_green: bool) -> tuple[bool, str]:
    if is_ci_passing_criterion(criterion):
        return (True, MET) if ci_green else (False, CI_DECIDED_NOT_GREEN_REASON)
    detail = f"{OPEN_FOR_PERSON_REASON}: {reason}" if reason else OPEN_FOR_PERSON_REASON
    return False, detail


def summarise_verdict_counts(verdicts: Iterable[CriterionVerdict]) -> tuple[int, int, int]:
    met = unmet = not_shown = 0
    for verdict in verdicts:
        if verdict.verdict == MET:
            met += 1
        elif verdict.verdict == UNMET:
            unmet += 1
        elif verdict.verdict == NOT_SHOWN_BY_DIFF:
            not_shown += 1
    return met, unmet, not_shown
