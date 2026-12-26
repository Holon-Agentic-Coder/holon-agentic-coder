from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sandbox_executor.orchestration.card_moves import COLUMN_READY
from sandbox_executor.orchestration.github_budget import GitHubRequestBudget
from sandbox_executor.orchestration.launch_ledger import LaunchLedger
from sandbox_executor.orchestration.slot_card_moves import SlotCardMoves
from sandbox_executor.orchestration.slot_orchestrator import SlotOrchestrator
from sandbox_executor.orchestration.slot_stage_budgets import BUDGETS_FILE, SlotStageBudgets
from tests.orchestration.slot_rigs import LEDGER_FILE, RecordingMover, card_moves_to
from tests.orchestration.test_slot_orchestrator_card_moves import _NOW, CardMoveRig, _card


def _write_flow_state(tmp_path: Path, status: str, tokens: int) -> None:
    state = {"status": status, "tokens_in": tokens // 2, "tokens_out": tokens - tokens // 2}
    (tmp_path / "state" / "state-slot-1.json").write_text(json.dumps(state), encoding="utf-8")


@dataclass(frozen=True)
class FinishedCard:
    mover: RecordingMover
    orchestrator: SlotOrchestrator
    payload: dict[str, Any]


def _start_and_finish(tmp_path: Path, status: str, tokens: int, *, budgets: bool = True) -> FinishedCard:
    mover = RecordingMover()
    orchestrator = CardMoveRig([_card("card-1")], mover=mover).start(tmp_path)
    orchestrator.run_pass()
    if budgets:
        limits = [{"stage": "flow", "max_tokens": 1000}]
        (tmp_path / "state" / BUDGETS_FILE).write_text(json.dumps(limits), encoding="utf-8")
    _write_flow_state(tmp_path, status, tokens)
    return FinishedCard(mover, orchestrator, orchestrator.run_pass())


def _payload_entry_ids(payload: dict[str, Any]) -> set[str]:
    slot_ids = {slot["entry_id"] for slot in payload["slots"]}
    return slot_ids | {entry["entry_id"] for entry in payload["queue"]}


def _card_launches(tmp_path: Path) -> list[dict[str, object]]:
    rows = LaunchLedger(tmp_path / "state" / LEDGER_FILE).rows()
    return [row for row in rows if row.get("kind") == "launch" and row.get("entry_id") == "card-1"]


def _notify_ids(tmp_path: Path) -> list[object]:
    rows = LaunchLedger(tmp_path / "state" / LEDGER_FILE).rows()
    return [row["slot_id"] for row in rows if row.get("kind") == "notify"]


def test_a_card_over_its_limit_is_parked_on_the_board_and_not_requeued(tmp_path: Path) -> None:
    finished = _start_and_finish(tmp_path, "halted", 1200)
    assert ("card-1", COLUMN_READY) in finished.mover.calls
    entry_ids = _payload_entry_ids(finished.payload)
    assert not entry_ids & {"card-1", "resume:slot-1", "acceptance:slot-1"}


def test_the_over_limit_card_is_reported_once_over_two_passes(tmp_path: Path) -> None:
    finished = _start_and_finish(tmp_path, "parked", 1200)
    finished.orchestrator.run_pass()
    assert _notify_ids(tmp_path) == ["budget:card-1"]
    assert finished.mover.calls.count(("card-1", COLUMN_READY)) == 1


def test_a_parked_card_is_never_relaunched_on_a_later_pass(tmp_path: Path) -> None:
    finished = _start_and_finish(tmp_path, "parked", 1200)
    # why: the finished state file stays, so without the park the ledger would relaunch the card on the next pass
    finished.orchestrator.run_pass()
    payload = finished.orchestrator.run_pass()
    assert len(_card_launches(tmp_path)) == 1
    assert "card-1" not in _payload_entry_ids(payload)


def test_a_card_under_its_limit_is_requeued_as_before(tmp_path: Path) -> None:
    finished = _start_and_finish(tmp_path, "halted", 400)
    assert "resume:slot-1" in _payload_entry_ids(finished.payload)
    assert ("card-1", COLUMN_READY) not in finished.mover.calls


def test_without_a_budget_file_the_exit_actions_are_unchanged(tmp_path: Path) -> None:
    finished = _start_and_finish(tmp_path, "parked", 1200, budgets=False)
    assert ("card-1", COLUMN_READY) in finished.mover.calls
    assert _notify_ids(tmp_path) == ["slot-1"]
    assert len(card_moves_to(tmp_path / "state", COLUMN_READY)) == 1


def test_an_explicit_resume_lets_the_card_be_picked_again(tmp_path: Path) -> None:
    finished = _start_and_finish(tmp_path, "parked", 1200)
    ledger = LaunchLedger(tmp_path / "state" / LEDGER_FILE)
    card_moves = SlotCardMoves(
        mover=None, budget=GitHubRequestBudget(read_json=lambda _key: None, remaining_calls=lambda: 500), ledger=ledger
    )
    stage_budgets = SlotStageBudgets(tmp_path / "state", ledger, card_moves)
    assert (
        stage_budgets.park_log.resume(
            "card-1", "holon slot resume card-1", datetime.fromtimestamp(_NOW, UTC).isoformat()
        )
        is True
    )
    payload = finished.orchestrator.run_pass()
    assert len(_card_launches(tmp_path)) == 2
    assert payload["slots"][0]["entry_id"] == "card-1"


def test_a_resumed_card_that_goes_over_its_limit_is_parked(tmp_path: Path) -> None:
    finished = _start_and_finish(tmp_path, "halted", 600)
    assert finished.payload["slots"][0]["entry_id"] == "resume:slot-1"
    _write_flow_state(tmp_path, "halted", 600)
    payload = finished.orchestrator.run_pass()
    assert ("card-1", COLUMN_READY) in finished.mover.calls
    assert _notify_ids(tmp_path) == ["budget:card-1"]
    assert not _payload_entry_ids(payload) & {"card-1", "resume:slot-1", "acceptance:slot-1"}


def test_a_slot_with_only_a_budget_parked_card_records_all_cards_parked(tmp_path: Path) -> None:
    finished = _start_and_finish(tmp_path, "parked", 1200)
    finished.orchestrator.run_pass()
    rows = LaunchLedger(tmp_path / "state" / LEDGER_FILE).rows()
    idle_causes = [row["cause"] for row in rows if row.get("kind") == "idle" and row.get("slot_id") == "slot-1"]
    assert idle_causes
    assert idle_causes[-1] == "all_cards_parked"
