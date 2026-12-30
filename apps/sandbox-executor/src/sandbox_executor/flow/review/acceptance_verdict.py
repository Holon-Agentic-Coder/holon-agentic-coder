from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from pathlib import PurePosixPath
from typing import Any

from sandbox_executor.acceptance_contract import (
    MET,
    NOT_SHOWN_BY_DIFF,
    UNMET,
    AcceptanceReplyFailure,
    CriterionVerdict,
    criteria_verdicts,
    normalised_criterion,
)
from sandbox_executor.flow.criterion_evidence import (
    is_plain_repository_path,
    is_test_identifier,
    normalised_evidence_item,
)
from sandbox_executor.quota_park import read_quota_stop

OPEN_FOR_PERSON_REASON = "open for a person"
CI_DECIDED_NOT_GREEN_REASON = "ci_not_green"
EMPTY_EVIDENCE_REASON = "met verdict cited no evidence"
MISSING_EVIDENCE_REASON = "cited evidence does not exist at head"
MISSING_TEST_REASON = "named test does not exist at head"

_NON_CI_QUALIFIER_RE = re.compile(r"\b(?:live|manual|staging|production|deploy|deployed|deployment|smoke)\b")
_SUITE_KIND = r"(?:unit|integration|cli|flow)"
_CI_QUALIFIER_RE = re.compile(
    r"^(?:(?:all|both|of|the|every|each|full|complete|whole|entire|new|existing|affected|targeted|listed|relevant|touched"
    rf"|updated|changed|automated|required|pr|pull request|project|repository|repo|{_SUITE_KIND})\s+)*"
)
_EARLIER_JOINED_KIND_RE = re.compile(
    rf"\b{_SUITE_KIND}(?:\s*,\s*(?:and\s+)?|\s+and\s+)(?={_SUITE_KIND}\b)", re.IGNORECASE
)
_TEST_AGE = r"(?:new|existing|updated|changed|touched)"
_EARLIER_JOINED_AGE_RE = re.compile(
    rf"\b{_TEST_AGE}(?:\s*,\s*(?:and\s+)?|\s+and\s+)(?=(?:(?:all|the)\s+)?{_TEST_AGE}\b)", re.IGNORECASE
)
_CI_COMMAND = (
    r"(?:uv\s+run\s+task\s+(?:test(?:-stress|-integration)?|lint(?:-docs|-json|-yaml|-shell)?|check|typecheck(?:-ty)?)"
    r"|make\s+(?:test|lint(?:-docs|-json|-yaml|-shell)?|check)"
    r"|(?:uv\s+run\s+)?(?:ruff(?:\s+check|\s+lint|\s+format(?:\s+--check)?)?|ty\s+check|mypy)"
    r"|(?:npx\s+)?prettier(?:\s+(?:--)?check)?)"
)
_CI_NAMED_CHECK = (
    r"(?:(?:pytest|test|ci|lint|linting|type|docs|docs\s+lint|format|formatting)\s+(?:suites?|checks?|tasks?|jobs?|pipelines?|workflows?|runs?)"
    r"|ci\s+tests?|test/ci(?:\s+checks?)?"
    r"|tests?|suites?|ci|(?:docs\s+)?lint|linting|linters|typecheck|formatting|checks)"
)
_CI_PYTEST = r"(?:uv\s+run\s+)?pytest"
_PYTEST_OPTION_WITH_VALUE = r"-[kmnp]\s+(?:'[^']*'|\"[^\"]*\"|[a-z0-9_.:]+)"
_PYTEST_FLAG = r"-(?![kmnp]\s)[a-z0-9-]+(?:=[a-z0-9_./:-]+)?"
_PYTEST_FILE_PATH = r"(?=\S*(?:/|\.py(?:[\s:]|$)))[a-z0-9_.][a-z0-9_./-]*(?:::[a-z0-9_]+)*(?:\[[^\s\]]*\])?"
# why: a slash after the path must not start a new subject, or a long path is split again at each of its slashes
_IN_PATH = rf"in\s+{_PYTEST_FILE_PATH}(?=\s|$)"
_IN_PATH_RE = re.compile(rf"\bin\s+(?P<path>{_PYTEST_FILE_PATH})(?=\s|$)", re.IGNORECASE)
_CI_TESTS_IN_PATH = rf"(?:(?:(?:test|ci)\s+)?suites?|(?:ci\s+)?tests?)\s+{_IN_PATH}"
_CI_FIXED_UNIT = rf"(?:{_CI_COMMAND}|{_CI_NAMED_CHECK}|{_CI_TESTS_IN_PATH})"
_PYTEST_PATH = rf"(?:tests?(?=\s|$)|{_PYTEST_FILE_PATH})"
# why: each argument shape starts differently, so an argument parses only one way and a long near miss stays cheap
_PYTEST_ARGUMENT = rf"(?:{_PYTEST_OPTION_WITH_VALUE}|{_PYTEST_FLAG}|{_PYTEST_PATH})"
_PYTEST_ARGUMENTS_RE = re.compile(rf"\bpytest(?P<arguments>(?:\s+{_PYTEST_ARGUMENT})+)", re.IGNORECASE)
_PYTEST_ARGUMENT_RE = re.compile(
    rf"\s+(?:{_PYTEST_OPTION_WITH_VALUE}|{_PYTEST_FLAG}|tests?(?=\s|$)|(?P<path>{_PYTEST_FILE_PATH}))", re.IGNORECASE
)
# why: a path may hold a slash itself, so only a slash after white space ends the arguments of a joined command
_CI_PYTEST_BEFORE_SLASH = rf"{_CI_PYTEST}(?:(?:\s+{_PYTEST_ARGUMENT})+(?=\s))?"
_CI_UNIT_RE = re.compile(
    rf"(?:(?:{_CI_FIXED_UNIT}|{_CI_PYTEST_BEFORE_SLASH})\s*/\s*)*"
    rf"(?:{_CI_FIXED_UNIT}|{_CI_PYTEST}(?:\s+{_PYTEST_ARGUMENT})*(?:\s+suites?)?(?:\s+{_IN_PATH})?)"
)
_CI_TOOL = (
    rf"(?:(?:{_CI_COMMAND}|{_CI_PYTEST_BEFORE_SLASH})\s*/\s*)*"
    rf"(?:{_CI_COMMAND}|{_CI_PYTEST}(?:\s+{_PYTEST_ARGUMENT})*)"
)
_CI_TOOL_RE = re.compile(_CI_TOOL)
_TOOL_START = r"(?:uv run|npx|make|pytest|ruff|prettier|mypy)\b"
_QUOTED_TOOL_RE = re.compile(rf"(?P<quote>['\"])\s*(?P<tool>{_TOOL_START}.*?)(?P=quote)", re.IGNORECASE)
_BRACKETED_TOOL_RE = re.compile(rf"\(\s*(?:(?:via|with|under|using)\s+)?(?P<tool>{_TOOL_START}[^()]*)\)", re.IGNORECASE)
_COLON_BEFORE_TOOL_RE = re.compile(rf":\s+(?={_TOOL_START})", re.IGNORECASE)
_CI_CLAUSE_SEPARATOR_RE = re.compile(r"\s*(?:[,;]|\.(?=\s))\s*(?:and\s+)?|\s*&&\s*|\s+and\s+", re.IGNORECASE)
_BY_TOOL = rf"(?:via|with|under|using)\s+{_CI_TOOL}"
_FOR_NAMED_TESTS = (
    rf"(?:for|on)\s+(?:the\s+)?(?:(?:full|whole|new|existing|affected|targeted|listed|touched|changed|{_SUITE_KIND})\s+)*"
    r"(?:tests?|suites?|(?:test\s+)?files?)"
)
_PULL_REQUEST = r"(?:pr|pull\s+request)"
_CI_PASSES_TOOL_RE = re.compile(
    rf"\b(?P<ci_passes>ci\s+on\s+(?:the|this)\s+{_PULL_REQUEST}\s+pass(?:es)?)\s+(?={_TOOL_START})", re.IGNORECASE
)
_ON_JUDGED_HEAD = (
    rf"(?:(?:on|at|for)\s+(?:(?:the|this)\s+)?(?:(?:judged|final|latest|current|{_PULL_REQUEST})\s+)?"
    r"(?:head(?:\s+(?:commit|sha))*|commit)"
    rf"(?:\s+of\s+(?:the|this)\s+{_PULL_REQUEST})?"
    rf"|(?:on|in|for)\s+(?:the|this)\s+{_PULL_REQUEST}(?!\s+head\b))"
)
_CI_PASS_RE = re.compile(
    r"(?:^|\s+)(?:(?:all|both)\s+)?(?:(?:must|should|shall|will)\s+)?(?:still\s+)?(?:continues?\s+to\s+)?(?:"
    r"pass|passes|passing|(?:(?:has|have)\s+)?(?:passed|succeeded)|succeed|succeeds|succeeding"
    r"|(?:(?:is|are|be|stay|stays|remain|remains|keep|keeps)\s+)?(?:(?:all|both|fully)\s+)?(?:green|passing|clean)"
    rf")(?:\s+(?:cleanly|without\s+(?:any\s+)?(?:errors?|failures?|regressions?)"
    r"|with\s+(?:zero|no)\s+(?:errors?|failures?|regressions?)"
    rf"|(?P<tool>{_BY_TOOL})|{_IN_PATH}|{_FOR_NAMED_TESTS}|(?:in|on)\s+ci|{_ON_JUDGED_HEAD}))*$"
)
_TEST_KINDS = frozenset({"unit", "integration"})
_LEADING_DOT_SEGMENTS_RE = re.compile(r"^(?:\.*/)+")
_GLOB_WILDCARD_RE = re.compile(r"(\*\*/?|\*|\?)")
_GLOB_WILDCARD_PATTERNS = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}
_CI_RUN_RE = re.compile(rf"\s+(?:(?:are\s+)?run\s+)?{_BY_TOOL}$")
_SUBJECT_SCOPE_RE = re.compile(
    rf"\s+(?:(?:run\s+)?{_BY_TOOL}|(?:in|on)\s+ci|{_ON_JUDGED_HEAD}|of\s+(?:the|this)\s+{_PULL_REQUEST})$"
)


