from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sandbox_executor.orchestration.stage_metrics import StageMetricsLog, card_totals

PARK_ROW = "budget_park"
RESUME_ROW = "budget_resume"
LIMIT_TOKENS = "tokens"
LIMIT_SECONDS = "seconds"
BLANK_RESUME_MESSAGE = "a resume needs the explicit command that asked for it"


@dataclass(frozen=True)
class StageBudget:
    stage: str
    max_tokens: int | None = None
    max_seconds: float | None = None


@dataclass(frozen=True)
class StageSpend:
    attempts: int
    tokens: int
    seconds: float


@dataclass(frozen=True)
class BudgetExceeded:
    card_id: str
    stage: str
    limit_name: str
    limit: float
    spent: float


def _int_total(totals: dict[str, object], field: str) -> int:
    value = totals[field]
    return value if isinstance(value, int) else 0


def _float_total(totals: dict[str, object], field: str) -> float:
    value = totals[field]
    return float(value) if isinstance(value, int | float) else 0.0


def spend_of_card_stage(rows: list[dict[str, Any]], card_id: str, stage: str) -> StageSpend:
    stage_rows = [row for row in rows if row.get("stage") == stage]
    # why: a row without usable timestamps adds zero seconds so a partial metrics row never aborts a budget check
    totals = card_totals(stage_rows, card_id)
    return StageSpend(
        attempts=_int_total(totals, "attempts"),
        tokens=_int_total(totals, "tokens_in") + _int_total(totals, "tokens_out"),
        seconds=_float_total(totals, "seconds"),
    )


def _exceeded_limit(card_id: str, budget: StageBudget, spend: StageSpend) -> BudgetExceeded | None:
    if budget.max_tokens is not None and spend.tokens > budget.max_tokens:
        return BudgetExceeded(card_id, budget.stage, LIMIT_TOKENS, budget.max_tokens, spend.tokens)
    if budget.max_seconds is not None and spend.seconds > budget.max_seconds:
        return BudgetExceeded(card_id, budget.stage, LIMIT_SECONDS, budget.max_seconds, spend.seconds)
    return None


def exceeded_budget(rows: list[dict[str, Any]], card_id: str, budgets: Sequence[StageBudget]) -> BudgetExceeded | None:
    for budget in budgets:
        exceeded = _exceeded_limit(card_id, budget, spend_of_card_stage(rows, card_id, budget.stage))
        if exceeded is not None:
            return exceeded
    return None


def _plain_number(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else str(value)


def exceeded_text(exceeded: BudgetExceeded) -> str:
    return (
        f"{exceeded.card_id} exceeded the {exceeded.stage} {exceeded.limit_name} budget of "
        f"{_plain_number(exceeded.limit)} with {_plain_number(exceeded.spent)} spent"
    )


class BudgetParkLog:
    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)

    def _append(self, row: dict[str, object]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, sort_keys=True) + "\n")

    def _latest_row(self, card_id: str) -> dict[str, Any] | None:
        card_rows = [
            row
            for row in StageMetricsLog(self._path).rows()
            if row.get("kind") in (PARK_ROW, RESUME_ROW) and row.get("card_id") == card_id
        ]
        return card_rows[-1] if card_rows else None

    def is_parked(self, card_id: str) -> bool:
        latest = self._latest_row(card_id)
        return latest is not None and latest.get("kind") == PARK_ROW

    def parked(self, card_id: str) -> BudgetExceeded | None:
        latest = self._latest_row(card_id)
        if latest is None or latest.get("kind") != PARK_ROW:
            return None
        return BudgetExceeded(
            card_id=latest["card_id"],
            stage=latest["stage"],
            limit_name=latest["limit_name"],
            limit=float(latest["limit"]),
            spent=float(latest["spent"]),
        )

    def park(self, exceeded: BudgetExceeded, timestamp: str) -> bool:
        if self.is_parked(exceeded.card_id):
            return False
        self._append(
            {
                "kind": PARK_ROW,
                "card_id": exceeded.card_id,
                "stage": exceeded.stage,
                "limit_name": exceeded.limit_name,
                "limit": exceeded.limit,
                "spent": exceeded.spent,
                "timestamp": timestamp,
            }
        )
        return True

    def resume(self, card_id: str, command: str, timestamp: str) -> bool:
        if not command.strip():
            raise ValueError(BLANK_RESUME_MESSAGE)
        if not self.is_parked(card_id):
            return False
        self._append({"kind": RESUME_ROW, "card_id": card_id, "command": command, "timestamp": timestamp})
        return True


def park_if_exceeded(
    rows: list[dict[str, Any]],
    card_id: str,
    budgets: Sequence[StageBudget],
    log: BudgetParkLog,
    timestamp: str,
) -> BudgetExceeded | None:
    exceeded = exceeded_budget(rows, card_id, budgets)
    if exceeded is None:
        return None
    return exceeded if log.park(exceeded, timestamp) else None
