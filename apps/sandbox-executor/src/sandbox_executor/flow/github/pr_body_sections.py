from __future__ import annotations

import re
from collections.abc import Sequence

_SECTION_MARKER = re.compile(r"<!--\s*(?P<name>[^\s:]+):(?P<edge>start|end)\s*-->")


def _marker(line: str) -> tuple[str, str] | None:
    found = _SECTION_MARKER.fullmatch(line.strip())
    return (found["name"], found["edge"]) if found else None


def _section_end(markers: Sequence[tuple[str, str] | None], start: int, name: str) -> int | None:
    for index in range(start + 1, len(markers)):
        if markers[index] == (name, "end"):
            return index + 1
        if markers[index] == (name, "start"):
            return None
    return None


def _section_bounds(lines: Sequence[str]) -> list[tuple[int, int]]:
    markers = [_marker(line) for line in lines]
    bounds: list[tuple[int, int]] = []
    for index, marker in enumerate(markers):
        if marker is None or marker[1] != "start" or (bounds and index < bounds[-1][1]):
            continue
        end = _section_end(markers, index, marker[0])
        if end is not None:
            bounds.append((index, end))
    return bounds


def _marked_sections(body: str) -> list[str]:
    # why: a body edited on github.com has CRLF line ends
    lines = body.replace("\r\n", "\n").split("\n")
    return ["\n".join(lines[start:end]) for start, end in _section_bounds(lines)]


def _with_sections_of(stored: str, generated: str) -> str:
    written_by_flow = _marked_sections(generated)
    kept = [section for section in _marked_sections(stored) if section not in written_by_flow]
    return "\n\n".join([generated.rstrip("\n"), *kept]) + "\n" if kept else generated
