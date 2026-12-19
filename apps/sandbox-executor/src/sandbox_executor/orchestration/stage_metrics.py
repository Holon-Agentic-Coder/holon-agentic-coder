from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

NOT_MEASURED = "not_measured"
STAGE_ATTEMPT_ROW = "stage_attempt"


def _counter_value(counter: int | None) -> int | str:
    # why: an unreported counter must stay distinguishable from a reported zero, so it never collapses to 0
    return NOT_MEASURED if counter is None else counter


@dataclass(frozen=True)
class StageAttempt:
    slot_id: str
    card_id: str
    stage: str
    agent: str
    model: str
    started_at: float
    ended_at: float
    exit_class: str
    tokens_in: int | None = None
    tokens_out: int | None = None
    cached_tokens: int | None = None
    tool_calls: int | None = None
    tool_failures: int | None = None

    def to_row(self) -> dict[str, object]:
        return {
            "kind": STAGE_ATTEMPT_ROW,
            "slot_id": self.slot_id,
            "card_id": self.card_id,
            "stage": self.stage,
            "agent": self.agent,
            "model": self.model,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "exit_class": self.exit_class,
            "tokens_in": _counter_value(self.tokens_in),
            "tokens_out": _counter_value(self.tokens_out),
            "cached_tokens": _counter_value(self.cached_tokens),
            "tool_calls": _counter_value(self.tool_calls),
            "tool_failures": _counter_value(self.tool_failures),
        }


class StageMetricsLog:
    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)

    def record(self, attempt: StageAttempt) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(attempt.to_row(), sort_keys=True) + "\n")

    def rows(self) -> list[dict[str, Any]]:
        try:
            data = self._path.read_bytes()
        except OSError:
            return []
        # why: invalid UTF-8 must not abort the read, so decode tolerantly and let the malformed-line skip drop it
        lines = data.decode("utf-8", errors="replace").splitlines()
        rows = []
        for line in lines:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                rows.append(row)
        return rows


def _selected_attempt_rows(rows: list[dict[str, Any]], card_id: str) -> list[dict[str, Any]]:
    return [row for row in rows if row.get("kind") == STAGE_ATTEMPT_ROW and row.get("card_id") == card_id]


def _int_counter_sum(attempt_rows: list[dict[str, Any]], field: str) -> int:
    return sum(int(row[field]) for row in attempt_rows if isinstance(row.get(field), int))


def _seconds_value(row: dict[str, Any]) -> float:
    # why: a partial row without usable timestamps contributes nothing to the seconds sum
    # why: instead of raising KeyError/ValueError like direct indexing would
    try:
        return float(row["ended_at"]) - float(row["started_at"])
    except (KeyError, TypeError, ValueError):
        return 0.0


def _is_unmeasured_attempt(row: dict[str, Any]) -> bool:
    return row.get("tokens_in") == NOT_MEASURED or row.get("tokens_out") == NOT_MEASURED


def card_totals(rows: list[dict[str, Any]], card_id: str) -> dict[str, object]:
    attempt_rows = _selected_attempt_rows(rows, card_id)
    return {
        "attempts": len(attempt_rows),
        "seconds": sum(_seconds_value(row) for row in attempt_rows),
        "tokens_in": _int_counter_sum(attempt_rows, "tokens_in"),
        "tokens_out": _int_counter_sum(attempt_rows, "tokens_out"),
        "cached_tokens": _int_counter_sum(attempt_rows, "cached_tokens"),
        "tool_calls": _int_counter_sum(attempt_rows, "tool_calls"),
        "tool_failures": _int_counter_sum(attempt_rows, "tool_failures"),
        "unmeasured_attempts": sum(1 for row in attempt_rows if _is_unmeasured_attempt(row)),
    }