def _criterion_clauses(text: str) -> list[str]:
    single_spaced = " ".join(text.replace("`", " ").strip().rstrip(".").split())
    # why: a removed quote leaves a space, so a path never joins the slash or the full stop that follows it
    unquoted = " ".join(_QUOTED_TOOL_RE.sub(r" \g<tool> ", single_spaced).split())
    introduced = _COLON_BEFORE_TOOL_RE.sub(" via ", _BRACKETED_TOOL_RE.sub(r" via \g<tool> ", unquoted))
    with_tool_named = _CI_PASSES_TOOL_RE.sub(r"\g<ci_passes> via ", " ".join(introduced.split()))
    return _CI_CLAUSE_SEPARATOR_RE.split(with_tool_named)


def _names_ci_work(subject: str, *, shares_later_noun: bool) -> bool:
    return (shares_later_noun and subject in _TEST_KINDS) or _CI_UNIT_RE.fullmatch(subject) is not None


def is_ci_passing_criterion(text: str) -> bool:
    lowered = text.lower()
    if _NON_CI_QUALIFIER_RE.search(lowered) is not None:
        return False
    joined = _EARLIER_JOINED_AGE_RE.sub("", _EARLIER_JOINED_KIND_RE.sub("", lowered))
    asks_to_pass = awaits_predicate = lists_tools = False
    for clause in _criterion_clauses(joined):
        passes = _CI_PASS_RE.search(clause)
        predicate = passes or _CI_RUN_RE.search(clause)
        named = clause if predicate is None else clause[: predicate.start()]
        subject = _CI_QUALIFIER_RE.sub("", _SUBJECT_SCOPE_RE.sub("", named))
        repeats_predicate = passes is not None and not subject and asks_to_pass
        if not (repeats_predicate or _names_ci_work(subject, shares_later_noun=predicate is None)):
            return False
        if predicate is None:
            awaits_predicate = awaits_predicate or not (lists_tools and _CI_TOOL_RE.fullmatch(subject))
            continue
        asks_to_pass, awaits_predicate = asks_to_pass or passes is not None, False
        lists_tools = passes is None or passes["tool"] is not None
    return asks_to_pass and not awaits_predicate


