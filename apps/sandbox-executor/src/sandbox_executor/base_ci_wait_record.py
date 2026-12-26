from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass(frozen=True)
class WaitingFlow:
    reason: str
    waiting_since: str
    pid: int


class WaitingRecord:
    def __init__(self, flow_file: Path) -> None:
        # why: a flow's state file, checkpoint and waiting record share one directory and one sanitised slug, so the
        # why: slot status finds the record from the state file it already knows
        self.path = flow_file.with_name(f"waiting-{flow_file.name.partition('-')[2]}")

    def write(self, waiting: WaitingFlow) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        staged = self.path.with_suffix(".tmp")
        staged.write_text(json.dumps(asdict(waiting), sort_keys=True), encoding="utf-8")
        os.replace(staged, self.path)

    def read(self) -> WaitingFlow | None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            return WaitingFlow(str(raw["reason"]), str(raw["waiting_since"]), int(raw["pid"]))
        except (OSError, ValueError, KeyError, TypeError):
            return None
