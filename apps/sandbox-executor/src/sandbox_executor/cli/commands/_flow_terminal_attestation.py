from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from typing import Any

from sandbox_executor.cli.commands._flow_terminal_evidence import UNVERIFIED_REASONS, normalised_criterion
from sandbox_executor.cli.commands._flow_terminal_pr_section import CHECKBOX_RE, acceptance_summary

RESOLUTION_MARKER_PREFIX = "<!-- holon-acceptance-sync:"
_RESOLUTION_MARKER_RE = re.compile(rf"{re.escape(RESOLUTION_MARKER_PREFIX)}pr-([1-9]\d*) -->")
_MET_ROW_RE = re.compile(r"^- met: (.+)$", re.MULTILINE)
_NEGATION_RE = re.compile(r"\b(?:not met|unmet|not checked)\b", re.IGNORECASE)
_PARAGRAPH_BREAK_RE = re.compile(r"\n[ \t]*\n")
_PULL_REQUEST_CITATION_RE = re.compile(
    r"https?://[^\s)\]>\"'`]+/pull/[1-9]\d*\b|\b(?:PR|pull request) #[1-9]\d*\b", re.IGNORECASE
)
_HEAD_SHA_RE = re.compile(
    r"\b(?:head|at)\s+`?(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}(?![0-9a-z])", re.IGNORECASE
)


def resolution_marker(pr_number: str) -> str:
    return f"{RESOLUTION_MARKER_PREFIX}pr-{pr_number} -->"


def is_engine_comment(body: str) -> bool:
    return RESOLUTION_MARKER_PREFIX in body


def resolution_row(box: dict[str, Any]) -> str:
    if box["met"]:
        return f"- met: {box['text']}"
    status = "not checked" if box["reason"] in UNVERIFIED_REASONS else "unmet"
    return f"- {status}: {box['text']} ({box['reason']})"


def resolution_heading(evaluated: list[dict[str, Any]]) -> str:
    if not evaluated:
        return acceptance_summary(evaluated)
    return "All acceptance criteria met" if all(b["met"] for b in evaluated) else "Acceptance criteria partially met"


def _cites_pull_request_and_head_sha(comment: str) -> bool:
    return _HEAD_SHA_RE.search(comment) is not None and _PULL_REQUEST_CITATION_RE.search(comment) is not None


def _quotes_without_negation(paragraph: str, criterion: str) -> bool:
    # why: a checklist comment must not attest its own ticked items
    prose_lines = (line for line in paragraph.split("\n") if not CHECKBOX_RE.match(line))
    quoting_paragraph = normalised_criterion("\n".join(prose_lines))
    if criterion not in quoting_paragraph:
        return False
    return _NEGATION_RE.search(quoting_paragraph.replace(criterion, " ")) is None


def _is_attested_by_comment(criterion: str, comment: str) -> bool:
    if not _cites_pull_request_and_head_sha(comment):
        return False
    return any(_quotes_without_negation(paragraph, criterion) for paragraph in _PARAGRAPH_BREAK_RE.split(comment))


def _met_rows_of_merged_pull_requests(
    engine_comments: Iterable[str],
    current_pr_number: str,
    ticked_criteria: set[str],
    pull_request_is_merged: Callable[[str], bool],
) -> set[str]:
    merged_by_number: dict[str, bool] = {}
    attested: set[str] = set()
    for body in engine_comments:
        marker = _RESOLUTION_MARKER_RE.search(body)
        if marker is None or marker.group(1) == str(current_pr_number):
            continue
        met_rows = {normalised_criterion(row) for row in _MET_ROW_RE.findall(body)} & ticked_criteria
        number = marker.group(1)
        if met_rows and number not in merged_by_number:
            merged_by_number[number] = pull_request_is_merged(number)
        if met_rows and merged_by_number[number]:
            attested |= met_rows
    return attested


def attested_criteria(
    ticked_texts: Iterable[str],
    comment_bodies: Iterable[str],
    current_pr_number: str,
    pull_request_is_merged: Callable[[str], bool],
) -> frozenset[str]:
    ticked_criteria = {criterion for text in ticked_texts if (criterion := normalised_criterion(text))}
    bodies = list(comment_bodies)
    engine_comments = [body for body in bodies if is_engine_comment(body)]
    attested = {
        criterion
        for criterion in ticked_criteria
        for body in bodies
        if not is_engine_comment(body) and _is_attested_by_comment(criterion, body)
    }
    pending = ticked_criteria - attested
    if pending and engine_comments:
        attested |= _met_rows_of_merged_pull_requests(
            engine_comments, current_pr_number, pending, pull_request_is_merged
        )
    return frozenset(attested)
