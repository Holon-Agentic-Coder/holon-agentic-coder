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
    ClockSource,
    SlotInterval,
    SlotObservation,
    align_observation,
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
    ORCHESTRATOR_GAP_ROW,
    SLOT_IDLE_ROW,
    SLOT_MISSING_ROW,
    SLOT_RUNNING_ROW,
    STAGE_ATTEMPT_ROW,
    SlotMissingInterval,
    StageMetricsLog,
)
from sandbox_executor.orchestration.work_queue import WorkEntry

OBSERVATION_FILE = "slot-idle-observations.json"
# why: the wake listener can wait two poll intervals when its hub reader ends, and the work of a pass comes on top
ALLOWED_GAP_POLL_INTERVALS = 3.0
_SLOT_TIME_ROW_KINDS = frozenset({SLOT_IDLE_ROW, SLOT_RUNNING_ROW, SLOT_MISSING_ROW, ORCHESTRATOR_GAP_ROW})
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
    return [slot_id for slot_id in previous.running if slot_id in current.idle or slot_id in launched]


def _waiting_starts(
    metric_rows: Iterable[Mapping[str, Any]],
    exited: Iterable[str],
    since: float,
    pass_wall: float,
    pass_effective: float,
) -> dict[str, float]:
    starts = dict.fromkeys(exited, since)
    for row in metric_rows:
        slot_id, started_at, ended_at = str(row.get("slot_id")), row.get("started_at"), row.get("ended_at")
        if row.get("kind") != STAGE_ATTEMPT_ROW or slot_id not in starts:
            continue
        if not isinstance(started_at, int | float) or not isinstance(ended_at, int | float):
            continue
        # why: the attempt row of an exited flow counts the time up to the pass that settled it, so the slot waits
        # why: only after that; a row with no length counts nothing, as when a restart lost the launch time
        if ended_at > started_at:
            settled_at = pass_effective if float(ended_at) == pass_wall else float(ended_at)
            starts[slot_id] = max(starts[slot_id], settled_at)
    return starts


def _latest_slot_time_end(metric_rows: Iterable[Mapping[str, Any]]) -> float | None:
    latest: float | None = None
    for row in metric_rows:
        if row.get("kind") not in _SLOT_TIME_ROW_KINDS:
            continue
        ended_at = row.get("ended_at")
        if isinstance(ended_at, int | float) and not isinstance(ended_at, bool):
            value = float(ended_at)
            latest = value if latest is None else max(latest, value)
    return latest


def _observation_time(observation: SlotObservation) -> float:
    return observation.effective_time if observation.effective_time is not None else observation.pass_time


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

    def observe(self, slot_pass: SlotPass, ledger: LaunchLedger, now: float) -> None:
        current = self._observation(slot_pass, ledger, now)
        previous = self._previous_observation()
        failed_obs_at = self._failed_observation_time(previous)
        if failed_obs_at is not None:
            self._recover_observation_failure(previous, current, failed_obs_at)
            return
        aligned_current = current
        if previous is not None:
            aligned_pass = align_observation(previous, current)
            exited = _exited_slots(previous, current, slot_pass.launched)
            # why: an exit is rare, so the metrics log is read only in a pass that found one
            waiting_starts = _waiting_starts(
                self._metrics.rows() if exited else (),
                exited,
                aligned_pass.previous_start,
                current.pass_time,
                aligned_pass.current_start,
            )
            aligned_current, intervals = closed_slot_intervals(
                previous, current, waiting_starts, self._allowed_gap_seconds
            )
            aligned_current = self._record_pass_intervals(
                previous, aligned_current, aligned_pass.previous_start, intervals
            )
        # why: the rows go first, so a crash before this write can only repeat rows, which the summary counts once
        if not replace_observation_safely(self._observation_path, aligned_current):
            self._observation_failed_at = (
                aligned_current.failed_intervals_from
                if aligned_current.failed_intervals_from is not None
                else _observation_time(aligned_current)
            )

    def _failed_observation_time(self, previous: SlotObservation | None) -> float | None:
        if self._observation_failed_at is not None:
            return self._observation_failed_at
        if previous is None:
            return None
        latest_end = _latest_slot_time_end(self._metrics.rows())
        if latest_end is not None and latest_end > _observation_time(previous):
            return latest_end
        return None

    def _recover_observation_failure(
        self, previous: SlotObservation | None, current: SlotObservation, failed_at: float
    ) -> None:
        aligned = align_observation(previous, current).observation if previous is not None else current
        current_time = _observation_time(aligned)
        missing = [
            SlotMissingInterval(slot_id, failed_at, current_time, "observation_write_failed")
            for slot_id in sorted({*aligned.idle, *aligned.running})
            if current_time > failed_at
        ]
        recorded = record_intervals_safely(self._metrics, missing)
        if not recorded:
            aligned = replace(aligned, failed_intervals_from=failed_at)
        if replace_observation_safely(self._observation_path, aligned):
            self._observation_failed_at = None
        elif recorded:
            self._observation_failed_at = current_time
        else:
            self._observation_failed_at = failed_at

    def _record_pass_intervals(
        self,
        previous: SlotObservation,
        aligned_current: SlotObservation,
        previous_start: float,
        intervals: Sequence[SlotInterval],
    ) -> SlotObservation:
        prior_failed_from = previous.failed_intervals_from
        if prior_failed_from is not None and previous_start > prior_failed_from:
            slots = sorted({*previous.idle, *previous.running, *aligned_current.idle, *aligned_current.running})
            prior_missing = [
                SlotMissingInterval(slot_id, prior_failed_from, previous_start, "metrics_write_failed")
                for slot_id in slots
            ]
            if record_intervals_safely(self._metrics, prior_missing):
                prior_failed_from = None
        recorded = record_intervals_safely(self._metrics, intervals)
        if not recorded:
            failed_from = prior_failed_from if prior_failed_from is not None else previous_start
            return replace(aligned_current, failed_intervals_from=failed_from)
        if prior_failed_from is not None:
            return replace(aligned_current, failed_intervals_from=prior_failed_from)
        return aligned_current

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
        ended_at = self._clock()
        mono_ended = (
            self._clocks.monotonic() if self._clocks is not None and self._clocks.monotonic is not None else None
        )
        pass_work = max(0.0, ended_at - now)
        mono_start = None if mono_ended is None else mono_ended - pass_work
        boot = self._clocks.boot_id() if self._clocks is not None else None
        return replace(
            SlotObservation(now, ended_at, idle, running),
            monotonic_time=mono_start,
            monotonic_ended_at=mono_ended,
            effective_time=now,
            effective_ended_at=max(now, ended_at),
            boot_id=boot,
        )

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
        return parsed_observation(raw)


def record_slot_pass(ledger: LaunchLedger, idle_time: SlotIdleTime | None, slot_pass: SlotPass, now: float) -> None:
    try:
        for slot_id, cause in slot_pass.idle.items():
            ledger.append_row(IdleRecord(slot_id, cause, now).to_row())
        record_busy_slots(ledger, slot_pass.running, now)
    except OSError as exc:
        _LOGGER.warning("failed to record slot pass ledger rows: %s", exc)
    if idle_time is not None:
        idle_time.observe(slot_pass, ledger, now)
