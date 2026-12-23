from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from sandbox_executor.orchestration.card_moves import CardMoveError
from sandbox_executor.orchestration.launch_ledger import LaunchLedger
from sandbox_executor.orchestration.slot_stage_runner import STAGE_LOG_FILE, StageLog
from sandbox_executor.orchestration.slot_table import SlotRow

LEDGER_FILE = "launch-ledger.jsonl"
SLOT_A = SlotRow("slot-a", "claude", "opus", "local", (), True)


class RecordingMover:
    def __init__(self, fails: bool = False) -> None:
        self.calls: list[tuple[str, str]] = []
        self.fails = fails

    def move(self, card_id: str, column: str) -> None:
        self.calls.append((card_id, column))
        if self.fails:
            raise CardMoveError("card move rejected")


class SlotRig:
    def __init__(self, tmp_path: Path, cards: list[dict[str, object]], slots: Sequence[str] = ("slot-1",)) -> None:
        self.state_dir = tmp_path / "state"
        self.lease_dir = tmp_path / "leases"
        self.table = tmp_path / "slots.json"
        self.cards = cards
        rows = [
            {"slot_id": slot_id, "agent": "agent-1", "model": "model-1", "runner_class": "local", "env_var_names": []}
            for slot_id in slots
        ]
        tmp_path.mkdir(parents=True, exist_ok=True)
        self.table.write_text(json.dumps(rows), encoding="utf-8")

    def stage_rows(self, *stages: str) -> list[dict[str, Any]]:
        rows = StageLog(self.state_dir / STAGE_LOG_FILE).rows()
        return [row for row in rows if not stages or row["stage"] in stages]

    def ledger_rows(self, kind: str) -> list[dict[str, Any]]:
        return [row for row in LaunchLedger(self.state_dir / LEDGER_FILE).rows() if row["kind"] == kind]


def card_moves_to(state_dir: Path, column: str) -> list[dict[str, Any]]:
    return [row for row in LaunchLedger(state_dir / LEDGER_FILE).card_move_rows() if row["column"] == column]
