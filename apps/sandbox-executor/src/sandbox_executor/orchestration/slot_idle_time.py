from __future__ import annotations

import json
import logging
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from sandbox_executor.orchestration.launch_ledger import IdleRecord, LaunchLedger
from sandbox_executor.orchestration.slot_card_parking import SlotCardParking
from sandbox_executor.orchestration.slot_exit_settlement import record_busy_slots
from sandbox_executor.orchestration.slot_idle_causes import (
    ALL_CARDS_PARKED,
    READINESS_REFUSED,
    FreeSlotEvidence,
    free_slot_cause,
    parked_details_for_pass,
    refusal_texts_for_pass,
    waiting_starts,
)
from sandbox_executor.orchestration.slot_launch_refusal import LAUNCH_REFUSALS_DIR
from sandbox_executor.orchestration.slot_running_time import (
    MEASURING_ERRORS,
    ClockSource,
    SlotInterval,
    SlotObservation,
    closed_slot_intervals,
    elapsed_between,
    parsed_observation,
    record_intervals_safely,
    replace_observation_safely,
)
from sandbox_executor.orchestration.slot_stage_budgets import METRICS_FILE
from sandbox_executor.orchestration.slot_stage_runner import STAGE_LOG_FILE, StageLog
from sandbox_executor.orchestration.slot_status_view import closed_slot_ids
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.stage_metrics import OrchestratorGap, SlotMissingInterval, StageMetricsLog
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


def _exited_slots(previous: SlotObservation, current: SlotObservation, launched: Collection[str]) -> list[str]:
    return [
        slot_id
        for slot_id in previous.running
        if slot_id in current.idle or slot_id in current.disabled or slot_id in launched
    ]


