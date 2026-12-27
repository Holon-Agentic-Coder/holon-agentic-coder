from __future__ import annotations

import re

from sandbox_executor.flow.github.pr_body_sections import _section_bounds, _with_sections_of

GITHUB_PR_BODY_LIMIT = 65536
FILES_IN_SCOPE_HEADING = "## Files in Scope"

_ENCODING = "utf-8"
_LONE_SURROGATES_KEPT = "surrogatepass"
_NEWLINE = b"\n"
_CARRIAGE_RETURN = b"\r"
_BULLET_START = b"- "
# why: a stored body is untrusted and int() refuses a number of more than 4300 digits
_NOT_LISTED_LINE = re.compile(rb"- Not listed: (\d{1,18}) more files? \(")


def _not_listed_line(count: int, line_end: bytes) -> bytes:
    noun = "file" if count == 1 else "files"
    line = f"- Not listed: {count} more {noun} (the full list exceeds GitHub's pull request body limit)"
    return line.encode(_ENCODING) + line_end


def _file_list_bounds(lines: list[bytes]) -> tuple[int, int] | None:
    heading = FILES_IN_SCOPE_HEADING.encode(_ENCODING)
    marked = _section_bounds([line.decode(_ENCODING, _LONE_SURROGATES_KEPT) for line in lines])
    headings = [
        index
        for index, line in enumerate(lines)
        if line.removesuffix(_CARRIAGE_RETURN) == heading and not any(start < index < end for start, end in marked)
    ]
    if not headings:
        return None
    # why: a description may quote the heading, and the generated section always comes after the description
    first = end = headings[-1] + 1
    while end < len(lines) and lines[end].startswith(_BULLET_START):
        end += 1
    return (first, end) if end > first else None


def _shortened_file_list(file_lines: list[bytes], excess: int) -> list[bytes]:
    kept = list(file_lines)
    # why: a body edited on github.com has CRLF line ends
    line_end = _CARRIAGE_RETURN if kept[-1].endswith(_CARRIAGE_RETURN) else b""
    not_listed = 0
    freed = 0
    if already_not_listed := _NOT_LISTED_LINE.match(kept[-1]):
        not_listed = int(already_not_listed[1])
        freed = len(kept.pop()) + len(_NEWLINE)
    while kept and freed - len(_not_listed_line(not_listed, line_end)) - len(_NEWLINE) < excess:
        freed += len(kept.pop()) + len(_NEWLINE)
        not_listed += 1
    return [*kept, _not_listed_line(not_listed, line_end)]


def file_list_within_body_limit(body: str) -> str:
    # why: GitHub may count code points, UTF-16 units or bytes, and UTF-8 bytes are never fewer than any of them
    encoded = body.encode(_ENCODING, _LONE_SURROGATES_KEPT)
    excess = len(encoded) - GITHUB_PR_BODY_LIMIT
    if excess <= 0:
        return body
    lines = encoded.split(_NEWLINE)
    bounds = _file_list_bounds(lines)
    if bounds is None:
        return body
    first, end = bounds
    bounded = [*lines[:first], *_shortened_file_list(lines[first:end], excess), *lines[end:]]
    return _NEWLINE.join(bounded).decode(_ENCODING, _LONE_SURROGATES_KEPT)


def _updated_body(generated: str, stored: str) -> str | None:
    updated = _with_sections_of(stored, generated)
    if updated == generated:
        return generated
    bounded = file_list_within_body_limit(updated)
    # why: GitHub refuses a longer body, and a kept section is never cut to make it fit
    return bounded if len(bounded.encode(_ENCODING, _LONE_SURROGATES_KEPT)) <= GITHUB_PR_BODY_LIMIT else None
