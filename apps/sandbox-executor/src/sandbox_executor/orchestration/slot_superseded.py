from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from functools import partial

from sandbox_executor.orchestration.card_moves import EVENT_PARK
from sandbox_executor.orchestration.launch_ledger import LaunchLedger
from sandbox_executor.orchestration.slot_card_moves import SlotCardMoves
from sandbox_executor.orchestration.superseded_pr_gh import (
    GhRunner,
    HeadedPullRequest,
    PullRequestActions,
    ReplacementSnapshot,
    pull_request_actions,
    read_open_pull_requests,
    read_replacement,
)
from sandbox_executor.orchestration.superseded_pr_settlement import (
    REPLACEMENT_CLOSED_UNMERGED,
    ClosingResult,
    ClosingSeams,
    SettleRequest,
    settle_replacement,
)
from sandbox_executor.orchestration.superseded_prs import OpenPullRequest, SupersedeRecord, superseded_records


@dataclass(frozen=True)
class SupersededSources:
    read_open_pull_requests: Callable[[], tuple[OpenPullRequest, ...] | None]
    read_replacement: Callable[[int], ReplacementSnapshot | None]
    actions: Callable[[Mapping[int, str]], PullRequestActions]


@dataclass(frozen=True)
class _PassContext:
    records: tuple[SupersedeRecord, ...]
    comments: Mapping[int, tuple[str, ...]]
    actions: PullRequestActions
    ledger: LaunchLedger
    card_moves: SlotCardMoves
    now: float


def superseded_sources(gh: GhRunner, git: GhRunner) -> SupersededSources:
    return SupersededSources(
        read_open_pull_requests=partial(read_open_pull_requests, gh),
        read_replacement=partial(read_replacement, gh),
        actions=partial(pull_request_actions, gh, git),
    )


def superseded_slot_id(replacement: int) -> str:
    return f"superseded:{replacement}"


def root_replacements(records: tuple[SupersedeRecord, ...]) -> tuple[int, ...]:
    superseded_numbers = {record.superseded for record in records}
    return tuple(sorted({record.replacement for record in records} - superseded_numbers))


def settle_superseded_pass(
    sources: SupersededSources, ledger: LaunchLedger, card_moves: SlotCardMoves, now: float
) -> tuple[ClosingResult, ...]:
    open_pull_requests = sources.read_open_pull_requests()
    if open_pull_requests is None:
        return ()
    records = superseded_records(open_pull_requests)
    if not records:
        return ()
    context = _PassContext(
        records=records,
        comments={request.number: request.comments for request in open_pull_requests},
        actions=sources.actions(_head_branches(open_pull_requests)),
        ledger=ledger,
        card_moves=card_moves,
        now=now,
    )
    results: list[ClosingResult] = []
    for replacement, (snapshot, closed) in _final_replacements(sources, records).items():
        results.extend(_settle_one(_relinked(context, closed, replacement), replacement, snapshot))
    return tuple(results)


class SupersededSettlement:
    def __init__(self, sources: SupersededSources, ledger: LaunchLedger, card_moves: SlotCardMoves) -> None:
        self.sources = sources
        self.ledger = ledger
        self.card_moves = card_moves

    def run(self, now: float) -> tuple[ClosingResult, ...]:
        return settle_superseded_pass(self.sources, self.ledger, self.card_moves, now)


def _head_branches(open_pull_requests: tuple[OpenPullRequest, ...]) -> dict[int, str]:
    return {
        request.number: request.head_ref_name
        for request in open_pull_requests
        # why: a fork's head branch lives in another repository, so a same-named origin branch must never be pruned
        if isinstance(request, HeadedPullRequest) and request.head_ref_name and not request.is_cross_repository
    }


def _follow_closed_replacements(
    sources: SupersededSources, replacement: int
) -> tuple[int, ReplacementSnapshot, frozenset[int]] | None:
    # why: a replacement closed against a later one (its chain's own close failed mid-pass) is not closed unmerged
    closed: set[int] = set()
    snapshot = sources.read_replacement(replacement)
    while snapshot is not None and snapshot.state == REPLACEMENT_CLOSED_UNMERGED and snapshot.closed_by is not None:
        if snapshot.closed_by in closed or snapshot.closed_by == replacement:
            break
        closed.add(replacement)
        replacement = snapshot.closed_by
        snapshot = sources.read_replacement(replacement)
    return None if snapshot is None else (replacement, snapshot, frozenset(closed))


def _final_replacements(
    sources: SupersededSources, records: tuple[SupersedeRecord, ...]
) -> dict[int, tuple[ReplacementSnapshot, frozenset[int]]]:
    # why: roots whose chains end at one replacement must settle it once, or its open pull requests are closed twice
    finals: dict[int, tuple[ReplacementSnapshot, frozenset[int]]] = {}
    for root in root_replacements(records):
        resolved = _follow_closed_replacements(sources, root)
        if resolved is not None:
            replacement, snapshot, closed = resolved
            known = finals.get(replacement)
            finals[replacement] = (snapshot, closed if known is None else known[1] | closed)
    return finals


def _relinked(context: _PassContext, closed: frozenset[int], replacement: int) -> _PassContext:
    if not closed:
        return context
    records = tuple(
        replace(record, replacement=replacement) if record.replacement in closed else record
        for record in context.records
    )
    return replace(context, records=records)


def _already_parked(context: _PassContext, replacement: int, snapshot: ReplacementSnapshot) -> bool:
    return (
        snapshot.state == REPLACEMENT_CLOSED_UNMERGED
        and superseded_slot_id(replacement) in context.ledger.park_notified_slot_ids()
    )


def _settle_one(context: _PassContext, replacement: int, snapshot: ReplacementSnapshot) -> tuple[ClosingResult, ...]:
    if _already_parked(context, replacement, snapshot):
        return ()
    request = SettleRequest(
        records=context.records,
        replacement=replacement,
        state=snapshot.state,
        pull_request_url=snapshot.url,
        merge_commit=snapshot.merge_commit,
        existing_comments=context.comments,
    )
    return settle_replacement(request, _closing_seams(context, superseded_slot_id(replacement)))


def _closing_seams(context: _PassContext, slot_id: str) -> ClosingSeams:
    def park_card(card_id: str, cause: str) -> None:
        context.card_moves.record(EVENT_PARK, card_id, slot_id, context.now)

    def notify(message: str) -> None:
        context.ledger.record_park_notification(slot_id=slot_id, entry_id=slot_id, timestamp=context.now)

    return ClosingSeams(
        comment_on=context.actions.comment_on,
        close=context.actions.close,
        prune=context.actions.prune,
        park_card=park_card,
        notify=notify,
    )
