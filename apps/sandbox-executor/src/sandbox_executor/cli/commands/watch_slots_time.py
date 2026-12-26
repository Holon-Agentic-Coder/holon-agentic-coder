from __future__ import annotations

import dataclasses
import time
from pathlib import Path

from sandbox_executor.orchestration import OrchestratorSeams
from sandbox_executor.orchestration.slot_idle_time import SlotIdleTime
from sandbox_executor.orchestration.slot_running_time import ClockSource, boottime_clock


def seams_measuring_slot_time(
    seams: OrchestratorSeams | None, state_dir: Path, poll_seconds: float
) -> OrchestratorSeams:
    base = seams or OrchestratorSeams()
    monotonic = base.monotonic
    if monotonic is None:
        monotonic = boottime_clock if base.now is time.time else base.now
    clocks = ClockSource(wall=base.now, monotonic=monotonic)
    idle_time = SlotIdleTime(state_dir, poll_seconds, base.now, clocks=clocks)
    return dataclasses.replace(base, idle_time=idle_time)
