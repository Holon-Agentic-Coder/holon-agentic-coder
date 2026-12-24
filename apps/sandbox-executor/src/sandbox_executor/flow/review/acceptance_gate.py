from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from sandbox_executor.execution_notes_format import own_execution_notes_for_branch
from sandbox_executor.flow.context import FlowContext

_SECTION_HEADING = re.compile(r"^\s*#{1,6}\s+(?=\S)(?=.*\b(?:acceptance|verification)\b)", re.IGNORECASE)
_UNCHECKED_BOX = re.compile(r"^\s*[-*]\s+\[\s\]\s*(.*)$")
_CHECKED_BOX = re.compile(r"^\s*[-*]\s+\[[xX]\]")
_UNMET_PHRASING = re.compile(
    r"\b(?:not met|unmet|missed|failed|did not meet|fell short of|not the required)\b", re.IGNORECASE
)
_CRITERION_CUE = re.compile(r"\b(?:acceptance|criteri\w*|require\w*|threshold|coverage|selection)\b", re.IGNORECASE)
# why: notes report failing tests as "9 failed", "12 tests failed" or "Tests failed: 5"; all three must count.
_FAILURE_COUNT = re.compile(r"\b(?:(\d+)\s+(?:tests?\s+)?failed\b|(?:tests?\s+)?failed:\s*(\d+)\b)", re.IGNORECASE)
_TEST_CUE = re.compile(r"\b(?:tests?|unit|selection|pass(?:es|ed)?)\b", re.IGNORECASE)
_RUN_COUNT_PATTERN = (
    r"\b(?:(\d+)\s+(?:tests?\s+)?(passed|failed|skipped|deselected|errors?|xfailed|warnings?)\b"
    r"|(?:tests?\s+)?failed:\s*(\d+)\b)"
)
_RUN_COUNT = re.compile(_RUN_COUNT_PATTERN, re.IGNORECASE)
_RUN_RESULT = re.compile(rf"{_RUN_COUNT_PATTERN}(?:\s*(?:,|\band\b)\s*{_RUN_COUNT_PATTERN})*", re.IGNORECASE)
_COMPLETE_SUITE_MARKER = re.compile(
    r"uv run task test(?![\w-])|`uv run pytest`|\b(?:complete|full)(?: test)? suite\b", re.IGNORECASE
)
_LIST_ITEM_START = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")


@dataclass(frozen=True)
class AcceptanceGateResult:
    passed: bool
    blockers: tuple[str, ...]
    checked_criteria: int
    notes_path: str | None


def _acceptance_criteria_of(context: FlowContext) -> list[str]:
    criteria = (context.intent_data or {}).get("acceptance_criteria")
    if not isinstance(criteria, list):
        return []
    return [str(item).strip() for item in criteria if str(item).strip()]


def resolve_execution_notes_path(context: FlowContext, repo_dir: str) -> str | None:
    branch = (context.execution_branch or "").strip()
    notes_rel = own_execution_notes_for_branch(branch) if branch else None
    if notes_rel is None:
        return None
    try:
        exists = (Path(repo_dir) / notes_rel).is_file()
    except OSError:
        # why: review fails open on unreadable paths so a notes IO error can never crash Stage 4.
        return None
    return notes_rel if exists else None


def _acceptance_section_lines(notes_text: str) -> list[str]:
    lines: list[str] = []
    inside = False
    for line in notes_text.splitlines():
        if line.lstrip().startswith("#"):
            inside = bool(_SECTION_HEADING.match(line))
        if inside:
            lines.append(line)
    return lines


def _line_reports_unmet(line: str) -> bool:
    # why: bare "N failed" counts belong to the test-criterion-gated form, so the phrasing scan ignores them
    without_failure_counts = _FAILURE_COUNT.sub("", line)
    return bool(_UNMET_PHRASING.search(without_failure_counts)) and bool(_CRITERION_CUE.search(line))


