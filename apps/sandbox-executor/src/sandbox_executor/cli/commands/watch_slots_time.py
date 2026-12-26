from __future__ import annotations

import dataclasses
import time
from collections.abc import Callable
from pathlib import Path

from sandbox_executor.orchestration import OrchestratorSeams
from sandbox_executor.orchestration.slot_idle_time import SlotIdleTime
from sandbox_executor.orchestration.slot_running_time import ClockSource, sleep_counting_clock

_DEFAULT_WALL_CLOCK: Callable[[], float] = time.time


def seams_measuring_slot_time(
    seams: OrchestratorSeams | None, state_dir: Path, poll_seconds: float
) -> OrchestratorSeams:
    base = seams or OrchestratorSeams()
    monotonic = base.monotonic
    if monotonic is None:
        monotonic = sleep_counting_clock() if base.now is _DEFAULT_WALL_CLOCK else base.now
    clocks = ClockSource(wall=base.now, monotonic=monotonic)
    idle_time = SlotIdleTime(state_dir, poll_seconds, base.now, clocks=clocks)
    return dataclasses.replace(base, idle_time=idle_time)
