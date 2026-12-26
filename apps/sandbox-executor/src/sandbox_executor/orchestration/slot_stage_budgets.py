from __future__ import annotations

import json
import logging
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sandbox_executor.orchestration.card_moves import EVENT_PARK
from sandbox_executor.orchestration.launch_ledger import (
    LAUNCH_ROW,
    LAUNCHED_OUTCOME,
    LaunchLedger,
    ParkNotificationRecord,
)
from sandbox_executor.orchestration.slot_card_moves import SlotCardMoves, card_id_for_entry
from sandbox_executor.orchestration.slot_drafting import DRAFTING_PICK_CLASS
from sandbox_executor.orchestration.slot_running_time import MEASURING_ERRORS
from sandbox_executor.orchestration.slot_stage_deltas import stage_token_deltas
from sandbox_executor.orchestration.stage_budgets import BudgetParkLog, StageBudget, park_if_exceeded
from sandbox_executor.orchestration.stage_metrics import StageAttempt, StageMetricsLog
from sandbox_executor.orchestration.work_queue import WorkEntry

_LOGGER = logging.getLogger(__name__)

BUDGETS_FILE = "stage-budgets.json"
METRICS_FILE = "stage-metrics.jsonl"
PARK_FILE = "stage-budget-parks.jsonl"
DEFAULT_STAGE = "flow"
BUDGET_NOTIFY_PREFIX = "budget:"
_SLOT_ENTRY_PREFIXES = ("resume:", "acceptance:")
_UNKNOWN_EXIT_CLASS = "unknown"


@dataclass(frozen=True)
class AttemptWindow:
    started_at: float
    ended_at: float


def _limit_is_valid(value: object) -> bool:
    if value is None:
        return True
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _budget_from_entry(entry: object) -> StageBudget | None:
    if not isinstance(entry, dict) or not isinstance(entry.get("stage"), str):
        return None
    max_tokens = entry.get("max_tokens")
    max_seconds = entry.get("max_seconds")
    if not (_limit_is_valid(max_tokens) and _limit_is_valid(max_seconds)):
        return None
    return StageBudget(
        stage=entry["stage"],
        max_tokens=None if max_tokens is None else int(max_tokens),
        max_seconds=None if max_seconds is None else float(max_seconds),
    )


def _read_budget_entries(path: Path) -> list[object]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return []
    return payload if isinstance(payload, list) else []


def _int_or_none(flow_state: Mapping[str, Any], key: str) -> int | None:
    value = flow_state.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _str_or(flow_state: Mapping[str, Any], key: str, default: str) -> str:
    value = flow_state.get(key)
    return value if isinstance(value, str) else default


def _stage_token_attempt(flow_attempt: StageAttempt, stage: str, tokens: tuple[int, int]) -> StageAttempt:
    tokens_in, tokens_out = tokens
    return replace(
        flow_attempt,
        stage=stage,
        started_at=flow_attempt.ended_at,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        token_delta=True,
    )


