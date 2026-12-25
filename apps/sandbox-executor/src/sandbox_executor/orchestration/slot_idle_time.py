from __future__ import annotations

import json
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from sandbox_executor.orchestration.launch_ledger import FAILED_OUTCOME, LAUNCH_ROW, IdleRecord, LaunchLedger
from sandbox_executor.orchestration.slot_card_parking import (
    DEFAULT_CARD_MAX_ATTEMPTS,
    CardParkingState,
    SlotCardParking,
)
from sandbox_executor.orchestration.slot_exit_settlement import record_busy_slots
from sandbox_executor.orchestration.slot_gate import replace_state_file
from sandbox_executor.orchestration.slot_idle_causes import (
    ALL_CARDS_PARKED,
    AWAITING_NEXT_PASS,
    READINESS_REFUSED,
    FreeSlotEvidence,
    documented_cause,
    free_slot_cause,
)
from sandbox_executor.orchestration.slot_launch_refusal import LAUNCH_REFUSALS_DIR
from sandbox_executor.orchestration.slot_lifecycle import OUTCOME_STOPPED, STAGE_LAUNCH, STAGE_READINESS
from sandbox_executor.orchestration.slot_resume_records import (
    RESUME_PARKED,
    SLOT_RESUMES_FILE,
    ResumeRecordsUnreadable,
    read_resume_records,
)
from sandbox_executor.orchestration.slot_stage_budgets import METRICS_FILE
from sandbox_executor.orchestration.slot_stage_runner import STAGE_LOG_FILE, StageLog
from sandbox_executor.orchestration.slot_status_view import closed_slot_ids
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.stage_metrics import OrchestratorGap, SlotIdleInterval, StageMetricsLog
from sandbox_executor.orchestration.work_queue import WorkEntry

OBSERVATION_FILE = "slot-idle-observations.json"
# why: the wake listener can wait two poll intervals when its hub reader ends, and the work of a pass comes on top
ALLOWED_GAP_POLL_INTERVALS = 3.0


@dataclass(frozen=True)
class SlotPass:
    rows: tuple[SlotRow, ...]
    running: Mapping[str, WorkEntry]
    idle: Mapping[str, str]
    skipped: Sequence[tuple[str, str]]
    launched: Mapping[str, str]
    readiness_refused_cards: Mapping[str, str] = field(default_factory=dict)
    held_cards: Sequence[str] = ()


@dataclass(frozen=True)
class SlotObservation:
    pass_time: float
    pass_ended_at: float
    idle: dict[str, str]
    running: dict[str, str]


def _text_map(raw: object) -> dict[str, str] | None:
    if not isinstance(raw, dict):
        return None
    return {str(key): str(value) for key, value in raw.items()}


def _parsed_observation(raw: object) -> SlotObservation | None:
    if not isinstance(raw, dict):
        return None
    pass_time, pass_ended_at = raw.get("pass_time"), raw.get("pass_ended_at")
    idle, running = _text_map(raw.get("idle")), _text_map(raw.get("running"))
    if not isinstance(pass_time, int | float) or not isinstance(pass_ended_at, int | float):
        return None
    if idle is None or running is None:
        return None
    documented = {slot_id: documented_cause(cause) for slot_id, cause in idle.items()}
    return SlotObservation(float(pass_time), float(pass_ended_at), documented, running)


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


def _interval_cause(
    slot_id: str, previous: SlotObservation, current: SlotObservation, launched: Collection[str]
) -> str | None:
    if slot_id in previous.idle:
        return previous.idle[slot_id]
    # why: the exit moment of a flow is unknown on this clock, so the interval it ended in counts as waiting whole
    if slot_id in previous.running and (slot_id in current.idle or slot_id in launched):
        return AWAITING_NEXT_PASS
    return None


def closed_intervals(
    previous: SlotObservation, current: SlotObservation, launched: Collection[str], allowed_gap_seconds: float
) -> list[SlotIdleInterval | OrchestratorGap]:
    after_gap = current.pass_time - previous.pass_ended_at > allowed_gap_seconds
    idle_end = previous.pass_ended_at if after_gap else current.pass_time
    intervals: list[SlotIdleInterval | OrchestratorGap] = []
    for slot_id in sorted({*current.idle, *current.running}):
        cause = previous.idle.get(slot_id) if after_gap else _interval_cause(slot_id, previous, current, launched)
        if cause is not None and idle_end > previous.pass_time:
            intervals.append(SlotIdleInterval(slot_id, previous.pass_time, idle_end, cause))
    if after_gap:
        intervals.append(OrchestratorGap(previous.pass_ended_at, current.pass_time))
    return intervals


