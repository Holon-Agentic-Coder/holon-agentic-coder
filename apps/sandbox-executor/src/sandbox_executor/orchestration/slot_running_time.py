from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from sandbox_executor.orchestration.slot_gate import replace_state_file
from sandbox_executor.orchestration.slot_idle_causes import AWAITING_NEXT_PASS, documented_cause
from sandbox_executor.orchestration.stage_metrics import (
    OrchestratorGap,
    SlotIdleInterval,
    SlotMissingInterval,
    SlotRunningInterval,
    StageMetricsLog,
)

_BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")
_LOGGER = logging.getLogger(__name__)
SlotInterval = SlotIdleInterval | SlotRunningInterval | OrchestratorGap | SlotMissingInterval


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
    boot_id: Callable[[], str | None] = current_boot_id


@dataclass(frozen=True)
class SlotObservation:
    pass_time: float
    pass_ended_at: float
    idle: dict[str, str]
    running: dict[str, str]
    monotonic_time: float | None = None
    monotonic_ended_at: float | None = None
    effective_time: float | None = None
    effective_ended_at: float | None = None
    boot_id: str | None = None
    failed_intervals_from: float | None = None


@dataclass(frozen=True)
class AlignedPass:
    observation: SlotObservation
    previous_start: float
    previous_end: float
    current_start: float
    gap_elapsed: float
    comparable: bool


def _text_map(raw: object) -> dict[str, str] | None:
    if not isinstance(raw, dict):
        return None
    return {str(key): str(value) for key, value in raw.items()}


def _optional_float(raw: Mapping[str, object], key: str) -> float | None:
    value = raw.get(key)
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    return None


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
        effective_time=_optional_float(raw, "effective_time"),
        effective_ended_at=_optional_float(raw, "effective_ended_at"),
        boot_id=_optional_str(raw, "boot_id"),
        failed_intervals_from=_optional_float(raw, "failed_intervals_from"),
    )


def _monotonic_comparable(previous: SlotObservation, current: SlotObservation) -> bool:
    if previous.monotonic_time is None or current.monotonic_time is None:
        return False
    return previous.boot_id == current.boot_id and current.monotonic_time >= previous.monotonic_time


def align_observation(previous: SlotObservation, current: SlotObservation) -> AlignedPass:
    prev_start = previous.effective_time if previous.effective_time is not None else previous.pass_time
    prev_end = previous.effective_ended_at if previous.effective_ended_at is not None else previous.pass_ended_at
    if _monotonic_comparable(previous, current):
        assert previous.monotonic_time is not None and current.monotonic_time is not None
        prev_mono_end = (
            previous.monotonic_ended_at if previous.monotonic_ended_at is not None else previous.monotonic_time
        )
        cur_mono_end = current.monotonic_ended_at if current.monotonic_ended_at is not None else current.monotonic_time
        elapsed = current.monotonic_time - previous.monotonic_time
        gap_elapsed = max(0.0, current.monotonic_time - prev_mono_end)
        pass_work = max(0.0, cur_mono_end - current.monotonic_time)
        eff_start = prev_start + elapsed
        eff_end = eff_start + pass_work
        aligned = replace(current, effective_time=eff_start, effective_ended_at=eff_end)
        return AlignedPass(aligned, prev_start, prev_end, eff_start, gap_elapsed, True)
    both_monotonic = previous.monotonic_time is not None and current.monotonic_time is not None
    if both_monotonic:
        eff_start = max(prev_end, current.pass_time)
        eff_end = max(eff_start, current.pass_ended_at)
        aligned = replace(current, effective_time=eff_start, effective_ended_at=eff_end)
        return AlignedPass(aligned, prev_start, prev_end, eff_start, max(0.0, eff_start - prev_end), False)
    eff_start = current.pass_time
    eff_end = max(eff_start, current.pass_ended_at)
    aligned = replace(current, effective_time=eff_start, effective_ended_at=eff_end)
    return AlignedPass(aligned, prev_start, prev_end, eff_start, current.pass_time - prev_end, True)


def _incomparable_intervals(
    aligned: AlignedPass, previous: SlotObservation, enabled_slots: Sequence[str]
) -> list[SlotInterval]:
    end = max(aligned.previous_start, aligned.current_start)
    return [
        SlotMissingInterval(slot_id, aligned.previous_start, end, "clock_incomparable")
        for slot_id in enabled_slots
        if slot_id in previous.idle or slot_id in previous.running
    ]


def _running_slot_intervals(
    slot_id: str,
    entry_id: str,
    start: float,
    end: float,
    wait_start: float | None,
) -> list[SlotInterval]:
    intervals: list[SlotInterval] = []
    if wait_start is not None:
        clamped_wait = max(start, min(wait_start, end))
        if clamped_wait > start:
            intervals.append(SlotRunningInterval(slot_id, start, clamped_wait, entry_id))
        if end > clamped_wait:
            intervals.append(SlotIdleInterval(slot_id, clamped_wait, end, AWAITING_NEXT_PASS))
        return intervals
    if end > start:
        intervals.append(SlotRunningInterval(slot_id, start, end, entry_id))
    return intervals


def closed_slot_intervals(
    previous: SlotObservation,
    current: SlotObservation,
    waiting_starts: Mapping[str, float],
    allowed_gap_seconds: float,
) -> tuple[SlotObservation, list[SlotInterval]]:
    aligned = align_observation(previous, current)
    enabled_slots = sorted({*current.idle, *current.running})
    if not aligned.comparable:
        return aligned.observation, _incomparable_intervals(aligned, previous, enabled_slots)
    after_gap = aligned.gap_elapsed > allowed_gap_seconds
    interval_end = aligned.previous_end if after_gap else aligned.current_start
    intervals: list[SlotInterval] = []
    for slot_id in enabled_slots:
        if slot_id in previous.idle:
            if interval_end > aligned.previous_start:
                intervals.append(
                    SlotIdleInterval(slot_id, aligned.previous_start, interval_end, previous.idle[slot_id])
                )
        elif slot_id in previous.running:
            wait_start = None if after_gap else waiting_starts.get(slot_id)
            intervals.extend(
                _running_slot_intervals(
                    slot_id, previous.running[slot_id], aligned.previous_start, interval_end, wait_start
                )
            )
    if after_gap and aligned.current_start > aligned.previous_end:
        intervals.append(OrchestratorGap(aligned.previous_end, aligned.current_start))
    return aligned.observation, intervals


def record_intervals_safely(metrics_log: StageMetricsLog, intervals: Sequence[SlotInterval]) -> bool:
    all_recorded = True
    for interval in intervals:
        try:
            metrics_log.record(interval)
        except OSError as exc:
            all_recorded = False
            _LOGGER.warning("failed to record slot metrics interval: %s", exc)
    return all_recorded


def replace_observation_safely(path: Path, observation: SlotObservation) -> bool:
    try:
        replace_state_file(path, json.dumps(asdict(observation), sort_keys=True))
    except OSError as exc:
        _LOGGER.warning("failed to write slot observation file %s: %s", path, exc)
        return False
    return True
