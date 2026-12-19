from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

# why: this pattern deliberately mirrors the flow engine's superseded-by marker text; importing the flow package
# here is banned, so the literal is duplicated and pinned by the test file
SUPERSEDED_BY_MARKER = re.compile(r"<!-- holon-pr-superseded-by:#(?P<number>[1-9]\d*) -->")
SUPERSEDES_LINE = re.compile(r"^Supersedes (?:[A-Za-z0-9_.-]+)?#(?P<number>[1-9]\d*)$", re.MULTILINE)


@dataclass(frozen=True)
class OpenPullRequest:
    number: int
    card_id: str
    body: str = ""
    comments: tuple[str, ...] = ()
    files: tuple[str, ...] = ()
    is_draft: bool = False


@dataclass(frozen=True)
class SupersedeRecord:
    card_id: str
    superseded: int
    replacement: int

    def to_dict(self) -> dict[str, object]:
        return {"card_id": self.card_id, "superseded": self.superseded, "replacement": self.replacement}


def superseded_records(pull_requests: Iterable[OpenPullRequest]) -> tuple[SupersedeRecord, ...]:
    requests = tuple(pull_requests)
    card_ids_by_number = {request.number: request.card_id for request in requests}
    candidate_pairs = _marker_pairs(requests) | _supersedes_line_pairs(requests)
    records = {
        SupersedeRecord(card_id=card_ids_by_number[superseded], superseded=superseded, replacement=replacement)
        for superseded, replacement in candidate_pairs
        if superseded in card_ids_by_number and superseded != replacement
    }
    return tuple(sorted(records, key=lambda record: (record.superseded, record.replacement)))


def open_pr_files_excluding_superseded(pull_requests: Iterable[OpenPullRequest]) -> frozenset[str]:
    requests = tuple(pull_requests)
    superseded_numbers = {record.superseded for record in superseded_records(requests)}
    return frozenset(
        path
        for request in requests
        if request.number not in superseded_numbers
        for path in request.files
    )


def _marker_pairs(requests: tuple[OpenPullRequest, ...]) -> set[tuple[int, int]]:
    return {
        (request.number, int(match["number"]))
        for request in requests
        for comment in request.comments
        for match in SUPERSEDED_BY_MARKER.finditer(comment)
    }


def _supersedes_line_pairs(requests: tuple[OpenPullRequest, ...]) -> set[tuple[int, int]]:
    return {
        (int(match["number"]), request.number)
        for request in requests
        for match in SUPERSEDES_LINE.finditer(request.body)
    }