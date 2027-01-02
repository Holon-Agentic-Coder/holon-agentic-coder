from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sandbox_executor.orchestration.flow_exit import FINISHED_FLOW_CLASSES
from sandbox_executor.orchestration.launch_ledger import append_jsonl_row

NOT_MEASURED = "not_measured"
STAGE_ATTEMPT_ROW = "stage_attempt"
SLOT_IDLE_ROW = "slot_idle"
SLOT_RUNNING_ROW = "slot_running"
SLOT_MISSING_ROW = "slot_missing"
SLOT_DISABLED_ROW = "slot_disabled"
ORCHESTRATOR_GAP_ROW = "orchestrator_gap"
# why: a per-stage token delta row carries spend for a settled attempt, so it must never count as an attempt itself
TOKEN_DELTA_FIELD = "token_delta"
# why: a wall-clock step row marks its step explicitly so summary projection never mistakes a corrupt row for a step
CLOCK_STEP_FIELD = "clock_step_seconds"
# why: 0.5s sits far above clock read skew and NTP slew while staying far below one poll interval
CLOCK_NOISE_TOLERANCE_SECONDS = 0.5
ALLOWED_GAP_FIELD = "allowed_gap_seconds"
DEFAULT_ALLOWED_SILENCE_SECONDS = 180.0
# why: the attempt exit-class vocabulary spans the runner's 'ok' and the flow exit classifier's finished classes
CLEAN_EXIT_CLASSES = frozenset({"ok"}) | FINISHED_FLOW_CLASSES


def _unreported_or_value(value: int | float | str | None) -> int | float | str:
    # why: an unreported value must stay distinguishable from a reported zero, so it never collapses to 0
    return NOT_MEASURED if value is None else value


STAGE_ATTEMPT_SCHEMA: dict[str, str] = {
    "kind": "string",
    "slot_id": "string",
    "card_id": "string",
    "stage": "string",
    "agent": "string",
    "model": "string",
    "started_at": "epoch seconds (float)",
    "ended_at": "epoch seconds (float)",
    "exit_class": "string",
    "tokens_in": "int or not_measured",
    "tokens_out": "int or not_measured",
    "cached_tokens": "int or not_measured",
    "tool_calls": "int or not_measured",
    "tool_failures": "int or not_measured",
    "working_seconds": "float seconds or not_measured",
    "ci_wait_seconds": "float seconds or not_measured",
    "human_wait_seconds": "float seconds or not_measured",
    "idle_seconds": "float seconds or not_measured",
    "idle_cause": "string or not_measured",
    TOKEN_DELTA_FIELD: "optional bool, present and true only on a per-stage token delta row",
}
SLOT_IDLE_SCHEMA: dict[str, str] = {
    "kind": "string, always slot_idle",
    "slot_id": "string",
    "started_at": "epoch seconds (float)",
    "ended_at": "epoch seconds (float)",
    "idle_seconds": "float seconds, ended_at minus started_at",
    "idle_cause": "string, one of the documented idle causes",
}
SLOT_RUNNING_SCHEMA: dict[str, str] = {
    "kind": "string, always slot_running",
    "slot_id": "string",
    "started_at": "epoch seconds (float)",
    "ended_at": "epoch seconds (float)",
    "running_seconds": "float seconds, sleep-counting elapsed duration",
    "entry_id": "string",
}
SLOT_MISSING_SCHEMA: dict[str, str] = {
    "kind": "string, always slot_missing",
    "slot_id": "string",
    "started_at": "epoch seconds (float)",
    "ended_at": "epoch seconds (float)",
    "missing_seconds": "float seconds, sleep-counting elapsed duration",
    "reason": "string",
}
SLOT_DISABLED_SCHEMA: dict[str, str] = {
    "kind": "string, always slot_disabled",
    "slot_id": "string",
    "started_at": "epoch seconds (float)",
    "ended_at": "epoch seconds (float)",
    "disabled_seconds": "float seconds, sleep-counting elapsed duration",
}
ORCHESTRATOR_GAP_SCHEMA: dict[str, str] = {
    "kind": "string, always orchestrator_gap",
    "started_at": "epoch seconds (float)",
    "ended_at": "epoch seconds (float)",
    "gap_seconds": "float seconds, ended_at minus started_at",
}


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
    working_seconds: float | None = None
    ci_wait_seconds: float | None = None
    human_wait_seconds: float | None = None
    idle_seconds: float | None = None
    idle_cause: str | None = None
    token_delta: bool = False

    def to_row(self) -> dict[str, object]:
        row: dict[str, object] = {
            "kind": STAGE_ATTEMPT_ROW,
            "slot_id": self.slot_id,
            "card_id": self.card_id,
            "stage": self.stage,
            "agent": self.agent,
            "model": self.model,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "exit_class": self.exit_class,
            "tokens_in": _unreported_or_value(self.tokens_in),
            "tokens_out": _unreported_or_value(self.tokens_out),
            "cached_tokens": _unreported_or_value(self.cached_tokens),
            "tool_calls": _unreported_or_value(self.tool_calls),
            "tool_failures": _unreported_or_value(self.tool_failures),
            "working_seconds": _unreported_or_value(self.working_seconds),
            "ci_wait_seconds": _unreported_or_value(self.ci_wait_seconds),
            "human_wait_seconds": _unreported_or_value(self.human_wait_seconds),
            "idle_seconds": _unreported_or_value(self.idle_seconds),
            "idle_cause": _unreported_or_value(self.idle_cause),
        }
        if self.token_delta:
            row[TOKEN_DELTA_FIELD] = True
        return row


