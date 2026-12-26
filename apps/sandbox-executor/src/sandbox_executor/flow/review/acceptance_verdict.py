from __future__ import annotations

import re
from collections.abc import Callable, Iterable

from sandbox_executor.acceptance_contract import (
    MET,
    NOT_SHOWN_BY_DIFF,
    UNMET,
    CriterionVerdict,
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
MISSING_TEST_REASON = "named test does not exist at head"

_NON_CI_QUALIFIER_RE = re.compile(r"\b(?:live|manual|staging|production|deploy|deployed|deployment|smoke)\b")
_CI_QUALIFIER_RE = re.compile(
    r"^(?:(?:all|of|the|every|each|full|complete|whole|entire|existing|affected|targeted|listed|relevant|unit|automated"
    r"|required|pr|pull request|project|repository|repo)\s+)*"
)
_CI_COMMAND = (
    r"(?:uv\s+run\s+task\s+(?:test(?:-stress|-integration)?|lint(?:-docs|-json|-yaml|-shell)?|check|typecheck(?:-ty)?)"
    r"|(?:uv\s+run\s+)?(?:ruff(?:\s+check|\s+format(?:\s+--check)?)?|ty\s+check|mypy)"
    r"|(?:npx\s+)?prettier(?:\s+(?:--)?check)?)"
)
_CI_NAMED_CHECK = (
    r"(?:(?:pytest|test|ci|lint|linting|type|docs)\s+(?:suites?|checks?|tasks?|jobs?|pipelines?|workflows?|runs?)"
    r"|test/ci(?:\s+checks?)?"
    r"|tests?|suites?|ci|lint|linting|linters|typecheck|checks)"
)
_CI_FIXED_UNIT = rf"(?:{_CI_COMMAND}|{_CI_NAMED_CHECK})"
_CI_PYTEST = r"(?:uv\s+run\s+)?pytest"
_PYTEST_OPTION_WITH_VALUE = r"-[kmnp]\s+(?:'[^']*'|\"[^\"]*\"|[a-z0-9_.:]+)"
_PYTEST_FLAG = r"-(?![kmnp]\s)[a-z0-9-]+(?:=[a-z0-9_./:-]+)?"
_PYTEST_FILE_PATH = r"(?=\S*(?:/|\.py(?:[\s:]|$)))[a-z0-9_.][a-z0-9_./-]*(?:::[a-z0-9_]+)*(?:\[[^\s\]]*\])?"
_PYTEST_PATH = rf"(?:tests?(?=\s|$)|{_PYTEST_FILE_PATH})"
# why: each argument shape starts differently, so an argument parses only one way and a long near miss stays cheap
_PYTEST_ARGUMENT = rf"(?:{_PYTEST_OPTION_WITH_VALUE}|{_PYTEST_FLAG}|{_PYTEST_PATH})"
_PYTEST_ARGUMENTS_RE = re.compile(rf"\bpytest(?P<arguments>(?:\s+{_PYTEST_ARGUMENT})+)", re.IGNORECASE)
_PYTEST_ARGUMENT_RE = re.compile(
    rf"\s+(?:{_PYTEST_OPTION_WITH_VALUE}|{_PYTEST_FLAG}|tests?(?=\s|$)|(?P<path>{_PYTEST_FILE_PATH}))", re.IGNORECASE
)
_CI_UNIT_RE = re.compile(
    rf"(?:(?:{_CI_FIXED_UNIT}|{_CI_PYTEST})\s*/\s*)*"
    rf"(?:{_CI_FIXED_UNIT}|{_CI_PYTEST}(?:\s+{_PYTEST_ARGUMENT})*)"
)
_CI_TOOL = rf"(?:{_CI_COMMAND}|{_CI_PYTEST}(?:\s+{_PYTEST_ARGUMENT})*)"
_CI_TOOL_RE = re.compile(_CI_TOOL)
_QUOTED_TOOL_RE = re.compile(r"(?P<quote>['\"])(?P<tool>(?:uv run|npx|pytest|ruff|prettier|mypy)\b.*?)(?P=quote)")
_CI_CLAUSE_SEPARATOR_RE = re.compile(r"\s*(?:[,;]|\.(?=\s))\s*(?:and\s+)?|\s+and\s+")
_BY_TOOL = rf"(?:via|with|under|using)\s+{_CI_TOOL}"
_CI_PASS_RE = re.compile(
    r"(?:^|\s+)(?:(?:must|should|shall|will)\s+)?(?:still\s+)?(?:"
    r"pass|passes|passing|passed|succeed|succeeds|succeeding|succeeded"
    r"|(?:(?:is|are|be|stay|stays|remain|remains)\s+)?(?:green|passing|clean)"
    rf")(?:\s+(?:cleanly|without\s+(?:any\s+)?(?:errors?|failures?|regressions?)"
    r"|with\s+(?:zero|no)\s+(?:errors?|failures?|regressions?)"
    rf"|(?P<tool>{_BY_TOOL})|(?:in|on)\s+ci|on\s+the\s+(?:pr|pull\s+request)(?:\s+head)?))*$"
)
_CI_RUN_RE = re.compile(rf"\s+(?:(?:are\s+)?run\s+)?{_BY_TOOL}$")


def is_ci_passing_criterion(text: str) -> bool:
    plain = " ".join(text.replace("`", "").strip().rstrip(".").lower().split())
    if _NON_CI_QUALIFIER_RE.search(plain) is not None:
        return False
    asks_to_pass = awaits_predicate = lists_tools = False
    for clause in _CI_CLAUSE_SEPARATOR_RE.split(_QUOTED_TOOL_RE.sub(r"\g<tool>", plain)):
        passes = _CI_PASS_RE.search(clause)
        predicate = passes or _CI_RUN_RE.search(clause)
        subject = _CI_QUALIFIER_RE.sub("", clause if predicate is None else clause[: predicate.start()])
        repeats_predicate = passes is not None and not subject and asks_to_pass
        shares_later_noun = predicate is None and subject == "unit"
        if not (repeats_predicate or shares_later_noun or _CI_UNIT_RE.fullmatch(subject)):
            return False
        if predicate is None:
            awaits_predicate = awaits_predicate or not (lists_tools and _CI_TOOL_RE.fullmatch(subject))
            continue
        asks_to_pass, awaits_predicate = asks_to_pass or passes is not None, False
        lists_tools = passes is None or passes["tool"] is not None
    return asks_to_pass and not awaits_predicate


def decide_not_shown_verdict(criterion: str, reason: str, ci_green: bool) -> tuple[bool, str]:
    if is_ci_passing_criterion(criterion):
        return (True, MET) if ci_green else (False, CI_DECIDED_NOT_GREEN_REASON)
    detail = f"{OPEN_FOR_PERSON_REASON}: {reason}" if reason else OPEN_FOR_PERSON_REASON
    return False, detail


def decide_without_cited_evidence(criterion: str, verdict: CriterionVerdict, ci_green: bool) -> tuple[bool, str] | None:
    # why: a criterion asking only that tests or CI pass has no file to cite, so CI decides it whatever the judge says
    if verdict.verdict == NOT_SHOWN_BY_DIFF or is_ci_passing_criterion(criterion):
        return decide_not_shown_verdict(criterion, verdict.reason, ci_green)
    return None


def path_matches_changed(tok: str, changed_paths: list[str]) -> bool:
    clean = tok.lstrip("./")
    if tok.endswith("/"):
        dir_base = clean.rstrip("/")
        if not dir_base:
            return False
        dir_prefix = f"{dir_base}/"
        return any(p.startswith(dir_prefix) or f"/{dir_prefix}" in p for p in changed_paths)
    return any(p == clean or p.endswith(f"/{clean}") for p in changed_paths)


def _named_pytest_paths(criterion: str) -> list[str]:
    return [
        path
        for command in _PYTEST_ARGUMENTS_RE.finditer(criterion.replace("`", ""))
        for argument in _PYTEST_ARGUMENT_RE.finditer(command["arguments"])
        if (path := (argument["path"] or "").rstrip(".")).strip("./")
    ]


def missing_named_test(
    criterion: str,
    *,
    changed_paths: list[str],
    evidence_exists_at_head: Callable[[str], bool],
    path_exists_at_head: Callable[[str], bool],
) -> str | None:
    def exists(named: str) -> bool:
        path, separator, node = named.partition("::")
        if not separator:
            in_change = path_matches_changed(path, changed_paths) or path_matches_changed(f"{path}/", changed_paths)
            return in_change or path_exists_at_head(normalised_evidence_item(path))
        spelled_out = (f"{changed}::{node}" for changed in changed_paths if path_matches_changed(path, [changed]))
        return any(evidence_exists_at_head(item) for item in (named, *spelled_out))

    return next((named for named in _named_pytest_paths(criterion) if not exists(named)), None)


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
