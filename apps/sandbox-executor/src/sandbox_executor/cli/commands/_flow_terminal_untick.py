from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import Any

from sandbox_executor.acceptance_contract import normalised_criterion
from sandbox_executor.flow.criterion_evidence import (
    earlier_met_rows,
    earlier_resolution_body,
    report_order,
    resolution_marker,
    structured_evidence_rows,
)
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.issue_criteria import is_among_intent_criteria, is_engine_comment, parse_checkboxes
from sandbox_executor.flow.review.acceptance_gate_rules import ATTESTATION_UNREAD_REASON

_COMMENTS_ENDPOINT = "repos/{owner}/{repo}/issues/comments"
_CLEARED_SECTION = ("cleared",)
_CHECKED_BOX_RE = re.compile(r"\[[xX]\]")


@dataclass
class CheckboxEditLog:
    issue_body_before_edit: str | None = None
    comment_bodies_before_edit: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class EarlierReports:
    met: dict[str, list[str]]
    cleared: dict[str, list[str]]
    engine_ticks: dict[str, list[str]]
    next_order: int


def _next_report_order(own_body: str, other_bodies: list[str]) -> int:
    own_order = report_order(own_body)
    newest_other = max(map(report_order, other_bodies), default=-1)
    return own_order if own_order > newest_other else newest_other + 1


def read_earlier_reports(
    issue_data: Mapping[str, Any], pr_number: str, intent_criteria: tuple[str, ...]
) -> EarlierReports:
    own_body = earlier_resolution_body(issue_data, pr_number)
    own_marker = resolution_marker(pr_number)
    bodies = [str(c.get("body") or "") for c in issue_data.get("comments") or [] if isinstance(c, dict)]
    engine_bodies = [body for body in bodies if is_engine_comment(body)]
    engine_ticks: dict[str, list[str]] = {}
    # why: a report is patched in place, so the place of its comment does not tell which report is the newest
    for body in sorted(engine_bodies, key=report_order):
        for key in (*earlier_met_rows(body, with_held=True), *(structured_evidence_rows(body, _CLEARED_SECTION) or ())):
            engine_ticks.pop(key, None)
        for key, evidence in earlier_met_rows(body).items():
            # why: this flow never judges a criterion of another intent, so it leaves the tick of that pull request
            if own_marker in body or is_among_intent_criteria(key, intent_criteria):
                engine_ticks[key] = evidence
    return EarlierReports(
        met=earlier_met_rows(own_body, with_held=True),
        cleared=structured_evidence_rows(own_body, _CLEARED_SECTION) or {},
        engine_ticks=engine_ticks,
        next_order=_next_report_order(own_body, [body for body in engine_bodies if own_marker not in body]),
    )


def is_stale_engine_tick(box: Mapping[str, Any], ticked_by_engine: Collection[str]) -> bool:
    if not box["was_checked"] or box["met"] or box["reason"] == ATTESTATION_UNREAD_REASON:
        return False
    return normalised_criterion(str(box["text"])) in ticked_by_engine


def _apply_line_edits(markdown: str, tick_indices: set[int], untick_indices: set[int]) -> str:
    lines = markdown.splitlines(keepends=True)
    for index in tick_indices:
        if 0 <= index < len(lines):
            lines[index] = lines[index].replace("[ ]", "[x]", 1)
    for index in untick_indices:
        if 0 <= index < len(lines):
            lines[index] = _CHECKED_BOX_RE.sub("[ ]", lines[index], count=1)
    return "".join(lines)


def _match_line_indices(texts: list[str], candidates: list[dict[str, Any]]) -> set[int] | None:
    matched: set[int] = set()
    for text in texts:
        matching = (box["line_index"] for box in candidates if box["text"] == text)
        line_index = next((index for index in matching if index not in matched), None)
        if line_index is None:
            return None
        matched.add(line_index)
    return matched


def _texts_to_edit(
    evaluated: list[dict[str, Any]], ticked_by_engine: Collection[str], source: str, comment_id: str | None
) -> tuple[list[str], list[str]]:
    scoped = [b for b in evaluated if b["source"] == source and b["comment_id"] == comment_id]
    to_tick = [b["text"] for b in scoped if b["met"] and not b["was_checked"]]
    to_untick = [b["text"] for b in scoped if is_stale_engine_tick(b, ticked_by_engine)]
    return to_tick, to_untick


def sync_checkbox_lines(
    fresh_body: str,
    evaluated: list[dict[str, Any]],
    ticked_by_engine: Collection[str],
    comment_id: str | None = None,
) -> str | None:
    source = "body" if comment_id is None else "comment"
    to_tick, to_untick = _texts_to_edit(evaluated, ticked_by_engine, source, comment_id)
    if not to_tick and not to_untick:
        return fresh_body
    fresh_boxes = parse_checkboxes(fresh_body, source, comment_id)
    tick_indices = _match_line_indices(to_tick, [box for box in fresh_boxes if not box["checked"]])
    if tick_indices is None:
        return None
    untick_indices = _match_line_indices(to_untick, [box for box in fresh_boxes if box["checked"]])
    if untick_indices is None:
        return None
    return _apply_line_edits(fresh_body, tick_indices, untick_indices)


def rollback_checkbox_edits(adapter: GitHubAdapter, issue_number: int, edit_log: CheckboxEditLog) -> None:
    # why: a tick without its resolution comment has no proof, and an untick without it reads as a person's untick
    if edit_log.issue_body_before_edit is not None:
        adapter.gh(["issue", "edit", str(issue_number), "--body", edit_log.issue_body_before_edit])
    for cid, body_before_edit in edit_log.comment_bodies_before_edit.items():
        adapter.gh(["api", "-X", "PATCH", f"{_COMMENTS_ENDPOINT}/{cid}", "-f", f"body={body_before_edit}"])