def _finalize_slot_row(
    row: dict[str, object], bounds: tuple[float, float], explicit: float | None, allowed_gap_seconds: float | None
) -> dict[str, object]:
    wall_diff = bounds[1] - bounds[0]
    if explicit is not None and abs(wall_diff - explicit) > CLOCK_NOISE_TOLERANCE_SECONDS:
        row[CLOCK_STEP_FIELD] = wall_diff - explicit
    if allowed_gap_seconds is not None:
        row[ALLOWED_GAP_FIELD] = allowed_gap_seconds
    return row


@dataclass(frozen=True)
class SlotIdleInterval:
    slot_id: str
    started_at: float
    ended_at: float
    idle_cause: str
    idle_seconds: float | None = None
    allowed_gap_seconds: float | None = None

    def to_row(self) -> dict[str, object]:
        row: dict[str, object] = {
            "kind": SLOT_IDLE_ROW,
            "slot_id": self.slot_id,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "idle_seconds": self.ended_at - self.started_at if self.idle_seconds is None else self.idle_seconds,
            "idle_cause": self.idle_cause,
        }
        return _finalize_slot_row(row, (self.started_at, self.ended_at), self.idle_seconds, self.allowed_gap_seconds)


@dataclass(frozen=True)
class SlotRunningInterval:
    slot_id: str
    started_at: float
    ended_at: float
    entry_id: str
    running_seconds: float | None = None
    allowed_gap_seconds: float | None = None

    def to_row(self) -> dict[str, object]:
        row: dict[str, object] = {
            "kind": SLOT_RUNNING_ROW,
            "slot_id": self.slot_id,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "running_seconds": (
                self.ended_at - self.started_at if self.running_seconds is None else self.running_seconds
            ),
            "entry_id": self.entry_id,
        }
        return _finalize_slot_row(row, (self.started_at, self.ended_at), self.running_seconds, self.allowed_gap_seconds)


@dataclass(frozen=True)
class SlotMissingInterval:
    slot_id: str
    started_at: float
    ended_at: float
    reason: str
    missing_seconds: float | None = None
    allowed_gap_seconds: float | None = None

    def to_row(self) -> dict[str, object]:
        row: dict[str, object] = {
            "kind": SLOT_MISSING_ROW,
            "slot_id": self.slot_id,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "missing_seconds": (
                self.ended_at - self.started_at if self.missing_seconds is None else self.missing_seconds
            ),
            "reason": self.reason,
        }
        return _finalize_slot_row(row, (self.started_at, self.ended_at), self.missing_seconds, self.allowed_gap_seconds)


@dataclass(frozen=True)
class SlotDisabledInterval:
    slot_id: str
    started_at: float
    ended_at: float
    disabled_seconds: float | None = None
    allowed_gap_seconds: float | None = None

    def to_row(self) -> dict[str, object]:
        row: dict[str, object] = {
            "kind": SLOT_DISABLED_ROW,
            "slot_id": self.slot_id,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "disabled_seconds": (
                self.ended_at - self.started_at if self.disabled_seconds is None else self.disabled_seconds
            ),
        }
        return _finalize_slot_row(
            row, (self.started_at, self.ended_at), self.disabled_seconds, self.allowed_gap_seconds
        )


@dataclass(frozen=True)
class OrchestratorGap:
    started_at: float
    ended_at: float
    gap_seconds: float | None = None
    allowed_gap_seconds: float | None = None

    def to_row(self) -> dict[str, object]:
        row: dict[str, object] = {
            "kind": ORCHESTRATOR_GAP_ROW,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "gap_seconds": self.ended_at - self.started_at if self.gap_seconds is None else self.gap_seconds,
        }
        return _finalize_slot_row(row, (self.started_at, self.ended_at), self.gap_seconds, self.allowed_gap_seconds)


@dataclass(frozen=True)
class MetricsLogRead:
    rows: list[dict[str, Any]]
    malformed_lines: int
    unreadable: bool = False


MetricsRow = (
    StageAttempt | SlotIdleInterval | SlotRunningInterval | SlotMissingInterval | SlotDisabledInterval | OrchestratorGap
)


class StageMetricsLog:
    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)

    def record(self, measurement: MetricsRow) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        append_jsonl_row(self._path, measurement.to_row())

    def read_log(self) -> MetricsLogRead:
        try:
            data = self._path.read_bytes()
        except FileNotFoundError:
            return MetricsLogRead([], 0, False)
        except OSError:
            return MetricsLogRead([], 0, True)
        # why: invalid UTF-8 must not abort the read, so decode tolerantly and let the malformed-line skip drop it
        lines = data.decode("utf-8", errors="replace").splitlines()
        rows: list[dict[str, Any]] = []
        malformed_lines = 0
        for line in lines:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                malformed_lines += 1
                continue
            if isinstance(row, dict):
                rows.append(row)
            else:
                malformed_lines += 1
        return MetricsLogRead(rows, malformed_lines, False)

    def rows(self) -> list[dict[str, Any]]:
        log_read = self.read_log()
        return log_read.rows


def _selected_attempt_rows(rows: list[dict[str, Any]], card_id: str) -> list[dict[str, Any]]:
    return [row for row in rows if row.get("kind") == STAGE_ATTEMPT_ROW and row.get("card_id") == card_id]


def int_counter_totals(attempt_rows: list[dict[str, Any]], fields: tuple[str, ...]) -> dict[str, int]:
    return {field: sum(int(row[field]) for row in attempt_rows if isinstance(row.get(field), int)) for field in fields}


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
        **int_counter_totals(attempt_rows, ("tokens_in", "tokens_out", "cached_tokens", "tool_calls", "tool_failures")),
        "unmeasured_attempts": sum(1 for row in attempt_rows if _is_unmeasured_attempt(row)),
    }
