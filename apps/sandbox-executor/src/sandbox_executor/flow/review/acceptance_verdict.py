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

_CI_QUALIFIER_RE = re.compile(
    r"^(?:(?:all|the|existing|affected|targeted|unit|automated|required|pr|pull request|project|repository|repo)\s+)*"
)
_CI_FIXED_UNIT = (
    r"(?:"
    r"uv\s+run\s+task\s+(?:test|lint|lint-docs|check)"
    r"|ruff(?:\s+(?:check|format))?"
    r"|prettier(?:\s+check)?"
    r"|(?:test|ci|lint)\s+(?:suite|checks?|tasks?|pipeline|workflows?|runs?)"
    r"|test/ci(?:\s+checks?)?"
    r"|tests|ci|lint|linters|checks"
    r")"
)
_CI_PYTEST = r"(?:uv\s+run\s+)?pytest"
# why: pytest arguments end their unit, never start with '/' and never hold 'and', so a subject parses only one way
_CI_UNIT_RE = re.compile(
    rf"(?:(?:{_CI_FIXED_UNIT}|{_CI_PYTEST})\s*/\s*)*"
    rf"(?:{_CI_FIXED_UNIT}|{_CI_PYTEST}(?:\s+[a-z0-9_.-][a-z0-9_./-]*)*)"
)
_CI_UNIT_SEPARATOR_RE = re.compile(r"\s*,\s*(?:and\s+)?|\s+and\s+")
_CI_PREDICATE_TAIL_RE = re.compile(
    r"\s+(?:"
    r"(?:pass|passes|passing|passed|succeed|succeeds|succeeding|succeeded)(?:\s+(?:cleanly|without errors?))?"
    r"|(?:is|are|stay|stays|remain|remains)\s+(?:green|passing|clean|passing and green)"
    r")(?:\s+(?:in|on)\s+ci)?$"
)


def is_ci_passing_criterion(text: str) -> bool:
    plain = " ".join(text.replace("`", "").strip().rstrip(".").lower().split())
    tail = _CI_PREDICATE_TAIL_RE.search(plain)
    if tail is None:
        return False
    subject = _CI_QUALIFIER_RE.sub("", plain[: tail.start()])
    units = _CI_UNIT_SEPARATOR_RE.split(subject)
    return all(_CI_UNIT_RE.fullmatch(unit) for unit in units)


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


def decide_without_cited_evidence(criterion: str, verdict: CriterionVerdict, ci_green: bool) -> tuple[bool, str] | None:
    # why: a criterion asking only that tests or CI pass has no file to cite, so the CI result of the head decides it
    if verdict.verdict == NOT_SHOWN_BY_DIFF or (verdict.verdict == MET and is_ci_passing_criterion(criterion)):
        return decide_not_shown_verdict(criterion, verdict.reason, ci_green)
    return None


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
