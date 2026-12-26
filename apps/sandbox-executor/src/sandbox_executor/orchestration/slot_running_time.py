from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from sandbox_executor.orchestration.slot_gate import replace_state_file
from sandbox_executor.orchestration.slot_idle_causes import AWAITING_NEXT_PASS, documented_cause
from sandbox_executor.orchestration.stage_metrics import (
    CLOCK_STEP_FIELD,
    ORCHESTRATOR_GAP_ROW,
    SLOT_DISABLED_ROW,
    SLOT_IDLE_ROW,
    SLOT_MISSING_ROW,
    SLOT_RUNNING_ROW,
    OrchestratorGap,
    SlotDisabledInterval,
    SlotIdleInterval,
    SlotMissingInterval,
    SlotRunningInterval,
    StageMetricsLog,
)

_BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")
_LOGGER = logging.getLogger(__name__)
# why: the measuring boundary names every built-in error family instead of a broad except Exception
MEASURING_ERRORS = (OSError, RuntimeError, ValueError, TypeError, LookupError, AttributeError, ArithmeticError)
SlotInterval = SlotIdleInterval | SlotRunningInterval | SlotDisabledInterval | OrchestratorGap | SlotMissingInterval
_ROW_DURATION_FIELDS: dict[str, str] = {
    SLOT_IDLE_ROW: "idle_seconds",
    SLOT_RUNNING_ROW: "running_seconds",
    SLOT_MISSING_ROW: "missing_seconds",
    SLOT_DISABLED_ROW: "disabled_seconds",
    ORCHESTRATOR_GAP_ROW: "gap_seconds",
}
_STEP_TOLERANCE = 1e-6


def boottime_clock() -> float:
    if hasattr(time, "CLOCK_BOOTTIME"):
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    return time.monotonic()


def current_boot_id() -> str | None:
    try:
        value = _BOOT_ID_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value or None


@dataclass(frozen=True)
class ClockSource:
    wall: Callable[[], float]
    monotonic: Callable[[], float] | None = None
    boot_id: Callable[[], str | None] | None = None

    def read_boot_id(self) -> str | None:
        if self.boot_id is not None:
            return self.boot_id()
        return current_boot_id()

    def read_monotonic(self) -> float | None:
        return self.monotonic() if self.monotonic is not None else None


@dataclass(frozen=True)
class SlotObservation:
    pass_time: float
    pass_ended_at: float
    idle: dict[str, str]
    running: dict[str, str]
    monotonic_time: float | None = None
    monotonic_ended_at: float | None = None
    boot_id: str | None = None
    failed_intervals_from: float | None = None
    disabled: tuple[str, ...] = ()
    failed_intervals_mono: float | None = None


@dataclass(frozen=True)
class PassElapsed:
    elapsed: float
    gap_elapsed: float
    comparable: bool
    boot_unverified: bool = False


def _text_map(raw: object) -> dict[str, str] | None:
    return {str(key): str(value) for key, value in raw.items()} if isinstance(raw, dict) else None


def _text_tuple(raw: object) -> tuple[str, ...]:
    return tuple(str(item) for item in raw) if isinstance(raw, list | tuple) else ()


def _optional_float(raw: Mapping[str, object], key: str) -> float | None:
    value = raw.get(key)
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _optional_str(raw: Mapping[str, object], key: str) -> str | None:
    value = raw.get(key)
    return value if isinstance(value, str) else None


def parsed_observation(raw: object) -> SlotObservation | None:
    if not isinstance(raw, dict):
        return None
    pass_time, pass_ended_at = raw.get("pass_time"), raw.get("pass_ended_at")
    idle, running = _text_map(raw.get("idle")), _text_map(raw.get("running"))
    if not isinstance(pass_time, int | float) or not isinstance(pass_ended_at, int | float):
        return None
    if idle is None or running is None:
        return None
    documented = {slot_id: documented_cause(cause) for slot_id, cause in idle.items()}
    return SlotObservation(
        pass_time=float(pass_time),
        pass_ended_at=float(pass_ended_at),
        idle=documented,
        running=running,
        monotonic_time=_optional_float(raw, "monotonic_time"),
        monotonic_ended_at=_optional_float(raw, "monotonic_ended_at"),
        boot_id=_optional_str(raw, "boot_id"),
        failed_intervals_from=_optional_float(raw, "failed_intervals_from"),
        disabled=_text_tuple(raw.get("disabled")),
        failed_intervals_mono=_optional_float(raw, "failed_intervals_mono"),
    )