def unmet_reason(judged_reason: str) -> str:
    # why: only the engine may call a criterion open for a person, so an unmet verdict worded that way is marked unmet
    return f"{UNMET}: {judged_reason}" if judged_reason.startswith(OPEN_FOR_PERSON_REASON) else judged_reason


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
    clean = _LEADING_DOT_SEGMENTS_RE.sub("", tok)
    if tok.endswith("/"):
        dir_base = clean.rstrip("/")
        if not dir_base:
            return False
        dir_prefix = f"{dir_base}/"
        return any(p.startswith(dir_prefix) or f"/{dir_prefix}" in p for p in changed_paths)
    return any(p == clean or p.endswith(f"/{clean}") for p in changed_paths)


def glob_matches_changed(glob: str, changed_paths: list[str]) -> bool:
    parts = _GLOB_WILDCARD_RE.split(_LEADING_DOT_SEGMENTS_RE.sub("", glob))
    whole_or_suffix = re.compile("(?:.*/)?" + "".join(_GLOB_WILDCARD_PATTERNS.get(p, re.escape(p)) for p in parts))
    return any(whole_or_suffix.fullmatch(path) for path in changed_paths)


def _named_test_paths(criterion: str) -> list[str]:
    clauses = _criterion_clauses(criterion)
    pytest_arguments = (
        argument
        for clause in clauses
        for command in _PYTEST_ARGUMENTS_RE.finditer(clause)
        for argument in _PYTEST_ARGUMENT_RE.finditer(command["arguments"])
    )
    scopes = (scope for clause in clauses for scope in _IN_PATH_RE.finditer(clause))
    return [path for named in (*pytest_arguments, *scopes) if (path := (named["path"] or "").rstrip(".")).strip("./")]


