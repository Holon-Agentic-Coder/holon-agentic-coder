from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sandbox_executor.orchestration.launch_ledger import FAILED_OUTCOME, LAUNCH_ROW
from sandbox_executor.orchestration.slot_card_parking import (
    DEFAULT_CARD_MAX_ATTEMPTS,
    CardParkingState,
    SlotCardParking,
)
from sandbox_executor.orchestration.slot_lifecycle import OUTCOME_STOPPED, STAGE_LAUNCH, STAGE_READINESS
from sandbox_executor.orchestration.slot_resume_records import (
    RESUME_PARKED,
    SLOT_RESUMES_FILE,
    ResumeRecordsUnreadable,
    read_resume_records,
)
from sandbox_executor.orchestration.stage_metrics import STAGE_ATTEMPT_ROW

ALL_CARDS_PARKED = "all_cards_parked"
ENTRY_SKIPPED = "entry_skipped"
OVERLAP_RUNNING_FLOW = "overlap_running_flow"
OVERLAP_OPEN_PR = "overlap_open_pr"
GITHUB_UNAVAILABLE = "github_unavailable"
FLOW_CAP = "flow_cap"
QUOTA_REFUSED = "quota_refused"
BASE_CI_WAIT = "base_ci_wait"
READINESS_REFUSED = "readiness_refused"
LAUNCH_REFUSED = "launch_refused"
SLOT_CLOSED = "slot_closed"
AWAITING_NEXT_PASS = "awaiting_next_pass"
UNKNOWN_CAUSE = "unknown_cause"

IDLE_CAUSE_DESCRIPTIONS: dict[str, str] = {
    "queue_empty": "no card was ready for a launch",
    ALL_CARDS_PARKED: "every card left was parked or backing off after a failure that no other cause names",
    ENTRY_SKIPPED: "cards were left but none fitted the free slot, for a reason no other cause names",
    OVERLAP_RUNNING_FLOW: "the next card touches files of a running flow",
    OVERLAP_OPEN_PR: "the next card touches files of an open pull request",
    GITHUB_UNAVAILABLE: "the files of the open pull requests could not be read, so an overlap could not be ruled out",
    FLOW_CAP: "the flow cap of the host was reached, so the launch was refused or its card held",
    "github_quota_exhausted": "the GitHub request quota was exhausted",
    "github_backoff": "the GitHub request quota was below its reserve",
    QUOTA_REFUSED: "a provider reported an exhausted quota or a rate limit, so the launch was refused or its card held",
    BASE_CI_WAIT: "CI of the base branch was not green, so the launch was refused or its card held",
    READINESS_REFUSED: "the readiness check refused the card for a reason no other cause names",
    LAUNCH_REFUSED: "the launch was refused for a reason no other cause names",
    SLOT_CLOSED: "the slot gate held the slot closed",
    AWAITING_NEXT_PASS: "the slot became free and waited for the next pass to fill it",
    "host_limit": "the host load or the free memory was outside the limits of the slot",
    "slot_leased": "the slot or the card was held by another launch",
    "no_drafter": "the next card needs a draft and no drafter is configured",
    "draft_failed": "the draft job of the next card failed",
    UNKNOWN_CAUSE: "the pass recorded a cause that is not on this list",
}
IDLE_CAUSES: tuple[str, ...] = tuple(IDLE_CAUSE_DESCRIPTIONS)

_REFINED_SKIP_REASONS = frozenset({OVERLAP_RUNNING_FLOW, OVERLAP_OPEN_PR, GITHUB_UNAVAILABLE})
SKIP_CAUSE_ORDER: tuple[str, ...] = (OVERLAP_RUNNING_FLOW, OVERLAP_OPEN_PR, GITHUB_UNAVAILABLE, ENTRY_SKIPPED)
# why: a gate line that ends in proceeding is no refusal, and the lines joined after it can refuse for another
# why: reason, so the base CI gate line itself has to end in the refusing word
_REFUSAL_MARKERS: tuple[tuple[str, str], ...] = (
    (r"flow cap reached:", FLOW_CAP),
    (r"the launch overlaps running flow", OVERLAP_RUNNING_FLOW),
    (r"base ci gate: .*?; refusing(?:;|$)", BASE_CI_WAIT),
    (r"gate base_ci blocked", BASE_CI_WAIT),
    (r"quota exhausted", QUOTA_REFUSED),
    (r"quota_exhausted", QUOTA_REFUSED),
    (r"out of quota", QUOTA_REFUSED),
    (r"rate limit", QUOTA_REFUSED),
)


@dataclass(frozen=True)
class FreeSlotEvidence:
    closed: bool
    raw_cause: str | None
    skip_reasons: Sequence[str]
    refusal_text: str | None
    parked_details: Sequence[str] = ()


def skip_cause(skip_reasons: Sequence[str]) -> str:
    mapped = {reason if reason in _REFINED_SKIP_REASONS else ENTRY_SKIPPED for reason in skip_reasons}
    return next((cause for cause in SKIP_CAUSE_ORDER if cause in mapped), ENTRY_SKIPPED)


def refusal_cause(refusal_text: str, coarse_cause: str) -> str:
    lowered = refusal_text.lower()
    matching = (cause for marker, cause in _REFUSAL_MARKERS if re.search(marker, lowered))
    return next(matching, coarse_cause)