class SlotIdleTime:
    def __init__(self, state_dir: str | Path, poll_seconds: float, clock: Callable[[], float]) -> None:
        self._state_dir = Path(state_dir)
        self._allowed_gap_seconds = ALLOWED_GAP_POLL_INTERVALS * poll_seconds
        self._clock = clock
        self._metrics = StageMetricsLog(self._state_dir / METRICS_FILE)
        self._stage_log = StageLog(self._state_dir / STAGE_LOG_FILE)
        self._observation_path = self._state_dir / OBSERVATION_FILE
        self._parking_stores = (
            SlotCardParking(self._state_dir),
            SlotCardParking(self._state_dir / LAUNCH_REFUSALS_DIR),
        )

    def observe(self, slot_pass: SlotPass, ledger: LaunchLedger, now: float) -> None:
        current = self._observation(slot_pass, ledger, now)
        previous = self._previous_observation()
        if previous is not None:
            for interval in closed_intervals(previous, current, slot_pass.launched, self._allowed_gap_seconds):
                self._metrics.record(interval)
        # why: the rows go first, so a crash before this write can only repeat rows, which the summary counts once
        replace_state_file(self._observation_path, json.dumps(asdict(current), sort_keys=True))

    def _observation(self, slot_pass: SlotPass, ledger: LaunchLedger, now: float) -> SlotObservation:
        enabled_rows = tuple(row for row in slot_pass.rows if row.enabled)
        closed = closed_slot_ids(enabled_rows, self._state_dir)
        free = [row.slot_id for row in enabled_rows if row.slot_id not in slot_pass.running]
        open_free = [slot_id for slot_id in free if slot_id not in closed]
        refusals = self._refusal_texts(open_free, slot_pass, ledger, now)
        parked_details = self._parked_details(open_free, slot_pass, now)
        skip_reasons = tuple(reason for _entry_id, reason in slot_pass.skipped)
        idle = {
            slot_id: free_slot_cause(
                FreeSlotEvidence(
                    slot_id in closed, slot_pass.idle.get(slot_id), skip_reasons, refusals.get(slot_id), parked_details
                )
            )
            for slot_id in free
        }
        running = {
            row.slot_id: slot_pass.running[row.slot_id].entry_id
            for row in enabled_rows
            if row.slot_id in slot_pass.running
        }
        return SlotObservation(now, self._clock(), idle, running)

    def _refusal_texts(
        self, open_free: Sequence[str], slot_pass: SlotPass, ledger: LaunchLedger, now: float
    ) -> dict[str, str]:
        readiness_refused = [slot_id for slot_id in open_free if slot_pass.idle.get(slot_id) == READINESS_REFUSED]
        without_cause = [slot_id for slot_id in open_free if slot_id not in slot_pass.idle]
        if not readiness_refused and not without_cause:
            return {}
        stage_rows = self._stage_log.rows()
        # why: a refusal repeated from an earlier check writes no new row, and that check can have run on another
        # why: slot, so the readiness text is the last one of the refused card, with no time filter
        readiness_details = _stopped_details(stage_rows, STAGE_READINESS, "card_id")
        rows_of_this_pass = [row for row in stage_rows if row.get("timestamp") == now]
        launch_details = _stopped_details(rows_of_this_pass, STAGE_LAUNCH, "slot_id")
        refused_launch = _slots_with_refused_launch(ledger.rows(), now) if without_cause else set()
        texts = {
            slot_id: readiness_details[card_id]
            for slot_id, card_id in slot_pass.readiness_refused_cards.items()
            if slot_id in readiness_refused and card_id in readiness_details
        }
        texts.update(
            {slot_id: launch_details.get(slot_id, "") for slot_id in without_cause if slot_id in refused_launch}
        )
        return texts

    def _parked_details(self, open_free: Sequence[str], slot_pass: SlotPass, now: float) -> tuple[str, ...]:
        if all(slot_pass.idle.get(slot_id) != ALL_CARDS_PARKED for slot_id in open_free):
            return ()
        stored = [store.load() for store in self._parking_stores]
        held = [records.get(card_id) for card_id in slot_pass.held_cards for records in stored]
        details = [record.detail for record in held if record is not None and _holds_its_card(record, now)]
        # why: a refused resume parks its card at once in the resume records, where the refusal text is the reason
        return (*details, *_parked_resume_reasons(self._state_dir / SLOT_RESUMES_FILE, slot_pass.held_cards))

    def _previous_observation(self) -> SlotObservation | None:
        try:
            raw = json.loads(self._observation_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        return _parsed_observation(raw)


def record_slot_pass(ledger: LaunchLedger, idle_time: SlotIdleTime | None, slot_pass: SlotPass, now: float) -> None:
    for slot_id, cause in slot_pass.idle.items():
        ledger.append_row(IdleRecord(slot_id, cause, now).to_row())
    record_busy_slots(ledger, slot_pass.running, now)
    if idle_time is not None:
        idle_time.observe(slot_pass, ledger, now)
