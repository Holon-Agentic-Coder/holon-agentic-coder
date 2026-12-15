from __future__ import annotations

import re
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


def _reported_failure_counts(notes_text: str) -> tuple[int, ...]:
    counts: list[int] = []
    for match in _FAILURE_COUNT.finditer(notes_text):
        counts.extend(int(group) for group in match.groups() if group is not None)
    return tuple(counts)


def _reported_failure_blockers(criteria: Sequence[str], notes_text: str) -> list[str]:
    if not any(_TEST_CUE.search(criterion) for criterion in criteria):
        return []
    return [f"reported test failures: {count} failed" for count in _reported_failure_counts(notes_text) if count > 0]


def _checked_box_count(notes_text: str) -> int:
    return sum(1 for line in _acceptance_section_lines(notes_text) if _CHECKED_BOX.match(line))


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
    return AcceptanceGateResult(
        passed=not unique, blockers=unique, checked_criteria=_checked_box_count(notes_text), notes_path=None
    )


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
