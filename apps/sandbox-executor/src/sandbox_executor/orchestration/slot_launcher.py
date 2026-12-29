from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from sandbox_executor.orchestration.slot_table import SlotRow


@dataclass(frozen=True)
class LaunchedChild:
    # why: poll reports None while the child runs and its exit code once gone, telling a live flow from an exited one
    poll: Callable[[], int | None]


class FlowLauncher(Protocol):
    def launch(self, row: SlotRow, child_env: dict[str, str]) -> LaunchedChild: ...

    def reap(self) -> dict[str, int]: ...


class SubprocessLauncher:
    # why: the child handle is retained so the orchestrator can poll it instead of leaking a defunct process
    def __init__(self, *, flow_lease_dir: Path | None = None) -> None:
        self._children: dict[str, subprocess.Popen[bytes]] = {}
        self._flow_lease_dir = flow_lease_dir

    def launch(self, row: SlotRow, child_env: dict[str, str]) -> LaunchedChild:
        # why: the launch is the non-blocking holon flow CLI shape, so no merge or override authority is held
        lease_dir_option = [] if self._flow_lease_dir is None else ["--lease-dir", str(self._flow_lease_dir)]
        child = subprocess.Popen(["holon", "flow", *lease_dir_option, row.slot_id], env=child_env)
        self._children[row.slot_id] = child
        return LaunchedChild(poll=child.poll)

    def reap(self) -> dict[str, int]:
        # why: poll is what reaps an exited child, so dropping the handle keeps the daemon free of zombies
        reaped: dict[str, int] = {}
        for slot_id, child in list(self._children.items()):
            if (code := child.poll()) is not None:
                reaped[slot_id] = code
                del self._children[slot_id]
        return reaped
