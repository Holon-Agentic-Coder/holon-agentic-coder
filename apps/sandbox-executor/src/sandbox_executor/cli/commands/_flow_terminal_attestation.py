from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from typing import Any

from sandbox_executor.cli.commands._flow_terminal_evidence import ATTESTED_REASON, UNVERIFIED_REASONS
from sandbox_executor.cli.commands._flow_terminal_pr_section import ATTESTED_ROW_NOTE, acceptance_summary
from sandbox_executor.flow.issue_criteria import RESOLUTION_MARKER_PREFIX, is_engine_comment, normalised_criterion

_RESOLUTION_MARKER_RE = re.compile(rf"{re.escape(RESOLUTION_MARKER_PREFIX)}pr-([1-9]\d*) -->")
_MET_ROW_RE = re.compile(r"^- met: (?P<criterion>.+?)(?: \(evidence: (?P<evidence>.+)\))?$", re.MULTILINE)
_EVIDENCE_SEPARATOR = ", "
UNTICKED_WITHOUT_NEW_EVIDENCE_REASON = "unticked after an earlier met report and no new evidence was cited"
_HELD_ROW_RE = re.compile(
    rf"^- unmet: (?P<criterion>.+?) \({re.escape(UNTICKED_WITHOUT_NEW_EVIDENCE_REASON)}"
    r"(?:; evidence: (?P<evidence>.+))?\)$",
    re.MULTILINE,
)
_PARAGRAPH_BREAK_RE = re.compile(r"\n[ \t]*\n")
_CLOSED_MET_LINE_RE = re.compile(
    r"\s*Met: (?P<criterion>.+?) \(PR (?:#?[1-9]\d*|https://\S+/pull/[1-9]\d*) at head (?=[a-f]*\d)[0-9a-f]{7,40}\)\s*"
)


def resolution_marker(pr_number: str) -> str:
    return f"{RESOLUTION_MARKER_PREFIX}pr-{pr_number} -->"


def resolution_row(box: dict[str, Any]) -> str:
    if box["reason"] == UNTICKED_WITHOUT_NEW_EVIDENCE_REASON and box.get("held_evidence"):
        held_evidence = _EVIDENCE_SEPARATOR.join(box["held_evidence"])
        return f"- unmet: {box['text']} ({box['reason']}; evidence: {held_evidence})"
    if box["reason"] == ATTESTED_REASON:
        return f"- attested: {box['text']} ({ATTESTED_ROW_NOTE})"
    if box["met"] and box.get("evidence"):
        return f"- met: {box['text']} (evidence: {_EVIDENCE_SEPARATOR.join(box['evidence'])})"
    if box["met"]:
        return f"- met: {box['text']}"
    status = "not checked" if box["reason"] in UNVERIFIED_REASONS else "unmet"
    return f"- {status}: {box['text']} ({box['reason']})"


def earlier_met_rows(body: str, *, with_held: bool = False) -> dict[str, frozenset[str]]:
    rows: dict[str, frozenset[str]] = {}
    # why: a held row keeps the earlier met evidence, so a rerun still holds the unticked criterion
    for row_re in (_MET_ROW_RE, _HELD_ROW_RE) if with_held else (_MET_ROW_RE,):
        for row in row_re.finditer(body):
            cited = row.group("evidence").split(_EVIDENCE_SEPARATOR) if row.group("evidence") else ()
            rows[normalised_criterion(row.group("criterion"))] = frozenset(cited)
    return rows


def repeats_earlier_met_report(text: str, cited: Iterable[str], earlier_met: dict[str, frozenset[str]]) -> bool:
    earlier_evidence = earlier_met.get(normalised_criterion(text))
    return earlier_evidence is not None and set(cited) <= earlier_evidence


def resolution_heading(evaluated: list[dict[str, Any]]) -> str:
    if not evaluated:
        return acceptance_summary(evaluated)
    return "All acceptance criteria met" if all(b["met"] for b in evaluated) else "Acceptance criteria partially met"


def resolution_header(pr_number: str, head_sha: str, evaluated: list[dict[str, Any]]) -> str:
    verified_at_head = f"verified against PR #{pr_number} at head `{head_sha}`"
    attested_count = sum(1 for box in evaluated if box["reason"] == ATTESTED_REASON)
    if not attested_count:
        return f"**{resolution_heading(evaluated)}** — {verified_at_head}."
    diff_verified_count = len(evaluated) - attested_count
    return (
        f"**{resolution_heading(evaluated)}** — {diff_verified_count} {verified_at_head};"
        f" {attested_count} {ATTESTED_ROW_NOTE}."
    )


def _closed_form_attestations(comment: str) -> set[str]:
    attested: set[str] = set()
    for paragraph in _PARAGRAPH_BREAK_RE.split(comment):
        matches = [_CLOSED_MET_LINE_RE.fullmatch(line) for line in paragraph.split("\n") if line.strip()]
        if matches and all(matches):
            attested |= {normalised_criterion(match.group("criterion")) for match in matches if match}
    return attested


def _met_rows_of_merged_pull_requests(
    engine_comments: Iterable[str],
    current_pr_number: str,
    ticked_criteria: set[str],
    pull_request_is_merged: Callable[[str], bool | None],
) -> tuple[set[str], set[str]]:
    merged_by_number: dict[str, bool | None] = {}
    attested: set[str] = set()
    unconfirmed: set[str] = set()
    for body in engine_comments:
        marker = _RESOLUTION_MARKER_RE.search(body)
        if marker is None or marker.group(1) == str(current_pr_number):
            continue
        met_rows = set(earlier_met_rows(body)) & ticked_criteria
        number = marker.group(1)
        if met_rows and number not in merged_by_number:
            merged_by_number[number] = pull_request_is_merged(number)
        if met_rows and merged_by_number[number]:
            attested |= met_rows
        elif met_rows and merged_by_number[number] is None:
            unconfirmed |= met_rows
    return attested, unconfirmed - attested


def attestations(
    ticked_texts: Iterable[str],
    comment_bodies: Iterable[str],
    current_pr_number: str,
    pull_request_is_merged: Callable[[str], bool | None],
) -> tuple[frozenset[str], frozenset[str]]:
    ticked_criteria = {criterion for text in ticked_texts if (criterion := normalised_criterion(text))}
    bodies = list(comment_bodies)
    engine_comments = [body for body in bodies if is_engine_comment(body)]
    attested = {
        criterion for body in bodies if not is_engine_comment(body) for criterion in _closed_form_attestations(body)
    } & ticked_criteria
    pending = ticked_criteria - attested
    if not (pending and engine_comments):
        return frozenset(attested), frozenset()
    merged_rows, unconfirmed = _met_rows_of_merged_pull_requests(
        engine_comments, current_pr_number, pending, pull_request_is_merged
    )
    return frozenset(attested | merged_rows), frozenset(unconfirmed)