class SlotStageBudgets:
    def __init__(self, state_dir: str | Path, ledger: LaunchLedger, card_moves: SlotCardMoves) -> None:
        self._state_dir = Path(state_dir)
        self._ledger = ledger
        self._card_moves = card_moves
        self._metrics = StageMetricsLog(self._state_dir / METRICS_FILE)
        self.park_log = BudgetParkLog(self._state_dir / PARK_FILE)
        self._launch_times: dict[str, float] = {}
        self._entry_cards: dict[str, str] = {}

    def budgets(self) -> tuple[StageBudget, ...]:
        parsed = (_budget_from_entry(entry) for entry in _read_budget_entries(self._state_dir / BUDGETS_FILE))
        return tuple(budget for budget in parsed if budget is not None)

    def _record_metric(self, attempt: StageAttempt) -> None:
        try:
            self._metrics.record(attempt)
        except MEASURING_ERRORS:
            _LOGGER.exception("failed to record stage attempt for %s", attempt.slot_id)

    def record_attempt(
        self, slot_id: str, card_id: str, flow_state: Mapping[str, Any], started_at: float, ended_at: float
    ) -> None:
        flow_attempt = StageAttempt(
            slot_id=slot_id,
            card_id=card_id,
            stage=_str_or(flow_state, "stage", DEFAULT_STAGE),
            agent="",
            model="",
            started_at=started_at,
            ended_at=ended_at,
            exit_class=_str_or(flow_state, "status", _UNKNOWN_EXIT_CLASS),
            tokens_in=_int_or_none(flow_state, "tokens_in"),
            tokens_out=_int_or_none(flow_state, "tokens_out"),
        )
        self._record_metric(flow_attempt)
        for stage, tokens in stage_token_deltas(flow_state, self._metrics.rows(), card_id).items():
            self._record_metric(_stage_token_attempt(flow_attempt, stage, tokens))

    def settle(
        self, slot_id: str, card_id: str, flow_state: Mapping[str, Any], window: AttemptWindow, now: float
    ) -> bool:
        self.record_attempt(slot_id, card_id, flow_state, window.started_at, window.ended_at)
        budgets = self.budgets()
        if budgets and park_if_exceeded(
            self._metrics.rows(), card_id, budgets, self.park_log, datetime.fromtimestamp(now, UTC).isoformat()
        ):
            self._report_park(slot_id, card_id, now)
        return self.park_log.is_parked(card_id)

    def _report_park(self, slot_id: str, card_id: str, now: float) -> None:
        self._card_moves.record(EVENT_PARK, card_id, slot_id, now)
        notify_id = BUDGET_NOTIFY_PREFIX + card_id
        self._ledger.append_row(ParkNotificationRecord(notify_id, notify_id, now).to_row())

    def launched(self, slot_id: str, now: float) -> None:
        self._launch_times[slot_id] = now

    def _persisted_launch_time(self, slot_id: str) -> float | None:
        started_at: float | None = None
        for row in self._ledger.rows():
            if row.get("entry_class") == DRAFTING_PICK_CLASS:
                continue
            if (
                row.get("kind") == LAUNCH_ROW
                and row.get("outcome") == LAUNCHED_OUTCOME
                and row.get("slot_id") == slot_id
            ):
                value = row.get("timestamp")
                if isinstance(value, int | float) and not isinstance(value, bool):
                    started_at = float(value)
        return started_at

    def _persisted_card_id(self, slot_id: str) -> str | None:
        card_id: str | None = None
        for row in self._ledger.rows():
            if row.get("entry_class") == DRAFTING_PICK_CLASS:
                continue
            if (
                row.get("kind") == LAUNCH_ROW
                and row.get("outcome") == LAUNCHED_OUTCOME
                and row.get("slot_id") == slot_id
            ):
                candidate = card_id_for_entry(str(row.get("entry_id", "")))
                if candidate is not None:
                    card_id = candidate
        return card_id

    def _card_id_for_entry(self, entry_id: str) -> str | None:
        card_id = card_id_for_entry(entry_id) or self._entry_cards.get(entry_id)
        if card_id is not None or not entry_id.startswith(_SLOT_ENTRY_PREFIXES):
            return card_id
        return self._persisted_card_id(entry_id.partition(":")[2])

    def settle_exit(self, slot_id: str, entry: WorkEntry | None, flow_state: Mapping[str, Any], now: float) -> bool:
        if entry is None:
            return False
        card_id = self._card_id_for_entry(entry.entry_id)
        if card_id is None:
            return False
        # why: the orchestrator requeues a halted flow as resume:<slot> or acceptance:<slot>, which names no card
        self._entry_cards.update({prefix + slot_id: card_id for prefix in _SLOT_ENTRY_PREFIXES})
        started_at = self._launch_times.pop(slot_id, None)
        if started_at is None:
            started_at = self._persisted_launch_time(slot_id)
        if started_at is None:
            started_at = now
        return self.settle(slot_id, card_id, flow_state, AttemptWindow(started_at, now), now)

    def split_parked(self, entries: Iterable[WorkEntry]) -> tuple[list[WorkEntry], list[WorkEntry]]:
        parked: dict[str, bool] = {}
        kept: list[WorkEntry] = []
        budget_parked: list[WorkEntry] = []
        for entry in entries:
            card_id = self._card_id_for_entry(entry.entry_id)
            if card_id is not None and card_id not in parked:
                parked[card_id] = self.park_log.is_parked(card_id)
            if card_id is not None and parked[card_id]:
                budget_parked.append(entry)
            else:
                kept.append(entry)
        return kept, budget_parked

    def unparked(self, entries: Iterable[WorkEntry]) -> list[WorkEntry]:
        kept, _parked = self.split_parked(entries)
        return kept