def _unchecked_box_blockers(notes_text: str) -> list[str]:
    blockers: list[str] = []
    for line in _acceptance_section_lines(notes_text):
        item = _UNCHECKED_BOX.match(line)
        if item:
            blockers.append(f"unchecked acceptance checklist item: {item.group(1).strip() or 'unnamed item'}")
    return blockers


def _unmet_phrasing_blockers(notes_text: str) -> list[str]:
    return [
        f"acceptance evidence of an unmet criterion: {line.strip()}"
        for line in notes_text.splitlines()
        if _line_reports_unmet(line)
    ]


@dataclass(frozen=True)
class _RunResult:
    complete_suite: bool
    failed: int
    passing: bool


def _note_blocks(notes_text: str) -> list[str]:
    blocks: list[list[str]] = []
    open_block: list[str] | None = None
    for line in notes_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            open_block = None
        elif stripped.startswith("|"):
            blocks.append([line])
            open_block = None
        elif _LIST_ITEM_START.match(line) or open_block is None:
            open_block = [line]
            blocks.append(open_block)
        else:
            open_block.append(line)
    return ["\n".join(block) for block in blocks]


def _run_result_of(group_text: str, complete_suite: bool) -> _RunResult:
    totals: Counter[str] = Counter()
    for count in _RUN_COUNT.finditer(group_text):
        number, kind = (count.group(3), "failed") if count.group(3) else (count.group(1), count.group(2).lower())
        totals[kind.removesuffix("s")] += int(number)
    reports_outcome = "passed" in totals or "failed" in totals
    passing = reports_outcome and totals["failed"] == 0 and totals["error"] == 0
    return _RunResult(complete_suite=complete_suite, failed=totals["failed"], passing=passing)


def _run_results(notes_text: str) -> list[_RunResult]:
    results: list[_RunResult] = []
    for block in _note_blocks(notes_text):
        complete_suite = bool(_COMPLETE_SUITE_MARKER.search(block))
        results.extend(_run_result_of(group.group(0), complete_suite) for group in _RUN_RESULT.finditer(block))
    return results


def _still_failing_counts(results: Sequence[_RunResult]) -> list[int]:
    latest_failure = {False: 0, True: 0}
    # why: notes list runs in the order they ran, so the last result of a scope is its latest run.
    for result in results:
        if result.failed > 0:
            latest_failure[result.complete_suite] = result.failed
        elif result.passing and result.complete_suite:
            latest_failure = {False: 0, True: 0}
        elif result.passing:
            latest_failure[False] = 0
    return [count for count in (latest_failure[False], latest_failure[True]) if count > 0]


def _reported_failure_blockers(criteria: Sequence[str], notes_text: str) -> list[str]:
    if not any(_TEST_CUE.search(criterion) for criterion in criteria):
        return []
    return [f"reported test failures: {count} failed" for count in _still_failing_counts(_run_results(notes_text))]


def evaluate_acceptance_notes(acceptance_criteria: Sequence[str], notes_text: str) -> AcceptanceGateResult:
    criteria = [str(text).strip() for text in acceptance_criteria if str(text).strip()]
    if not criteria:
        return AcceptanceGateResult(passed=True, blockers=(), checked_criteria=0, notes_path=None)
    blockers = [
        *_unchecked_box_blockers(notes_text),
        *_unmet_phrasing_blockers(notes_text),
        *_reported_failure_blockers(criteria, notes_text),
    ]
    unique = tuple(dict.fromkeys(blockers))
    checked = sum(1 for line in _acceptance_section_lines(notes_text) if _CHECKED_BOX.match(line))
    return AcceptanceGateResult(passed=not unique, blockers=unique, checked_criteria=checked, notes_path=None)


def acceptance_gate_blockers(context: FlowContext, repo_dir: str) -> tuple[str, ...]:
    criteria = _acceptance_criteria_of(context)
    notes_rel = resolve_execution_notes_path(context, repo_dir)
    if not criteria or notes_rel is None:
        return ()
    try:
        notes_text = (Path(repo_dir) / notes_rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        # why: notes that cannot be read are treated as not yet written, keeping review fail-open.
        return ()
    return evaluate_acceptance_notes(criteria, notes_text).blockers