def parked_cause(parked_details: Sequence[str]) -> str:
    mapped = {refusal_cause(detail, ALL_CARDS_PARKED) for detail in parked_details}
    return next((cause for cause in IDLE_CAUSES if cause != ALL_CARDS_PARKED and cause in mapped), ALL_CARDS_PARKED)


def documented_cause(cause: str) -> str:
    return cause if cause in IDLE_CAUSE_DESCRIPTIONS else UNKNOWN_CAUSE


def free_slot_cause(evidence: FreeSlotEvidence) -> str:
    if evidence.closed:
        return SLOT_CLOSED
    if evidence.raw_cause == ENTRY_SKIPPED:
        return skip_cause(evidence.skip_reasons)
    if evidence.raw_cause == READINESS_REFUSED:
        return refusal_cause(evidence.refusal_text or "", READINESS_REFUSED)
    if evidence.raw_cause == ALL_CARDS_PARKED:
        return parked_cause(evidence.parked_details)
    if evidence.raw_cause is not None:
        return documented_cause(evidence.raw_cause)
    return AWAITING_NEXT_PASS if evidence.refusal_text is None else refusal_cause(evidence.refusal_text, LAUNCH_REFUSED)


def _stopped_details(stage_rows: Iterable[Mapping[str, Any]], stage: str, key: str) -> dict[str, str]:
    last_rows = {str(row.get(key)): row for row in stage_rows if row.get("stage") == stage}
    return {
        key_value: str(row.get("detail") or "")
        for key_value, row in last_rows.items()
        if row.get("outcome") == OUTCOME_STOPPED
    }


def _holds_its_card(record: CardParkingState, now: float) -> bool:
    return record.attempts >= DEFAULT_CARD_MAX_ATTEMPTS or now < record.backoff_until


def _parked_resume_reasons(records_path: Path, held_cards: Iterable[str]) -> list[str]:
    try:
        resumes = read_resume_records(records_path)
    except ResumeRecordsUnreadable:
        return []
    records = [resumes.get(card_id) for card_id in held_cards]
    return [record.reason for record in records if record is not None and record.state == RESUME_PARKED]


def _slots_with_refused_launch(ledger_rows: Iterable[Mapping[str, Any]], now: float) -> set[str]:
    last_launch_outcome = {
        str(row.get("slot_id")): row.get("outcome")
        for row in ledger_rows
        if row.get("kind") == LAUNCH_ROW and row.get("timestamp") == now
    }
    return {slot_id for slot_id, outcome in last_launch_outcome.items() if outcome == FAILED_OUTCOME}


def refusal_texts_for_pass(
    refused_cards: Mapping[str, str],
    without_cause: Sequence[str],
    stage_rows: Iterable[Mapping[str, Any]],
    ledger_rows: Iterable[Mapping[str, Any]],
    now: float,
) -> dict[str, str]:
    rows = tuple(stage_rows)
    # why: a refusal repeated from an earlier check writes no new row, and that check can have run on another
    # why: slot, so the readiness text is the last one of the refused card, with no time filter
    readiness_details = _stopped_details(rows, STAGE_READINESS, "card_id")
    launch_details = _stopped_details([row for row in rows if row.get("timestamp") == now], STAGE_LAUNCH, "slot_id")
    refused_launch = _slots_with_refused_launch(ledger_rows, now) if without_cause else set()
    texts = {
        slot_id: readiness_details[card_id]
        for slot_id, card_id in refused_cards.items()
        if card_id in readiness_details
    }
    texts.update({slot_id: launch_details.get(slot_id, "") for slot_id in without_cause if slot_id in refused_launch})
    return texts


def parked_details_for_pass(
    held_cards: Sequence[str],
    parking_stores: Sequence[SlotCardParking],
    state_dir: Path,
    now: float,
) -> tuple[str, ...]:
    stored = [store.load() for store in parking_stores]
    held = [records.get(card_id) for card_id in held_cards for records in stored]
    details = [record.detail for record in held if record is not None and _holds_its_card(record, now)]
    # why: a refused resume parks its card at once in the resume records, where the refusal text is the reason
    return (*details, *_parked_resume_reasons(state_dir / SLOT_RESUMES_FILE, held_cards))


def waiting_starts(
    metric_rows: Iterable[Mapping[str, Any]],
    exited: Iterable[str],
    since: float,
    pass_wall: float,
) -> dict[str, float]:
    starts = dict.fromkeys(exited, since)
    for row in metric_rows:
        slot_id, started_at, ended_at = str(row.get("slot_id")), row.get("started_at"), row.get("ended_at")
        if row.get("kind") != STAGE_ATTEMPT_ROW or slot_id not in starts:
            continue
        if not isinstance(started_at, int | float) or not isinstance(ended_at, int | float):
            continue
        # why: a zero-length attempt row means a restart lost the launch time; a non-zero row settled on this pass
        # why: covers the pass even when a backward wall-clock step made ended_at < started_at
        if ended_at != started_at:
            if float(ended_at) == pass_wall:
                starts[slot_id] = pass_wall
            elif float(ended_at) > starts[slot_id] and starts[slot_id] != pass_wall:
                starts[slot_id] = float(ended_at)
    return starts
