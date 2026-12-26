from __future__ import annotations

import ctypes
import json
import logging
import math
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

import sandbox_executor.orchestration.stage_metrics as sm
from sandbox_executor.orchestration.slot_gate import replace_state_file
from sandbox_executor.orchestration.slot_idle_causes import AWAITING_NEXT_PASS, documented_cause

_BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")
_LOGGER = logging.getLogger(__name__)
# why: the measuring boundary names every built-in error family instead of a broad except Exception
MEASURING_ERRORS = (OSError, RuntimeError, ValueError, TypeError, LookupError, AttributeError, ArithmeticError)
SlotInterval = (
    sm.SlotIdleInterval | sm.SlotRunningInterval | sm.SlotDisabledInterval | sm.OrchestratorGap | sm.SlotMissingInterval
)
_ROW_DURATION_FIELDS = {
    sm.SLOT_IDLE_ROW: "idle_seconds",
    sm.SLOT_RUNNING_ROW: "running_seconds",
    sm.SLOT_MISSING_ROW: "missing_seconds",
    sm.SLOT_DISABLED_ROW: "disabled_seconds",
    sm.ORCHESTRATOR_GAP_ROW: "gap_seconds",
}
_OPTIONAL_FLOAT_KEYS = ("monotonic_time", "monotonic_ended_at", "failed_intervals_from", "failed_intervals_mono")


def sleep_counting_clock(platform: str | None = None, clock_module: Any = time) -> Callable[[], float] | None:
    target = sys.platform if platform is None else platform
    if target.startswith("linux"):
        clock_id = getattr(clock_module, "CLOCK_BOOTTIME", None)
    elif target == "darwin":
        clock_id = getattr(clock_module, "CLOCK_MONOTONIC_RAW", getattr(clock_module, "CLOCK_MONOTONIC", None))
    else:
        return None
    return (lambda: clock_module.clock_gettime(clock_id)) if clock_id is not None else None


def current_boot_id(platform: str | None = None) -> str | None:
    target = sys.platform if platform is None else platform
    if target == "darwin":
        try:
            libc, size = ctypes.CDLL("/usr/lib/libSystem.B.dylib"), ctypes.c_size_t(64)
            buf = ctypes.create_string_buffer(size.value)
            if libc.sysctlbyname(b"kern.bootsessionuuid", buf, ctypes.byref(size), None, 0) != 0:
                return None
            return buf.value.decode("utf-8", errors="ignore").strip() or None
        except (OSError, AttributeError):
            return None
    if not target.startswith("linux"):
        return None
    try:
        return _BOOT_ID_PATH.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


@dataclass(frozen=True)
class ClockSource:
    wall: Callable[[], float]
    monotonic: Callable[[], float] | None = None
    boot_id: Callable[[], str | None] | None = None

    def read_boot_id(self) -> str | None:
        return self.boot_id() if self.boot_id is not None else current_boot_id()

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
    sleep_clock_available: bool = True


@dataclass(frozen=True)
class PassElapsed:
    elapsed: float
    gap_elapsed: float
    comparable: bool
    boot_unverified: bool = False


def finite_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        result = float(value)
    except OverflowError:
        return None
    return result if math.isfinite(result) else None


def _text_map(raw: object) -> dict[str, str] | None:
    if isinstance(raw, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in raw.items()):
        return dict(raw)
    return None


def _disabled_slots(raw: object) -> tuple[str, ...] | None:
    if raw is None:
        return ()
    return tuple(raw) if isinstance(raw, list | tuple) and all(isinstance(x, str) for x in raw) else None


def parsed_observation(raw: object) -> SlotObservation | None:
    if not isinstance(raw, dict):
        return None
    t0, t1 = finite_float(raw.get("pass_time")), finite_float(raw.get("pass_ended_at"))
    idle, running = _text_map(raw.get("idle")), _text_map(raw.get("running"))
    disabled = _disabled_slots(raw.get("disabled"))
    opt = [finite_float(raw.get(k)) for k in _OPTIONAL_FLOAT_KEYS]
    bad_opt = any(raw.get(k) is not None and v is None for k, v in zip(_OPTIONAL_FLOAT_KEYS, opt, strict=True))
    boot_id, sleep_avail = raw.get("boot_id"), raw.get("sleep_clock_available", True)
    bad_meta = not isinstance(boot_id, str | None) or not isinstance(sleep_avail, bool)
    if t0 is None or t1 is None or idle is None or running is None or disabled is None or bad_opt or bad_meta:
        return None
    documented = {slot_id: documented_cause(cause) for slot_id, cause in idle.items()}
    return SlotObservation(t0, t1, documented, running, opt[0], opt[1], boot_id, opt[2], disabled, opt[3], sleep_avail)


