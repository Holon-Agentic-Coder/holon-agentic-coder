from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from tests.hermetic_fixtures import REPO_ROOT

LEDGER_DIR = os.path.join("holon-knowledge", "ledger")
_INTENT, _PLAN = "I-1787048466-first/_", "I-1787048466-first/P-1787048480/_"
_ROWS: dict[str, list[dict[str, object]]] = {
    "intents.jsonl": [
        {"branch": _INTENT, "slug": "first", "goal": "First goal", "labels": ["executor"], "status": "proposed"},
        {"branch": "I-1787051498-second/_", "slug": "second", "goal": "Second goal", "status": "proposed"},
    ],
    "plans.jsonl": [
        {"plan_id": "P-1787048480", "intent_branch": _INTENT, "agent": "claude-agent", "ev": 18.0},
        {"plan_id": "P-1787051525", "intent_branch": "I-1787051498-second/_", "agent": "claude-agent", "ev": 31.0},
    ],
    "executions.jsonl": [
        {"execution_id": "E-1787049387", "plan_branch": _PLAN, "status": "success", "summary": "First plan executed"},
        {"execution_id": "E-1787049387", "action_id": "A-1", "action": "review", "outcome": "failed"},
    ],
}
_PENDING_ROWS: dict[str, dict[str, object]] = {
    "intents": {"branch": "I-1787563553-third/_", "slug": "third", "goal": "Third goal", "status": "proposed"},
    "plans": {"plan_id": "P-1787563567", "intent_branch": "I-1787563553-third/_", "ev": 38.0},
    "executions": {"execution_id": "E-1787563716", "action_id": "A-2", "action": "review", "outcome": "success"},
}
_CREATED_AT = "2026-08-18T10:21:07Z"


def _write_rows(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps({**row, "created_at": _CREATED_AT}) + "\n" for row in rows), encoding="utf-8")


def write_stand_in_ledgers(root: Path) -> None:
    ledger_dir = root / LEDGER_DIR
    for name, rows in _ROWS.items():
        _write_rows(ledger_dir / name, rows)
    for kind, row in _PENDING_ROWS.items():
        _write_rows(ledger_dir / "pending" / kind / "I-1787563553-third.jsonl", [row])


@dataclass(frozen=True)
class CheckoutLedgerStandIn:
    root: Path

    def ledger_for(self, ledger: str) -> str:
        relative = os.path.relpath(os.path.realpath(ledger), os.path.realpath(REPO_ROOT))
        return str(self.root / relative) if os.path.dirname(relative) == LEDGER_DIR else ledger

    def repository_for(self, repo_dir: str) -> str:
        return str(self.root) if os.path.realpath(repo_dir) == os.path.realpath(REPO_ROOT) else repo_dir