@dataclass
class _FailureState:
    failed_at: float
    failed_mono: float | None
    last_attempt_at: float
    last_attempt_mono: float | None
    unwritten_from: float | None = None
    unwritten_mono: float | None = None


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
        self._failure: _FailureState | None = None
        self._pass_start_mono: float | None = None
        self._pass_start_failed = False
        self._last_in_process_observation: SlotObservation | None = None

    def begin_pass(self) -> None:
        self._pass_start_mono = None
        self._pass_start_failed = False
        if self._clocks is None:
            return
        try:
            self._pass_start_mono = self._clocks.read_monotonic()
        except MEASURING_ERRORS:
            _LOGGER.exception("slot time measurement failed")
            self._pass_start_failed = True

    def observe(self, slot_pass: SlotPass, ledger: LaunchLedger, now: float) -> None:
        if self._pass_start_failed:
            self._pass_start_failed = False
            self._record_measuring_failure(now)
            return
        try:
            self._observe_inner(slot_pass, ledger, now)
        except MEASURING_ERRORS:
            _LOGGER.exception("slot time measurement failed")
            self._record_measuring_failure(now)

    def _record_measuring_failure(self, now: float) -> None:
        if self._failure is not None:
            self._failure.last_attempt_at = now
            self._failure.last_attempt_mono = self._pass_start_mono
            return
        last = self._last_in_process_observation
        failed_at = last.pass_time if last is not None else now
        failed_mono = last.monotonic_time if last is not None else self._pass_start_mono
        self._failure = _FailureState(failed_at, failed_mono, now, self._pass_start_mono)

    def _observe_inner(self, slot_pass: SlotPass, ledger: LaunchLedger, now: float) -> None:
        current = self._observation(slot_pass, ledger, now)
        previous, corrupt_previous = self._previous_observation()
        if self._failure is not None:
            self._recover_observation_failure(current, self._failure)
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
            starts = waiting_starts(rows, exited, previous.pass_time, current.pass_time)
            intervals = closed_slot_intervals(
                previous, current, starts, self._allowed_gap_seconds, same_process=same_process
            )
            current = self._record_pass_intervals(previous, current, intervals)
        # why: the rows go first, so a crash before this write can only repeat rows, which the summary counts once
        if replace_observation_safely(self._observation_path, current):
            self._last_in_process_observation = current
        else:
            self._failure = _FailureState(
                current.pass_time,
                current.monotonic_time,
                current.pass_time,
                current.monotonic_time,
                current.failed_intervals_from,
                current.failed_intervals_mono,
            )
            marker = [
                SlotMissingInterval(slot_id, current.pass_time, current.pass_time, "observation_write_failed", 0.0)
                for slot_id in sorted({*current.idle, *current.running})
            ]
            record_intervals_safely(self._metrics, marker)

    def _recovery_intervals(self, current: SlotObservation, failure: _FailureState) -> list[SlotInterval]:
        intervals: list[SlotInterval] = []
        active_slots = sorted({*current.idle, *current.running})
        if failure.unwritten_from is not None:
            unwritten = elapsed_between(
                failure.unwritten_from, failure.unwritten_mono, failure.failed_at, failure.failed_mono
            )
            if unwritten > 0.0:
                intervals.extend(
                    SlotMissingInterval(
                        slot_id, failure.unwritten_from, failure.failed_at, "metrics_write_failed", unwritten
                    )
                    for slot_id in active_slots
                )
        since_last = elapsed_between(
            failure.last_attempt_at, failure.last_attempt_mono, current.pass_time, current.monotonic_time
        )
        if since_last > self._allowed_gap_seconds:
            missing_elapsed = elapsed_between(
                failure.failed_at, failure.failed_mono, failure.last_attempt_at, failure.last_attempt_mono
            )
            if missing_elapsed > 0.0:
                intervals.extend(
                    SlotMissingInterval(
                        slot_id, failure.failed_at, failure.last_attempt_at, "observation_write_failed", missing_elapsed
                    )
                    for slot_id in active_slots
                )
            intervals.append(OrchestratorGap(failure.last_attempt_at, current.pass_time, gap_seconds=since_last))
            return intervals
        total_elapsed = elapsed_between(
            failure.failed_at, failure.failed_mono, current.pass_time, current.monotonic_time
        )
        if total_elapsed > 0.0:
            intervals.extend(
                SlotMissingInterval(
                    slot_id, failure.failed_at, current.pass_time, "observation_write_failed", total_elapsed
                )
                for slot_id in active_slots
            )
        return intervals

    def _recover_observation_failure(self, current: SlotObservation, failure: _FailureState) -> None:
        recorded = record_intervals_safely(self._metrics, self._recovery_intervals(current, failure))
        failed_from = failure.unwritten_from if failure.unwritten_from is not None else failure.failed_at
        failed_mono = failure.unwritten_mono if failure.unwritten_from is not None else failure.failed_mono
        updated = (
            current
            if recorded
            else replace(current, failed_intervals_from=failed_from, failed_intervals_mono=failed_mono)
        )
        if replace_observation_safely(self._observation_path, updated):
            self._failure = None
            self._last_in_process_observation = updated
        elif recorded:
            self._failure = _FailureState(
                current.pass_time, current.monotonic_time, current.pass_time, current.monotonic_time
            )
        else:
            failure.last_attempt_at = current.pass_time
            failure.last_attempt_mono = current.monotonic_time

    def _record_pass_intervals(
        self,
        previous: SlotObservation,
        current: SlotObservation,
        intervals: Sequence[SlotInterval],
    ) -> SlotObservation:
        prior_from, prior_mono = previous.failed_intervals_from, previous.failed_intervals_mono
        if prior_from is not None:
            unwritten = elapsed_between(prior_from, prior_mono, previous.pass_time, previous.monotonic_time)
            if unwritten <= 0.0:
                prior_from = prior_mono = None
            else:
                slots = sorted({*previous.idle, *previous.running, *current.idle, *current.running})
                prior_missing = [
                    SlotMissingInterval(slot_id, prior_from, previous.pass_time, "metrics_write_failed", unwritten)
                    for slot_id in slots
                ]
                if record_intervals_safely(self._metrics, prior_missing):
                    prior_from = prior_mono = None
        if not record_intervals_safely(self._metrics, intervals):
            failed_from = prior_from if prior_from is not None else previous.pass_time
            failed_mono = prior_mono if prior_from is not None else previous.monotonic_time
            return replace(current, failed_intervals_from=failed_from, failed_intervals_mono=failed_mono)
        if prior_from is not None:
            return replace(current, failed_intervals_from=prior_from, failed_intervals_mono=prior_mono)
        return current

    def _pass_clock_snapshot(self) -> tuple[float, float | None, float | None, str | None]:
        ended_at = self._clock()
        mono_ended = self._clocks.read_monotonic() if self._clocks is not None else None
        mono_start = mono_ended if self._pass_start_mono is None else self._pass_start_mono
        self._pass_start_mono = None
        boot = self._clocks.read_boot_id() if self._clocks is not None else None
        return ended_at, mono_start, mono_ended, boot

    def _observation(self, slot_pass: SlotPass, ledger: LaunchLedger, now: float) -> SlotObservation:
        enabled_rows = tuple(row for row in slot_pass.rows if row.enabled)
        closed = closed_slot_ids(enabled_rows, self._state_dir)
        free = [row.slot_id for row in enabled_rows if row.slot_id not in slot_pass.running]
        open_free = [slot_id for slot_id in free if slot_id not in closed]
        refusals = self._refusal_texts(open_free, slot_pass, ledger, now)
        has_parked = any(slot_pass.idle.get(slot_id) == ALL_CARDS_PARKED for slot_id in open_free)
        parked_details = (
            parked_details_for_pass(slot_pass.held_cards, self._parking_stores, self._state_dir, now)
            if has_parked
            else ()
        )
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
        ended_at, mono_start, mono_ended, boot = self._pass_clock_snapshot()
        return SlotObservation(now, ended_at, idle, running, mono_start, mono_ended, boot, None, disabled)

    def _refusal_texts(
        self, open_free: Sequence[str], slot_pass: SlotPass, ledger: LaunchLedger, now: float
    ) -> dict[str, str]:
        readiness_refused = {slot_id for slot_id in open_free if slot_pass.idle.get(slot_id) == READINESS_REFUSED}
        without_cause = [slot_id for slot_id in open_free if slot_id not in slot_pass.idle]
        if not readiness_refused and not without_cause:
            return {}
        refused_cards = {
            slot_id: card_id
            for slot_id, card_id in slot_pass.readiness_refused_cards.items()
            if slot_id in readiness_refused
        }
        return refusal_texts_for_pass(refused_cards, without_cause, self._stage_log.rows(), ledger.rows(), now)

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
