from __future__ import annotations

import re
from typing import Any

from sandbox_executor.cli.commands._flow_terminal_evidence import split_slice_annotation

PULL_REQUEST_HEADING = "## Pull request"
# why: a section followed by text without a heading has no other end, and a rerun must not take that text with it
_SECTION_END_MARKER = "<!-- holon-pull-request-section:end -->"
_ATX_HEADING_RE = re.compile(r"^ {0,3}#{1,6}(?:\s|$)")
FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
CHECKBOX_RE = re.compile(r"^(\s*(?:[-*+]|\d+[.)])\s+\[)([ xX])(\]\s+)(.+)$")
_ENGINE_HEAD_LINE_RE = re.compile(r"https?://\S+/pull/\d+ at head `[0-9a-f]+`")
_MET_COUNT_RE = re.compile(
    r"All \d+ acceptance criteria met|Partial: \d+ of \d+ acceptance criteria met|No acceptance criteria counted"
)
# why: an unmet line that read as a checkbox would be kept on rewrite and counted again as a new criterion
_LEADING_CHECKBOX_TOKEN_RE = re.compile(r"^(?:\s*\[[ xX]\]\s+)+")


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
    wording = _LEADING_CHECKBOX_TOKEN_RE.sub("", criterion).removesuffix(".")
    return f"- {wording}: this pull request cannot meet it ({box['reason']}); to be delivered in {delivery}"


def pull_request_section(pr_url: str, head_sha: str, issue_number: int, evaluated: list[dict[str, Any]]) -> str:
    lines = [PULL_REQUEST_HEADING, "", f"{pr_url} at head `{head_sha}`", "", acceptance_summary(evaluated)]
    unmet_items = [_unmet_criterion_item(box, issue_number) for box in evaluated if not box["met"]]
    if unmet_items:
        lines.extend(["", *unmet_items])
    return "\n".join([*lines, "", _SECTION_END_MARKER])


def _outside_fences(lines: list[str]) -> list[bool]:
    outside: list[bool] = []
    in_fence = False
    for line in lines:
        if FENCE_RE.match(line):
            in_fence = not in_fence
        outside.append(not in_fence and not FENCE_RE.match(line))
    return outside


def _section_spans(lines: list[str]) -> list[tuple[int, int, bool]]:
    outside = _outside_fences(lines)
    headings = [index for index, line in enumerate(lines) if outside[index] and _ATX_HEADING_RE.match(line)]
    spans: list[tuple[int, int, bool]] = []
    for position, start in enumerate(headings):
        if lines[start].rstrip() != PULL_REQUEST_HEADING:
            continue
        end = headings[position + 1] if position + 1 < len(headings) else len(lines)
        marker = next(
            (i for i in range(start + 1, end) if outside[i] and lines[i].strip() == _SECTION_END_MARKER), None
        )
        spans.append((start, end, False) if marker is None else (start, marker + 1, True))
    return spans


def _is_engine_line(line: str) -> bool:
    stripped = line.strip()
    return bool(_ENGINE_HEAD_LINE_RE.fullmatch(stripped) or _MET_COUNT_RE.fullmatch(stripped))


def _kept_section_lines(section_lines: list[str], ends_at_marker: bool) -> list[str]:
    if ends_at_marker:
        return [line for line in section_lines if CHECKBOX_RE.match(line)]
    return [line for line in section_lines[1:] if not _is_engine_line(line)]


def _lines_outside_pull_request_sections(issue_body: str) -> list[str]:
    lines = issue_body.splitlines(keepends=True)
    kept: list[str] = []
    cursor = 0
    for start, end, ends_at_marker in _section_spans(lines):
        kept.extend(lines[cursor:start])
        kept.extend(_kept_section_lines(lines[start:end], ends_at_marker))
        cursor = end
    kept.extend(lines[cursor:])
    return kept


def holds_pull_request_section(issue_body: str) -> bool:
    return "".join(_lines_outside_pull_request_sections(issue_body)) != issue_body


def place_pull_request_section(issue_body: str, section: str) -> str:
    remaining = _lines_outside_pull_request_sections(issue_body)
    while remaining and not remaining[0].strip():
        remaining.pop(0)
    following_text = "".join(remaining)
    return f"{section}\n\n{following_text}" if following_text else section
