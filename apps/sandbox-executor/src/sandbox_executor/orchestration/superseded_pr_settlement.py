from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass

from sandbox_executor.orchestration.superseded_prs import SupersedeRecord
from sandbox_executor.orchestration.work_queue import WorkEntry

logger = logging.getLogger(__name__)

REPLACEMENT_MERGED = "merged"
REPLACEMENT_CLOSED_UNMERGED = "closed_unmerged"
REPLACEMENT_OPEN = "open"

CLOSED = "closed"
CLOSED_PRUNE_FAILED = "closed_prune_failed"
FAILED = "failed"
PARKED = "parked"
WAITING = "waiting"

# why: the GitHub- and git-backed seams surface a failed call as one of these; anything else is a bug that stays loud
SEAM_FAILURES = (OSError, RuntimeError)


@dataclass(frozen=True)
class ClosingSeams:
    comment_on: Callable[[int, str], object]
    close: Callable[[int], object]
    prune: Callable[[int], None]
    park_card: Callable[[str, str], object]
    notify: Callable[[str], object]


@dataclass(frozen=True)
class SettleRequest:
    records: tuple[SupersedeRecord, ...]
    replacement: int
    state: str
    pull_request_url: str
    merge_commit: str
    existing_comments: Mapping[int, tuple[str, ...]]


@dataclass(frozen=True)
class ClosingResult:
    number: int
    outcome: str


def skip_superseded_entries(
    entries: Iterable[WorkEntry],
    entry_pull_requests: Mapping[str, int],
    records: Iterable[SupersedeRecord],
) -> tuple[WorkEntry, ...]:
    superseded_numbers = {record.superseded for record in records}
    return tuple(entry for entry in entries if entry_pull_requests.get(entry.entry_id) not in superseded_numbers)


def closed_by_marker(replacement: int) -> str:
    return f"<!-- holon-pr-closed-superseded-by:#{replacement} -->"


def superseded_chain(records: Iterable[SupersedeRecord], replacement: int) -> tuple[int, ...]:
    superseded_by_replacement: dict[int, set[int]] = {}
    for record in records:
        superseded_by_replacement.setdefault(record.replacement, set()).add(record.superseded)
    visited = {replacement}
    pending = [replacement]
    while pending:
        for superseded in superseded_by_replacement.get(pending.pop(), set()) - visited:
            visited.add(superseded)
            pending.append(superseded)
    return tuple(sorted(visited - {replacement}))


def final_comment(replacement: int, pull_request_url: str, merge_commit: str) -> str:
    return (
        f"{closed_by_marker(replacement)}\n"
        f"Closed because this pull request was superseded by {pull_request_url}, "
        f"merged at commit {merge_commit}.\n"
    )


def settle_replacement(request: SettleRequest, seams: ClosingSeams) -> tuple[ClosingResult, ...]:
    chain = superseded_chain(request.records, request.replacement)
    if request.state == REPLACEMENT_MERGED:
        return tuple(_close_chain_member(request, seams, number) for number in chain)
    if request.state == REPLACEMENT_CLOSED_UNMERGED:
        return _park_chain(request, seams, chain)
    if request.state == REPLACEMENT_OPEN:
        return tuple(ClosingResult(number=number, outcome=WAITING) for number in chain)
    raise ValueError(f"unknown replacement state: {request.state!r}")


def _attempt(action: str, subject: int | str, call: Callable[[], object]) -> bool:
    try:
        call()
    except SEAM_FAILURES as error:
        logger.warning("superseded pull request settlement: %s failed for %s: %s", action, subject, error)
        return False
    return True


def _close_chain_member(request: SettleRequest, seams: ClosingSeams, number: int) -> ClosingResult:
    marker = closed_by_marker(request.replacement)
    already_commented = any(marker in text for text in request.existing_comments.get(number, ()))
    if not already_commented:
        comment = final_comment(request.replacement, request.pull_request_url, request.merge_commit)
        if not _attempt("comment_on", number, lambda: seams.comment_on(number, comment)):
            return ClosingResult(number=number, outcome=FAILED)
    if not _attempt("close", number, lambda: seams.close(number)):
        return ClosingResult(number=number, outcome=FAILED)
    if not _attempt("prune", number, lambda: seams.prune(number)):
        return ClosingResult(number=number, outcome=CLOSED_PRUNE_FAILED)
    return ClosingResult(number=number, outcome=CLOSED)


def _park_chain(request: SettleRequest, seams: ClosingSeams, chain: tuple[int, ...]) -> tuple[ClosingResult, ...]:
    replacement = request.replacement
    card_ids = dict.fromkeys(record.card_id for record in request.records if record.replacement == replacement)
    cause = f"replacement pull request #{replacement} was closed without merging"
    for card_id in card_ids:
        _attempt("park_card", card_id, lambda card_id=card_id: seams.park_card(card_id, cause))
    parked_numbers = ", ".join(f"#{number}" for number in chain) or "none"
    message = f"Replacement pull request #{replacement} was closed without merging; parked: {parked_numbers}"
    _attempt("notify", replacement, lambda: seams.notify(message))
    return tuple(ClosingResult(number=number, outcome=PARKED) for number in chain)