def elapsed_between(start_wall: float, start_mono: float | None, end_wall: float, end_mono: float | None) -> float:
    if start_mono is not None and end_mono is not None and (mono_delta := end_mono - start_mono) >= 0.0:
        return mono_delta
    return max(0.0, end_wall - start_wall)


def _previous_pass_work(previous: SlotObservation) -> float:
    if previous.monotonic_time is not None and previous.monotonic_ended_at is not None:
        return max(0.0, previous.monotonic_ended_at - previous.monotonic_time)
    return max(0.0, previous.pass_ended_at - previous.pass_time)


def _no_monotonic_elapsed(
    previous: SlotObservation, current: SlotObservation, wall_elapsed: float, wall_gap: float, allowed_gap: float
) -> PassElapsed:
    if previous.sleep_clock_available and current.sleep_clock_available:
        return PassElapsed(wall_elapsed, wall_gap, comparable=wall_elapsed >= 0.0)
    unusable = wall_gap > allowed_gap or wall_elapsed < 0.0
    return PassElapsed(wall_elapsed, wall_gap, comparable=not unusable, boot_unverified=unusable)


def measure_pass_elapsed(
    previous: SlotObservation, current: SlotObservation, allowed_gap_seconds: float, *, same_process: bool = False
) -> PassElapsed:
    wall_elapsed, wall_gap = current.pass_time - previous.pass_time, current.pass_time - previous.pass_ended_at
    if previous.monotonic_time is None or current.monotonic_time is None:
        return _no_monotonic_elapsed(previous, current, wall_elapsed, wall_gap, allowed_gap_seconds)
    prev_mono_end = previous.monotonic_ended_at if previous.monotonic_ended_at is not None else previous.monotonic_time
    mono_elapsed, mono_gap = (
        current.monotonic_time - previous.monotonic_time,
        max(0.0, current.monotonic_time - prev_mono_end),
    )
    same_boot = previous.boot_id is not None and previous.boot_id == current.boot_id
    if (same_process or same_boot) and mono_elapsed >= 0.0:
        return PassElapsed(mono_elapsed, mono_gap, comparable=True)
    if previous.boot_id is None or current.boot_id is None:
        if mono_elapsed >= 0.0 and abs(wall_elapsed - mono_elapsed) <= max(allowed_gap_seconds, 1.0):
            return PassElapsed(mono_elapsed, mono_gap, comparable=True)
        return PassElapsed(wall_elapsed, wall_gap, comparable=False, boot_unverified=True)
    return PassElapsed(wall_elapsed, wall_gap, comparable=False)