def missing_named_test(
    criterion: str,
    *,
    changed_paths: list[str],
    evidence_exists_at_head: Callable[[str], bool],
    tracked_paths_at_head: Callable[[], Iterable[str]],
) -> str | None:
    def known_paths() -> Iterator[str]:
        yield from changed_paths
        yield from tracked_paths_at_head()

    def exists(named: str) -> bool:
        path, separator, node = named.partition("::")
        # why: a command may run in a package directory, so a named path is matched below any parent directory
        below_any_parent = "/".join(("", *(part for part in PurePosixPath(path).parts if part != "..")))
        if not separator:
            return any(f"{below_any_parent}/" in f"/{known}/" for known in known_paths())
        files = (known for known in known_paths() if f"/{known}".endswith(below_any_parent))
        return evidence_exists_at_head(named) or any(evidence_exists_at_head(f"{file}::{node}") for file in files)

    return next((named for named in _named_test_paths(criterion) if not exists(named)), None)


def evidence_item_exists_at_head(
    item: str,
    *,
    changed_paths: Iterable[str] = (),
    deleted_or_renamed_paths: Iterable[str] = (),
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


def _is_already_named(item: str, named: str) -> bool:
    item_parts, named_parts = normalised_evidence_item(item).split("::"), normalised_evidence_item(named).split("::")
    # why: a node id names its file and its class too, while a test in a file named earlier is a narrower, new proof
    if named_parts[: len(item_parts)] == item_parts:
        return True
    # why: a bare test name is the tail of its own node id, so both spellings name one test
    shorter, longer = sorted((item_parts, named_parts), key=len)
    return longer[-len(shorter) :] == shorter


def repeats_earlier_met_report(
    text: str,
    cited: Iterable[str],
    earlier_met: Mapping[str, Iterable[str]],
    *,
    evidence_exists_at_head: Callable[[str], bool],
    bare_test_nodes: Callable[[str], Iterable[str]],
) -> bool:
    earlier_items = earlier_met.get(normalised_criterion(text))
    if earlier_items is None:
        return False
    # why: a bare test name hides its file and its class, so citing either of them later would look like new evidence
    named_earlier = [spelling for item in earlier_items for spelling in (item, *bare_test_nodes(item))]
    new_items = (item for item in cited if not any(_is_already_named(item, named) for named in named_earlier))
    return not any(evidence_exists_at_head(item) for item in new_items)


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


def judged_result(
    result: Any, criteria: Sequence[str], head_sha: str
) -> tuple[CriterionVerdict, ...] | AcceptanceReplyFailure:
    if not isinstance(result, dict):
        return AcceptanceReplyFailure("the acceptance check returned no result")
    if (status := result.get("status")) != "ok":
        cause = str(result.get("cause") or f"the acceptance check reported status {status!r}")
        if result.get("quota_stop") and read_quota_stop(cause) is None:
            cause = f"exited with code 1 (quota): {cause}"
        return AcceptanceReplyFailure(cause)
    if result.get("head_sha") != head_sha:
        return AcceptanceReplyFailure(f"the check judged head {result.get('head_sha')!r}, not {head_sha!r}")
    return criteria_verdicts(result.get("verdicts"), criteria)
