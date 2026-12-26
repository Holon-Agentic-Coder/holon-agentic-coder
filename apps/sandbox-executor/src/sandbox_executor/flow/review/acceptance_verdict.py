from __future__ import annotations

import re
from collections.abc import Callable, Iterable

from sandbox_executor.acceptance_contract import (
    MET,
    NOT_SHOWN_BY_DIFF,
    UNMET,
    CriterionVerdict,
    not_shown_criteria,
)
from sandbox_executor.flow.criterion_evidence import (
    is_plain_repository_path,
    is_test_identifier,
    normalised_evidence_item,
)

OPEN_FOR_PERSON_REASON = "open for a person"
CI_DECIDED_NOT_GREEN_REASON = "ci_not_green"
EMPTY_EVIDENCE_REASON = "met verdict cited no evidence"
MISSING_EVIDENCE_REASON = "cited evidence does not exist at head"

_NON_CI_QUALIFIER_RE = re.compile(r"\b(?:live|manual|staging|production|deploy|deployed|deployment|smoke)\b")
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
_PYTEST_OPTION_WITH_VALUE = r"-[kmnp]\s+(?:'[^']*'|\"[^\"]*\"|[a-z0-9_.:]+)"
_PYTEST_FLAG = r"-(?![kmnp]\s)[a-z0-9-]+(?:=[a-z0-9_./:-]+)?"
_PYTEST_PATH = (
    r"(?:tests?(?=\s|$)"
    r"|(?=\S*(?:/|\.py(?:[\s:]|$)))[a-z0-9_.][a-z0-9_./-]*(?:::[a-z0-9_]+)*(?:\[[^\s\]]*\])?)"
)
# why: each argument shape starts differently, so an argument parses only one way and a long near miss stays cheap
_PYTEST_ARGUMENT = rf"(?:{_PYTEST_OPTION_WITH_VALUE}|{_PYTEST_FLAG}|{_PYTEST_PATH})"
_CI_UNIT_RE = re.compile(
    rf"(?:(?:{_CI_FIXED_UNIT}|{_CI_PYTEST})\s*/\s*)*"
    rf"(?:{_CI_FIXED_UNIT}|{_CI_PYTEST}(?:\s+{_PYTEST_ARGUMENT})*)"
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
    if tail is None or _NON_CI_QUALIFIER_RE.search(plain) is not None:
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


def evidence_item_exists_at_head(
    item: str,
    *,
    changed_paths: Iterable[str],
    deleted_or_renamed_paths: Iterable[str],
    file_exists_at_head: Callable[[str], bool],
    test_exists_at_head: Callable[[str], bool],
) -> bool:
    raw = item.strip()
    if not raw or "\n" in raw or "\r" in raw:
        return False
    plain = raw.removeprefix("./")
    if is_test_identifier(plain):
        return bool(test_exists_at_head(plain))
    path = normalised_evidence_item(raw)
    if not is_plain_repository_path(path):
        return False
    known_paths = {p.removeprefix("./") for p in (*changed_paths, *deleted_or_renamed_paths)}
    return path in known_paths or bool(file_exists_at_head(path))


def validate_met_evidence(
    verdict: CriterionVerdict,
    *,
    evidence_exists_at_head: Callable[[str], bool],
    path_exists_at_head: Callable[[str], bool],
) -> tuple[bool, str]:
    if not verdict.evidence:
        return False, EMPTY_EVIDENCE_REASON
    missing = next((item for item in verdict.evidence if not evidence_exists_at_head(item)), None)
    if missing is None:
        # why: a run-only path may be a directory that a command takes, while evidence must name a file or a test
        missing = next(
            (
                path
                for path in verdict.run_only_paths
                if not (evidence_exists_at_head(path) or path_exists_at_head(normalised_evidence_item(path)))
            ),
            None,
        )
    return (True, "") if missing is None else (False, f"{MISSING_EVIDENCE_REASON}: {missing}")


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
