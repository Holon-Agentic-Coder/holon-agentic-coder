from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

LAUNCH_ROW = "launch"
IDLE_ROW = "idle"
BUSY_ROW = "busy"
NOTIFY_ROW = "notify"
CARD_MOVE_ROW = "card_move"
LAUNCHED_OUTCOME = "launched"
FAILED_OUTCOME = "failed"


@dataclass(frozen=True)
class LaunchRecord:
    slot_id: str
    entry_id: str
    entry_class: str
    outcome: str
    timestamp: float
    # why: only env var NAMES may reach a row; values travel to the child process and nowhere else
    env_var_names: tuple[str, ...] = ()
    # why: the entry file set travels with the row so a restart still enforces overlap against recovered flows
    files: tuple[str, ...] = ()
    agent: str = ""
    model: str = ""

    def to_row(self) -> dict[str, object]:
        return {
            "kind": LAUNCH_ROW,
            "slot_id": self.slot_id,
            "entry_id": self.entry_id,
            "entry_class": self.entry_class,
            "outcome": self.outcome,
            "timestamp": self.timestamp,
            "env_var_names": list(self.env_var_names),
            "files": list(self.files),
            "agent": self.agent,
            "model": self.model,
        }


@dataclass(frozen=True)
class CardMoveRecord:
    slot_id: str
    card_id: str
    column: str
    moved: bool
    cause: str | None
    timestamp: float

    def to_row(self) -> dict[str, object]:
        return {
            "kind": CARD_MOVE_ROW,
            "slot_id": self.slot_id,
            "card_id": self.card_id,
            "column": self.column,
            "moved": self.moved,
            "cause": self.cause,
            "timestamp": self.timestamp,
        }


class LaunchLedger:
    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)

    def rows(self) -> list[dict[str, Any]]:
        try:
            lines = self._path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        rows = []
        for line in lines:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                rows.append(row)
        return rows

    def _append(self, row: dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, sort_keys=True) + "\n")

    def record_launch(self, record: LaunchRecord) -> None:
        self._append(record.to_row())

    def record_idle(self, *, slot_id: str, cause: str, timestamp: float) -> None:
        self._append({"kind": IDLE_ROW, "slot_id": slot_id, "cause": cause, "timestamp": timestamp})

    def record_busy(self, *, slot_id: str, entry_id: str, timestamp: float) -> None:
        self._append({"kind": BUSY_ROW, "slot_id": slot_id, "entry_id": entry_id, "timestamp": timestamp})

    def record_park_notification(self, *, slot_id: str, entry_id: str, timestamp: float) -> None:
        self._append({"kind": NOTIFY_ROW, "slot_id": slot_id, "entry_id": entry_id, "timestamp": timestamp})

    def record_card_move(self, record: CardMoveRecord) -> None:
        self._append(record.to_row())

    def card_move_rows(self) -> list[dict[str, Any]]:
        return [row for row in self.rows() if row.get("kind") == CARD_MOVE_ROW]

    def launched_entry_ids(self) -> set[str]:
        return {
            str(row["entry_id"])
            for row in self.rows()
            if row.get("kind") == LAUNCH_ROW and row.get("outcome") == LAUNCHED_OUTCOME
        }

    def park_notified_slot_ids(self) -> set[str]:
        return {str(row["slot_id"]) for row in self.rows() if row.get("kind") == NOTIFY_ROW}

    def entry_needs_relaunch(self, entry_id: str, *, still_alive: bool) -> bool:
        return not (entry_id in self.launched_entry_ids() and still_alive)
