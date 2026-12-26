from __future__ import annotations

import json
import logging
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from sandbox_executor.orchestration.launch_ledger import FAILED_OUTCOME, LAUNCH_ROW, IdleRecord, LaunchLedger
from sandbox_executor.orchestration.slot_card_parking import (
    DEFAULT_CARD_MAX_ATTEMPTS,
    CardParkingState,
    SlotCardParking,
)
from sandbox_executor.orchestration.slot_exit_settlement import record_busy_slots
from sandbox_executor.orchestration.slot_idle_causes import (
    ALL_CARDS_PARKED,
    READINESS_REFUSED,
    FreeSlotEvidence,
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
from sandbox_executor.orchestration.slot_running_time import (
    MEASURING_ERRORS,
    ClockSource,
    SlotInterval,
    SlotObservation,
    closed_slot_intervals,
    parsed_observation,
    record_intervals_safely,
    replace_observation_safely,
)
from sandbox_executor.orchestration.slot_stage_budgets import METRICS_FILE
from sandbox_executor.orchestration.slot_stage_runner import STAGE_LOG_FILE, StageLog
from sandbox_executor.orchestration.slot_status_view import closed_slot_ids
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.stage_metrics import (
    STAGE_ATTEMPT_ROW,
    OrchestratorGap,
    SlotMissingInterval,
    StageMetricsLog,
)
from sandbox_executor.orchestration.work_queue import WorkEntry

OBSERVATION_FILE = "slot-idle-observations.json"
# why: the wake listener can wait two poll intervals when its hub reader ends, and the work of a pass comes on top
ALLOWED_GAP_POLL_INTERVALS = 3.0
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class SlotPass:
    rows: tuple[SlotRow, ...]
    running: Mapping[str, WorkEntry]
    idle: Mapping[str, str]
    skipped: Sequence[tuple[str, str]]
    launched: Mapping[str, str]
    readiness_refused_cards: Mapping[str, str] = field(default_factory=dict)
    held_cards: Sequence[str] = ()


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


def _exited_slots(previous: SlotObservation, current: SlotObservation, launched: Collection[str]) -> list[str]:
    return [
        slot_id
        for slot_id in previous.running
        if slot_id in current.idle or slot_id in current.disabled or slot_id in launched
    ]


def _waiting_starts(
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


class SlotIdleTime:
    def __init__(
        self,
        state_dir: str | Path,
        poll_seconds: float,
        clock: Callable[[], float],
        *,
        clocks: ClockSource | None = None,
    ) -> None:
        self._state_dir = Path(state_dir)
        self._allowed_gap_seconds = ALLOWED_GAP_POLL_INTERVALS * poll_seconds
        self._clock = clock
        self._clocks = clocks
        self._metrics = StageMetricsLog(self._state_dir / METRICS_FILE)
        self._stage_log = StageLog(self._state_dir / STAGE_LOG_FILE)
        self._observation_path = self._state_dir / OBSERVATION_FILE
        self._parking_stores = (
            SlotCardParking(self._state_dir),
            SlotCardParking(self._state_dir / LAUNCH_REFUSALS_DIR),
        )
        self._observation_failed_at: float | None = None
        self._observation_failed_mono: float | None = None
        self._unwritten_intervals_from: float | None = None
        self._last_in_process_observation: SlotObservation | None = None

    def observe(self, slot_pass: SlotPass, ledger: LaunchLedger, now: float) -> None:
        try:
            self._observe_inner(slot_pass, ledger, now)
        except MEASURING_ERRORS:
            _LOGGER.exception("slot time measurement failed")
            if self._observation_failed_at is None:
                last = self._last_in_process_observation
                self._observation_failed_at = last.pass_time if last is not None else now
                self._observation_failed_mono = last.monotonic_time if last is not None else None

    def _mark_observation_failed(self, current: SlotObservation, *, unwritten_from: float | None = None) -> None:
        self._observation_failed_at = current.pass_time
        self._observation_failed_mono = current.monotonic_time
        self._unwritten_intervals_from = unwritten_from

    def _observe_inner(self, slot_pass: SlotPass, ledger: LaunchLedger, now: float) -> None:
        current = self._observation(slot_pass, ledger, now)
        previous, corrupt_previous = self._previous_observation()
        if self._observation_failed_at is not None:
            self._recover_observation_failure(current, self._observation_failed_at)
            return
        if corrupt_previous:
            missing = [
                SlotMissingInterval(slot_id, current.pass_time, current.pass_time, "observation_unreadable", 0.0)
                for slot_id in sorted({*current.idle, *current.running})
            ]
            record_intervals_safely(self._metrics, missing)
        elif previous is not None:
            same_process = previous == self._last_in_process_observation
            exited = _exited_slots(previous, current, slot_pass.launched)
            # why: an exit is rare, so the metrics log is read only in a pass that found one
            rows = self._metrics.rows() if exited else ()
            waiting_starts = _waiting_starts(rows, exited, previous.pass_time, current.pass_time)
            intervals = closed_slot_intervals(
                previous, current, waiting_starts, self._allowed_gap_seconds, same_process=same_process
            )
            current = self._record_pass_intervals(previous, current, intervals)
        # why: the rows go first, so a crash before this write can only repeat rows, which the summary counts once
        if replace_observation_safely(self._observation_path, current):
            self._last_in_process_observation = current
        else:
            self._mark_observation_failed(current, unwritten_from=current.failed_intervals_from)
            marker = [
                SlotMissingInterval(slot_id, current.pass_time, current.pass_time, "observation_write_failed", 0.0)
                for slot_id in sorted({*current.idle, *current.running})
            ]
            record_intervals_safely(self._metrics, marker)

    def _recovery_elapsed(self, current: SlotObservation, failed_at: float) -> float:
        if self._observation_failed_mono is not None and current.monotonic_time is not None:
            mono_delta = current.monotonic_time - self._observation_failed_mono
            if mono_delta >= 0.0:
                return mono_delta
        return max(0.0, current.pass_time - failed_at)

    def _recover_observation_failure(self, current: SlotObservation, failed_at: float) -> None:
        intervals: list[SlotInterval] = []
        active_slots = sorted({*current.idle, *current.running})
        if self._unwritten_intervals_from is not None and failed_at > self._unwritten_intervals_from:
            unwritten = failed_at - self._unwritten_intervals_from
            intervals.extend(
                SlotMissingInterval(
                    slot_id, self._unwritten_intervals_from, failed_at, "metrics_write_failed", unwritten
                )
                for slot_id in active_slots
            )
        gap_elapsed = self._recovery_elapsed(current, failed_at)
        if gap_elapsed > self._allowed_gap_seconds:
            intervals.append(OrchestratorGap(failed_at, current.pass_time, gap_seconds=gap_elapsed))
        elif gap_elapsed > 0.0:
            intervals.extend(
                SlotMissingInterval(slot_id, failed_at, current.pass_time, "observation_write_failed", gap_elapsed)
                for slot_id in active_slots
            )
        recorded = record_intervals_safely(self._metrics, intervals)
        updated = (
            current if recorded else replace(current, failed_intervals_from=self._unwritten_intervals_from or failed_at)
        )
        if replace_observation_safely(self._observation_path, updated):
            self._observation_failed_at = self._observation_failed_mono = self._unwritten_intervals_from = None
            self._last_in_process_observation = updated
        elif recorded:
            self._mark_observation_failed(current)

    def _record_pass_intervals(
        self,
        previous: SlotObservation,
        current: SlotObservation,
        intervals: Sequence[SlotInterval],
    ) -> SlotObservation:
        prior_failed_from = previous.failed_intervals_from
        if prior_failed_from is not None and previous.pass_time > prior_failed_from:
            slots = sorted({*previous.idle, *previous.running, *current.idle, *current.running})
            unwritten = previous.pass_time - prior_failed_from
            prior_missing = [
                SlotMissingInterval(slot_id, prior_failed_from, previous.pass_time, "metrics_write_failed", unwritten)
                for slot_id in slots
            ]
            if record_intervals_safely(self._metrics, prior_missing):
                prior_failed_from = None
        recorded = record_intervals_safely(self._metrics, intervals)
        if not recorded:
            failed_from = prior_failed_from if prior_failed_from is not None else previous.pass_time
            return replace(current, failed_intervals_from=failed_from)
        if prior_failed_from is not None:
            return replace(current, failed_intervals_from=prior_failed_from)
        return current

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
        running = {slot_id: entry.entry_id for slot_id, entry in slot_pass.running.items()}
        disabled = tuple(
            sorted(row.slot_id for row in slot_pass.rows if not row.enabled and row.slot_id not in slot_pass.running)
        )
        ended_at = self._clock()
        mono = self._clocks.monotonic if self._clocks is not None else None
        mono_ended = mono() if mono is not None else None
        mono_start = None if mono_ended is None else mono_ended - max(0.0, ended_at - now)
        boot = self._clocks.read_boot_id() if self._clocks is not None else None
        return SlotObservation(now, ended_at, idle, running, mono_start, mono_ended, boot, None, disabled)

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

    def _previous_observation(self) -> tuple[SlotObservation | None, bool]:
        try:
            raw = json.loads(self._observation_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None, False
        except (OSError, UnicodeDecodeError, ValueError, RecursionError) as exc:
            _LOGGER.exception("failed to read slot observation file %s: %s", self._observation_path, exc)
            return None, True
        parsed = parsed_observation(raw)
        return (parsed, False) if parsed is not None else (None, True)


def record_slot_pass(ledger: LaunchLedger, idle_time: SlotIdleTime | None, slot_pass: SlotPass, now: float) -> None:
    try:
        for slot_id, cause in slot_pass.idle.items():
            ledger.append_row(IdleRecord(slot_id, cause, now).to_row())
        record_busy_slots(ledger, slot_pass.running, now)
    except MEASURING_ERRORS:
        _LOGGER.exception("failed to record slot pass ledger rows")
    if idle_time is not None:
        idle_time.observe(slot_pass, ledger, now)
