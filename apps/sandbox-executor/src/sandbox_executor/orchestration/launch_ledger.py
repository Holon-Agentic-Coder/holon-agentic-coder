from __future__ import annotations

import json
import os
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


@dataclass(frozen=True)
class IdleRecord:
    slot_id: str
    cause: str
    timestamp: float

    def to_row(self) -> dict[str, object]:
        return {"kind": IDLE_ROW, "slot_id": self.slot_id, "cause": self.cause, "timestamp": self.timestamp}


@dataclass(frozen=True)
class BusyRecord:
    slot_id: str
    entry_id: str
    timestamp: float

    def to_row(self) -> dict[str, object]:
        return {"kind": BUSY_ROW, "slot_id": self.slot_id, "entry_id": self.entry_id, "timestamp": self.timestamp}


@dataclass(frozen=True)
class ParkNotificationRecord:
    slot_id: str
    entry_id: str
    timestamp: float

    def to_row(self) -> dict[str, object]:
        return {"kind": NOTIFY_ROW, "slot_id": self.slot_id, "entry_id": self.entry_id, "timestamp": self.timestamp}


def append_jsonl_row(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(row, sort_keys=True) + "\n").encode("utf-8")
    with path.open("a+b") as handle:
        handle.seek(0, os.SEEK_END)
        needs_newline = False
        if handle.tell() > 0:
            handle.seek(-1, os.SEEK_END)
            needs_newline = handle.read(1) != b"\n"
        if needs_newline:
            handle.write(b"\n")
        handle.write(payload)


class JsonlRowFile:
    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)

    def rows(self) -> list[dict[str, Any]]:
        # why: ledger.merged.parse_jsonl_rows pulls runner modules into the LLM-free orchestration import graph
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

    def append_row(self, row: dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        append_jsonl_row(self._path, row)


class LaunchLedger(JsonlRowFile):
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