def elapsed_between(start_wall: float, start_mono: float | None, end_wall: float, end_mono: float | None) -> float:
    if start_mono is not None and end_mono is not None:
        mono_delta = end_mono - start_mono
        if mono_delta >= 0.0:
            return mono_delta
    return max(0.0, end_wall - start_wall)


def _previous_pass_work(previous: SlotObservation) -> float:
    if previous.monotonic_time is not None and previous.monotonic_ended_at is not None:
        return max(0.0, previous.monotonic_ended_at - previous.monotonic_time)
    return max(0.0, previous.pass_ended_at - previous.pass_time)


def measure_pass_elapsed(
    previous: SlotObservation,
    current: SlotObservation,
    allowed_gap_seconds: float,
    *,
    same_process: bool = False,
) -> PassElapsed:
    wall_elapsed = current.pass_time - previous.pass_time
    wall_gap = current.pass_time - previous.pass_ended_at
    if previous.monotonic_time is None or current.monotonic_time is None:
        return PassElapsed(wall_elapsed, wall_gap, comparable=wall_elapsed >= 0.0)
    prev_mono_end = previous.monotonic_ended_at if previous.monotonic_ended_at is not None else previous.monotonic_time
    mono_elapsed = current.monotonic_time - previous.monotonic_time
    mono_gap = max(0.0, current.monotonic_time - prev_mono_end)
    same_boot = previous.boot_id is not None and previous.boot_id == current.boot_id
    if (same_process or same_boot) and mono_elapsed >= 0.0:
        return PassElapsed(mono_elapsed, mono_gap, comparable=True)
    if previous.boot_id is None or current.boot_id is None:
        if mono_elapsed >= 0.0 and abs(wall_elapsed - mono_elapsed) <= max(allowed_gap_seconds, 1.0):
            return PassElapsed(mono_elapsed, mono_gap, comparable=True)
        return PassElapsed(wall_elapsed, wall_gap, comparable=False, boot_unverified=True)
    return PassElapsed(wall_elapsed, wall_gap, comparable=False)


def _running_slot_intervals(
    slot_id: str,
    entry_id: str,
    bounds: tuple[float, float],
    duration: float,
    wait_start: float | None,
) -> list[SlotInterval]:
    start, end = bounds
    if duration <= 0.0:
        return []
    if wait_start is None or wait_start == end:
        return [SlotRunningInterval(slot_id, start, end, entry_id, running_seconds=duration)]
    running_part = max(0.0, min(duration, wait_start - start))
    wait_part = max(0.0, duration - running_part)
    if wait_part <= 0.0:
        return [SlotRunningInterval(slot_id, start, end, entry_id, running_seconds=duration)]
    if running_part <= 0.0:
        return [SlotIdleInterval(slot_id, start, end, AWAITING_NEXT_PASS, idle_seconds=duration)]
    split_wall = start + running_part
    return [
        SlotRunningInterval(slot_id, start, split_wall, entry_id, running_seconds=running_part),
        SlotIdleInterval(slot_id, split_wall, end, AWAITING_NEXT_PASS, idle_seconds=wait_part),
    ]


def _slot_intervals_for_span(
    previous: SlotObservation,
    current: SlotObservation,
    bounds: tuple[float, float],
    duration: float,
    waiting_starts: Mapping[str, float],
) -> list[SlotInterval]:
    if duration <= 0.0:
        return []
    start, end = bounds
    current_enabled = {*current.idle, *current.running}
    intervals: list[SlotInterval] = []
    for slot_id in sorted({*previous.idle, *previous.running, *previous.disabled}):
        if slot_id in previous.idle:
            if slot_id in current_enabled:
                intervals.append(SlotIdleInterval(slot_id, start, end, previous.idle[slot_id], idle_seconds=duration))
            else:
                intervals.append(SlotDisabledInterval(slot_id, start, end, disabled_seconds=duration))
        elif slot_id in previous.running:
            wait = waiting_starts.get(slot_id)
            intervals.extend(_running_slot_intervals(slot_id, previous.running[slot_id], bounds, duration, wait))
        elif slot_id in previous.disabled:
            intervals.append(SlotDisabledInterval(slot_id, start, end, disabled_seconds=duration))
    return intervals


