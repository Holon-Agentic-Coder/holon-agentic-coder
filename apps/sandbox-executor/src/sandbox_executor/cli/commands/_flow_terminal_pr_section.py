from __future__ import annotations

import re
from typing import Any

from sandbox_executor.cli.commands._flow_terminal_evidence import split_slice_annotation

PULL_REQUEST_HEADING = "## Pull request"
# why: a section followed by text without a heading has no other end, and a rerun must not take that text with it
_SECTION_END_MARKER = "<!-- holon-pull-request-section:end -->"
_ATX_HEADING_RE = re.compile(r"^ {0,3}#{1,6}(?:\s|$)")
FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
CHECKBOX_RE = re.compile(r"^(\s*[-*]\s+\[)([ xX])(\]\s+)(.+)$")


def acceptance_summary(evaluated: list[dict[str, Any]]) -> str:
    if not evaluated:
        return "No acceptance criteria counted"
    met_count = sum(1 for box in evaluated if box["met"])
    if met_count == len(evaluated):
        return f"All {met_count} acceptance criteria met"
    return f"Partial: {met_count} of {len(evaluated)} acceptance criteria met"


def _unmet_criterion_item(box: dict[str, Any], issue_number: int) -> str:
    criterion, slice_target = split_slice_annotation(str(box["text"]))
    delivery = slice_target or f"a follow-up slice of #{issue_number}"
    wording = criterion.removesuffix(".")
    return f"- {wording}: this pull request cannot meet it ({box['reason']}); to be delivered in {delivery}"


def pull_request_section(pr_url: str, head_sha: str, issue_number: int, evaluated: list[dict[str, Any]]) -> str:
    lines = [PULL_REQUEST_HEADING, "", f"{pr_url} at head `{head_sha}`", "", acceptance_summary(evaluated)]
    unmet_items = [_unmet_criterion_item(box, issue_number) for box in evaluated if not box["met"]]
    if unmet_items:
        lines.extend(["", *unmet_items])
    return "\n".join([*lines, "", _SECTION_END_MARKER])


def _lines_outside_pull_request_sections(issue_body: str) -> list[str]:
    kept: list[str] = []
    in_fence = False
    in_section = False
    for line in issue_body.splitlines(keepends=True):
        if FENCE_RE.match(line):
            in_fence = not in_fence
        elif not in_fence and (_ATX_HEADING_RE.match(line) or CHECKBOX_RE.match(line)):
            in_section = line.rstrip() == PULL_REQUEST_HEADING
        elif in_section and line.strip() == _SECTION_END_MARKER:
            in_section = False
            continue
        if not in_section:
            kept.append(line)
    return kept


def holds_pull_request_section(issue_body: str) -> bool:
    return "".join(_lines_outside_pull_request_sections(issue_body)) != issue_body


def place_pull_request_section(issue_body: str, section: str) -> str:
    remaining = _lines_outside_pull_request_sections(issue_body)
    while remaining and not remaining[0].strip():
        remaining.pop(0)
    following_text = "".join(remaining)
    return f"{section}\n\n{following_text}" if following_text else section