def _running_slot_intervals(
    slot_id: str, entry_id: str, bounds: tuple[float, float], duration: float, wait_start: float | None
) -> list[SlotInterval]:
    start, end = bounds
    if duration <= 0.0:
        return []
    if wait_start is None or wait_start == end:
        return [sm.SlotRunningInterval(slot_id, start, end, entry_id, running_seconds=duration)]
    running_part = max(0.0, min(duration, wait_start - start))
    wait_part = max(0.0, duration - running_part)
    if wait_part <= 0.0:
        return [sm.SlotRunningInterval(slot_id, start, end, entry_id, running_seconds=duration)]
    if running_part <= 0.0:
        return [sm.SlotIdleInterval(slot_id, start, end, AWAITING_NEXT_PASS, idle_seconds=duration)]
    split_wall = start + running_part
    return [
        sm.SlotRunningInterval(slot_id, start, split_wall, entry_id, running_seconds=running_part),
        sm.SlotIdleInterval(slot_id, split_wall, end, AWAITING_NEXT_PASS, idle_seconds=wait_part),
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
        if slot_id in previous.idle and slot_id in current_enabled:
            intervals.append(sm.SlotIdleInterval(slot_id, start, end, previous.idle[slot_id], idle_seconds=duration))
        elif slot_id in previous.running:
            wait = waiting_starts.get(slot_id)
            intervals.extend(_running_slot_intervals(slot_id, previous.running[slot_id], bounds, duration, wait))
        else:
            intervals.append(sm.SlotDisabledInterval(slot_id, start, end, disabled_seconds=duration))
    return intervals


def _disabled_gap_intervals(disabled: Sequence[str], start: float, end: float, duration: float) -> list[SlotInterval]:
    return [sm.SlotDisabledInterval(slot_id, start, end, disabled_seconds=duration) for slot_id in sorted(disabled)]


def _gap_intervals(previous: SlotObservation, current: SlotObservation, gap_elapsed: float) -> list[SlotInterval]:
    intervals = _slot_intervals_for_span(
        previous, current, (previous.pass_time, previous.pass_ended_at), _previous_pass_work(previous), {}
    )
    if gap_elapsed > 0.0:
        intervals.append(sm.OrchestratorGap(previous.pass_ended_at, current.pass_time, gap_seconds=gap_elapsed))
        intervals.extend(
            _disabled_gap_intervals(previous.disabled, previous.pass_ended_at, current.pass_time, gap_elapsed)
        )
    return intervals


def _incomparable_intervals(
    previous: SlotObservation, current: SlotObservation, measured: PassElapsed, allowed_gap_seconds: float
) -> list[SlotInterval]:
    if not measured.boot_unverified and measured.gap_elapsed > allowed_gap_seconds:
        return _gap_intervals(previous, current, measured.gap_elapsed)
    active = sorted({*previous.idle, *previous.running})
    if measured.boot_unverified:
        no_clock = not (previous.sleep_clock_available and current.sleep_clock_available)
        reason = "no_sleep_clock" if no_clock else "boot_unverified"
        mono_delta = (
            max(0.0, current.monotonic_time - previous.monotonic_time)
            if previous.monotonic_time is not None and current.monotonic_time is not None
            else 0.0
        )
        duration = measured.elapsed if measured.elapsed > 0.0 else mono_delta
    else:
        reason, duration = "clock_incomparable", max(0.0, measured.elapsed)
    intervals: list[SlotInterval] = [
        sm.SlotMissingInterval(slot_id, previous.pass_time, current.pass_time, reason, duration) for slot_id in active
    ]
    intervals.extend(_disabled_gap_intervals(previous.disabled, previous.pass_time, current.pass_time, duration))
    return intervals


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
        return _gap_intervals(previous, current, measured.gap_elapsed)
    return _slot_intervals_for_span(
        previous, current, (previous.pass_time, current.pass_time), measured.elapsed, waiting_starts
    )


def record_intervals_safely(
    metrics_log: sm.StageMetricsLog, intervals: Sequence[SlotInterval], allowed_gap_seconds: float | None = None
) -> bool:
    all_recorded = True
    for interval in intervals:
        if allowed_gap_seconds is not None and interval.allowed_gap_seconds is None:
            interval = replace(interval, allowed_gap_seconds=allowed_gap_seconds)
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
    start, end = finite_float(row.get("started_at")), finite_float(row.get("ended_at"))
    if duration_field is None or start is None or end is None:
        return None
    duration = finite_float(row.get(duration_field))
    return start, end, max(0.0, end - start if duration is None else duration)


def project_slot_time_rows(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    projected = list(rows)
    cumulative_shift, pending_step = 0.0, 0.0
    pending_end: float | None = None
    split_head: tuple[str, float] | None = None
    for index in range(len(rows) - 1, -1, -1):
        row = rows[index]
        if (parsed := _row_bounds_and_duration(row)) is None:
            continue
        start, end, duration = parsed
        step = finite_float(row.get(sm.CLOCK_STEP_FIELD))
        if step is not None and abs(step) > sm.CLOCK_NOISE_TOLERANCE_SECONDS:
            if pending_end is not None and end != pending_end:
                cumulative_shift += pending_step
            pending_end, pending_step = end, step
            is_wait = row.get("kind") == sm.SLOT_IDLE_ROW and row.get("idle_cause") == AWAITING_NEXT_PASS
            split_head = (str(row.get("slot_id", "")), start) if is_wait else None
            new_end = end + cumulative_shift
            projected[index] = {**row, "started_at": new_end - duration, "ended_at": new_end}
        elif (
            pending_end is not None
            and row.get("kind") == sm.SLOT_RUNNING_ROW
            and (str(row.get("slot_id", "")), end) == split_head
        ):
            split_head = None
            shift = cumulative_shift + pending_step
            projected[index] = {**row, "started_at": start + shift, "ended_at": end + shift}
        else:
            if pending_end is not None:
                cumulative_shift, pending_end, pending_step = cumulative_shift + pending_step, None, 0.0
            split_head = None
            if cumulative_shift != 0.0:
                projected[index] = {**row, "started_at": start + cumulative_shift, "ended_at": end + cumulative_shift}
    return projected
