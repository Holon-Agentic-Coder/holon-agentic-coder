from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from sandbox_executor.acceptance_contract import normalised_criterion
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.issue_criteria import parse_checkboxes
from sandbox_executor.flow.review.acceptance_gate_rules import NO_RECORD_REASON, UNVERIFIED_REASONS

_COMMENTS_ENDPOINT = "repos/{owner}/{repo}/issues/comments"
_CHECKED_BOX_RE = re.compile(r"\[[xX]\]")


@dataclass
class CheckboxEditLog:
    original_issue_body: str | None = None
    original_comment_bodies: dict[str, str] = field(default_factory=dict)
    has_new_ticks: bool = False


def should_untick_box(box: Mapping[str, Any], earlier_met: Mapping[str, Iterable[str]]) -> bool:
    if not box["was_checked"] or box["met"]:
        return False
    reason = box["reason"]
    if reason not in UNVERIFIED_REASONS:
        return True
    return reason == NO_RECORD_REASON and normalised_criterion(str(box["text"])) in earlier_met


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


def sync_checkbox_lines(
    fresh_body: str,
    evaluated: list[dict[str, Any]],
    earlier_met: Mapping[str, Iterable[str]],
    comment_id: str | None = None,
) -> str | None:
    source = "body" if comment_id is None else "comment"
    scoped = [b for b in evaluated if b["source"] == source and b["comment_id"] == comment_id]
    to_tick = [b["text"] for b in scoped if not b["was_checked"] and b["met"]]
    to_untick = [b["text"] for b in scoped if should_untick_box(b, earlier_met)]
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


def rollback_new_ticks(adapter: GitHubAdapter, issue_number: int, edit_log: CheckboxEditLog) -> None:
    if not edit_log.has_new_ticks:
        return
    if edit_log.original_issue_body is not None:
        adapter.gh(["issue", "edit", str(issue_number), "--body", edit_log.original_issue_body])
    for cid, original_body in edit_log.original_comment_bodies.items():
        adapter.gh(["api", "-X", "PATCH", f"{_COMMENTS_ENDPOINT}/{cid}", "-f", f"body={original_body}"])
