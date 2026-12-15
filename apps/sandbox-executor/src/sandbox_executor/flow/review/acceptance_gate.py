from __future__ import annotations

import os
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass

from sandbox_executor.execution_notes_format import own_execution_notes_for_branch
from sandbox_executor.flow.context import FlowContext

SECTION_HEADER = re.compile(r"^#{1,6}\s+(.*)$")
UNCHECKED_ITEM = re.compile(r"^\s*[-*]\s+\[\s+\]\s+(.*)$")
CHECKED_ITEM = re.compile(r"^\s*[-*]\s+\[[xX]\]")
ACCEPTANCE_SECTION_WORDS = ("acceptance", "verification")
UNMET_CLAIM = re.compile(
    r"\b(?:not met|unmet|did not meet|not satisfied|fell short of|not the required|missed)\b",
    re.IGNORECASE,
)
_CRITERION_EVIDENCE = re.compile(
    r"\d+(?:\.\d+)?\s*(?:%|percent)\b|\b\d+\s+(?:failed|passed|criteria|criterion|of)\b|\btests?\b|\bselection\b",
    re.IGNORECASE,
)
_NEGATED_CLAIM = re.compile(r"\b(?:no|none|nothing|never|neither|nor)\b", re.IGNORECASE)
FAILED_COUNT = re.compile(
    r"\b[1-9]\d*\s+(?:\w+\s+)?failed\b|\bfailed\b\s*[:=]?\s*[1-9]\d*\b",
    re.IGNORECASE,
)
TEST_REQUIREMENT = re.compile(r"\btests?\b|\bselection\b", re.IGNORECASE)


@dataclass(frozen=True)
class AcceptanceGateResult:
    passed: bool
    blockers: tuple[str, ...] = ()
    checked_criteria: int = 0
    notes_path: str | None = None


def _acceptance_section_membership(notes_text: str) -> Iterator[tuple[str, bool]]:
    section_is_acceptance = False
    for line in notes_text.splitlines():
        header = SECTION_HEADER.match(line)
        if header:
            section_is_acceptance = any(word in header.group(1).lower() for word in ACCEPTANCE_SECTION_WORDS)
            continue
        yield line, section_is_acceptance


def _unchecked_item_blockers(notes_text: str) -> list[str]:
    blockers = []
    for line, in_acceptance_section in _acceptance_section_membership(notes_text):
        if in_acceptance_section and (unchecked := UNCHECKED_ITEM.match(line)):
            blockers.append(f"unchecked acceptance item: {unchecked.group(1).strip()}")
    return blockers


def _unmet_claim_blockers(notes_text: str) -> list[str]:
    blockers = []
    for line in notes_text.splitlines():
        claim = UNMET_CLAIM.search(line)
        if claim is None:
            continue
        # why: only measured-evidence lines can report an unmet criterion, not wording like "milestone was missed".
        if _NEGATED_CLAIM.search(line[: claim.start()]) or not _CRITERION_EVIDENCE.search(line):
            continue
        blockers.append(f"execution notes report an unmet acceptance criterion: {line.strip()}")
    return blockers


def _failing_test_count_blockers(notes_text: str) -> list[str]:
    return [
        f"execution notes report failing tests: {line.strip()}"
        for line in notes_text.splitlines()
        if FAILED_COUNT.search(line)
    ]


def _criteria_require_passing_tests(acceptance_criteria: Sequence[str]) -> bool:
    return any(TEST_REQUIREMENT.search(str(criterion)) for criterion in acceptance_criteria)


def _checked_item_count(notes_text: str) -> int:
    # why: only checked items inside acceptance sections are acceptance progress; counted elsewhere they overstate it
    return sum(
        1
        for line, in_acceptance_section in _acceptance_section_membership(notes_text)
        if in_acceptance_section and CHECKED_ITEM.match(line)
    )


def evaluate_acceptance_notes(
    acceptance_criteria: Sequence[str], notes_text: str, notes_path: str | None = None
) -> AcceptanceGateResult:
    if not acceptance_criteria:
        return AcceptanceGateResult(passed=True, notes_path=notes_path)
    blockers = [
        *_unchecked_item_blockers(notes_text),
        *_unmet_claim_blockers(notes_text),
    ]
    if _criteria_require_passing_tests(acceptance_criteria):
        blockers.extend(_failing_test_count_blockers(notes_text))
    return AcceptanceGateResult(
        passed=not blockers,
        blockers=tuple(dict.fromkeys(blockers)),
        checked_criteria=_checked_item_count(notes_text),
        notes_path=notes_path,
    )


def resolve_execution_notes_path(context: FlowContext, repo_dir: str) -> str | None:
    notes_rel = own_execution_notes_for_branch(context.execution_branch or "")
    if notes_rel is None:
        return None
    notes_path = os.path.join(repo_dir, notes_rel)
    return notes_path if os.path.isfile(notes_path) else None


def _read_notes_text(notes_path: str) -> str:
    try:
        with open(notes_path, encoding="utf-8") as handle:
            return handle.read()
    except OSError:
        return ""


def acceptance_gate_blockers(context: FlowContext, repo_dir: str) -> tuple[str, ...]:
    criteria = context.intent_data.get("acceptance_criteria") or []
    if not criteria:
        return ()
    notes_path = resolve_execution_notes_path(context, repo_dir)
    if notes_path is None:
        return ()
    return evaluate_acceptance_notes(criteria, _read_notes_text(notes_path), notes_path).blockers