def _incomparable_intervals(
    previous: SlotObservation,
    current: SlotObservation,
    measured: PassElapsed,
    allowed_gap_seconds: float,
) -> list[SlotInterval]:
    if measured.gap_elapsed > allowed_gap_seconds:
        intervals = _slot_intervals_for_span(
            previous, current, (previous.pass_time, previous.pass_ended_at), _previous_pass_work(previous), {}
        )
        intervals.append(OrchestratorGap(previous.pass_ended_at, current.pass_time, gap_seconds=measured.gap_elapsed))
        return intervals
    active_slots = sorted({*previous.idle, *previous.running})
    if measured.elapsed > 0.0:
        reason = "boot_unverified" if measured.boot_unverified else "clock_incomparable"
        return [
            SlotMissingInterval(slot_id, previous.pass_time, current.pass_time, reason, measured.elapsed)
            for slot_id in active_slots
        ]
    return [
        SlotMissingInterval(slot_id, previous.pass_time, previous.pass_time, "clock_incomparable", missing_seconds=0.0)
        for slot_id in active_slots
    ]


def closed_slot_intervals(
    previous: SlotObservation,
    current: SlotObservation,
    waiting_starts: Mapping[str, float],
    allowed_gap_seconds: float,
    *,
    same_process: bool = False,
) -> list[SlotInterval]:
    measured = measure_pass_elapsed(previous, current, allowed_gap_seconds, same_process=same_process)
    if not measured.comparable:
        return _incomparable_intervals(previous, current, measured, allowed_gap_seconds)
    if measured.gap_elapsed > allowed_gap_seconds:
        intervals = _slot_intervals_for_span(
            previous, current, (previous.pass_time, previous.pass_ended_at), _previous_pass_work(previous), {}
        )
        if measured.gap_elapsed > 0.0:
            intervals.append(
                OrchestratorGap(previous.pass_ended_at, current.pass_time, gap_seconds=measured.gap_elapsed)
            )
        return intervals
    return _slot_intervals_for_span(
        previous, current, (previous.pass_time, current.pass_time), measured.elapsed, waiting_starts
    )


def record_intervals_safely(metrics_log: StageMetricsLog, intervals: Sequence[SlotInterval]) -> bool:
    all_recorded = True
    for interval in intervals:
        try:
            metrics_log.record(interval)
        except MEASURING_ERRORS as exc:
            all_recorded = False
            _LOGGER.exception("failed to record slot metrics interval: %s", exc)
    return all_recorded


def replace_observation_safely(path: Path, observation: SlotObservation) -> bool:
    try:
        replace_state_file(path, json.dumps(asdict(observation), sort_keys=True))
    except MEASURING_ERRORS as exc:
        _LOGGER.exception("failed to write slot observation file %s: %s", path, exc)
        return False
    return True


def _row_bounds_and_duration(row: Mapping[str, Any]) -> tuple[float, float, float] | None:
    duration_field = _ROW_DURATION_FIELDS.get(str(row.get("kind", "")))
    if duration_field is None:
        return None
    start, end = _optional_float(row, "started_at"), _optional_float(row, "ended_at")
    if start is None or end is None:
        return None
    duration = _optional_float(row, duration_field)
    return start, end, max(0.0, end - start if duration is None else duration)


def project_slot_time_rows(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    projected = list(rows)
    cumulative_shift = 0.0
    pending_end: float | None = None
    pending_step = 0.0
    split_head: tuple[str, float] | None = None
    for index in range(len(rows) - 1, -1, -1):
        row = rows[index]
        parsed = _row_bounds_and_duration(row)
        if parsed is None:
            continue
        start, end, duration = parsed
        step = _optional_float(row, CLOCK_STEP_FIELD)
        if step is not None and abs(step) > _STEP_TOLERANCE:
            if pending_end is not None and end != pending_end:
                cumulative_shift += pending_step
            pending_end, pending_step = end, step
            split_head = (
                (str(row.get("slot_id", "")), start)
                if row.get("kind") == SLOT_IDLE_ROW and row.get("idle_cause") == AWAITING_NEXT_PASS
                else None
            )
            new_end = end + cumulative_shift
            projected[index] = {**row, "started_at": new_end - duration, "ended_at": new_end}
        elif (
            pending_end is not None
            and split_head is not None
            and row.get("kind") == SLOT_RUNNING_ROW
            and (str(row.get("slot_id", "")), end) == split_head
        ):
            split_head = None
            shift = cumulative_shift + pending_step
            projected[index] = {**row, "started_at": start + shift, "ended_at": end + shift}
        else:
            if pending_end is not None:
                cumulative_shift += pending_step
                pending_end, pending_step = None, 0.0
            split_head = None
            if cumulative_shift != 0.0:
                projected[index] = {**row, "started_at": start + cumulative_shift, "ended_at": end + cumulative_shift}
    return projected
