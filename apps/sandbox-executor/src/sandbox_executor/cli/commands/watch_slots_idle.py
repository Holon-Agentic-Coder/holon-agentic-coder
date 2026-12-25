from __future__ import annotations

from pathlib import Path

from sandbox_executor.cli.commands.watch_slots_time import seams_measuring_slot_time
from sandbox_executor.orchestration import OrchestratorSeams


def seams_measuring_idle_time(
    seams: OrchestratorSeams | None, state_dir: Path, poll_seconds: float
) -> OrchestratorSeams:
    return seams_measuring_slot_time(seams, state_dir, poll_seconds)
