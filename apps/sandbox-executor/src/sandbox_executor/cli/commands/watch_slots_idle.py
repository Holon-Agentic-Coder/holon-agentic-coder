from __future__ import annotations

import dataclasses
from pathlib import Path

from sandbox_executor.orchestration import OrchestratorSeams
from sandbox_executor.orchestration.slot_idle_time import SlotIdleTime


def seams_measuring_idle_time(
    seams: OrchestratorSeams | None, state_dir: Path, poll_seconds: float
) -> OrchestratorSeams:
    base = seams or OrchestratorSeams()
    idle_time = SlotIdleTime(state_dir, poll_seconds, base.now)
    return dataclasses.replace(base, idle_time=idle_time)
