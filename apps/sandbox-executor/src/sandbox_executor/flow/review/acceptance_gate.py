from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from sandbox_executor.execution_notes_format import own_execution_notes_for_branch
from sandbox_executor.flow.context import FlowContext

_SECTION_HEADING = re.compile(r"^\s*#{1,6}\s+(?=\S)(?=.*\b(?:acceptance|verification)\b)", re.IGNORECASE)
_UNCHECKED_BOX = re.compile(r"^\s*[-*]\s+\[\s\]\s*(.*)$")
_CHECKED_BOX = re.compile(r"^\s*[-*]\s+\[[xX]\]")


@dataclass(frozen=True)
class AcceptanceGateResult:
    passed: bool
    blockers: tuple[str, ...]
    checked_criteria: int
    notes_path: str | None


def _acceptance_criteria_of(context: FlowContext) -> list[str]:
    criteria = (context.intent_data or {}).get("acceptance_criteria")
    return [str(item).strip() for item in criteria if str(item).strip()] if isinstance(criteria, list) else []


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


def _acceptance_section_lines(notes_text: str) -> Iterator[tuple[int, str]]:
    inside = False
    for number, line in enumerate(notes_text.splitlines(), start=1):
        if line.lstrip().startswith("#"):
            inside = bool(_SECTION_HEADING.match(line))
        if inside:
            yield number, line


def evaluate_acceptance_notes(
    acceptance_criteria: Sequence[str], notes_text: str, notes_path: str | None = None
) -> AcceptanceGateResult:
    if not any(str(text).strip() for text in acceptance_criteria):
        return AcceptanceGateResult(passed=True, blockers=(), checked_criteria=0, notes_path=notes_path)
    blockers: list[str] = []
    checked = 0
    for number, line in _acceptance_section_lines(notes_text):
        checked += bool(_CHECKED_BOX.match(line))
        if item := _UNCHECKED_BOX.match(line):
            text = item.group(1).strip() or "unnamed item"
            location = f"{notes_path}:{number}: " if notes_path else ""
            blockers.append(f"{location}unchecked acceptance checklist item: {text}")
    return AcceptanceGateResult(not blockers, tuple(blockers), checked, notes_path)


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
    return evaluate_acceptance_notes(criteria, notes_text, notes_rel).blockers
