from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sandbox_executor.orchestration.card_moves import COLUMN_READY
from sandbox_executor.orchestration.github_budget import GitHubRequestBudget
from sandbox_executor.orchestration.launch_ledger import LaunchLedger
from sandbox_executor.orchestration.metrics_summary import summarise
from sandbox_executor.orchestration.slot_card_moves import SlotCardMoves
from sandbox_executor.orchestration.slot_stage_budgets import (
    BUDGETS_FILE,
    METRICS_FILE,
    PARK_FILE,
    AttemptWindow,
    SlotStageBudgets,
)
from sandbox_executor.orchestration.stage_budgets import StageBudget
from sandbox_executor.orchestration.stage_metrics import StageMetricsLog
from sandbox_executor.orchestration.work_queue import WorkEntry
from tests.orchestration.slot_rigs import LEDGER_FILE, RecordingMover

_NOW = 5000.0


class BudgetRig:
    def __init__(self, tmp_path: Path, limits: list[dict[str, object]] | None = None) -> None:
        tmp_path.mkdir(parents=True, exist_ok=True)
        if limits is not None:
            (tmp_path / BUDGETS_FILE).write_text(json.dumps(limits), encoding="utf-8")
        self.state_dir = tmp_path
        self.mover = RecordingMover()
        self.ledger = LaunchLedger(tmp_path / LEDGER_FILE)
        self.metrics = StageMetricsLog(tmp_path / METRICS_FILE)
        card_moves = SlotCardMoves(
            mover=self.mover,
            budget=GitHubRequestBudget(read_json=lambda _key: None, remaining_calls=lambda: 500),
            ledger=self.ledger,
        )
        self.budgets = SlotStageBudgets(tmp_path, self.ledger, card_moves)

    def settle(self, seconds: float, flow_state: dict[str, object] | None = None, slot_id: str = "slot-1") -> bool:
        state = flow_state if flow_state is not None else {"status": "parked"}
        return self.budgets.settle(slot_id, "card-1", state, AttemptWindow(_NOW - seconds, _NOW), _NOW)

    def notify_rows(self) -> list[dict[str, object]]:
        return [row for row in self.ledger.rows() if row.get("kind") == "notify"]

    def park_rows(self) -> list[dict[str, object]]:
        return [row for row in StageMetricsLog(self.state_dir / PARK_FILE).rows() if row.get("kind") == "budget_park"]


def test_no_budget_file_means_nothing_is_parked(tmp_path: Path) -> None:
    rig = BudgetRig(tmp_path)
    assert rig.settle(10_000.0, {"status": "parked", "tokens_in": 10**9, "tokens_out": 10**9}) is False
    assert rig.mover.calls == []
    assert not (tmp_path / PARK_FILE).exists()


def test_a_malformed_budget_file_is_ignored(tmp_path: Path) -> None:
    rig = BudgetRig(tmp_path)
    (tmp_path / BUDGETS_FILE).write_text("{not json", encoding="utf-8")
    assert rig.budgets.budgets() == ()
    (tmp_path / BUDGETS_FILE).write_text(json.dumps({"stage": "flow", "max_seconds": 1}), encoding="utf-8")
    assert rig.budgets.budgets() == ()


def test_an_entry_with_a_bad_limit_is_skipped(tmp_path: Path) -> None:
    rig = BudgetRig(
        tmp_path,
        [
            {"stage": "flow", "max_seconds": "60"},
            {"stage": "flow", "max_tokens": True},
            {"stage": 3, "max_seconds": 60},
            {"stage": "flow", "max_tokens": float("inf")},
            {"stage": "flow", "max_seconds": float("nan")},
            {"stage": "flow", "max_tokens": 1000, "max_seconds": 60},
        ],
    )
    assert rig.budgets.budgets() == (StageBudget(stage="flow", max_tokens=1000, max_seconds=60.0),)


def test_a_finished_flow_is_recorded_as_a_stage_attempt_with_its_seconds(tmp_path: Path) -> None:
    rig = BudgetRig(tmp_path)
    rig.settle(120.0, {"status": "halted"})
    rows = rig.metrics.rows()
    assert len(rows) == 1
    row = rows[0]
    assert row["stage"] == "flow"
    assert row["exit_class"] == "halted"
    assert row["ended_at"] - row["started_at"] == pytest.approx(120.0)
    assert row["tokens_in"] == "not_measured"
    assert row["tokens_out"] == "not_measured"
    assert (row["agent"], row["model"]) == ("", "")


def test_tokens_in_the_flow_state_count_toward_the_token_limit(tmp_path: Path) -> None:
    rig = BudgetRig(tmp_path, [{"stage": "flow", "max_tokens": 1000}])
    assert rig.settle(1.0, {"status": "halted", "stage": "flow", "tokens_in": True, "tokens_out": 2000}) is True
    assert rig.metrics.rows()[0]["tokens_in"] == "not_measured"

    other = BudgetRig(tmp_path / "other", [{"stage": "flow", "max_tokens": 1000}])
    assert other.settle(1.0, {"status": "halted", "stage": "flow", "tokens_in": 600, "tokens_out": 500}) is True


def test_a_card_over_its_time_limit_is_parked_once(tmp_path: Path) -> None:
    rig = BudgetRig(tmp_path, [{"stage": "flow", "max_seconds": 60}])
    assert rig.settle(90.0) is True
    assert rig.settle(90.0) is True
    assert len(rig.park_rows()) == 1


def test_the_park_moves_the_card_and_notifies_once_under_a_card_specific_id(tmp_path: Path) -> None:
    rig = BudgetRig(tmp_path, [{"stage": "flow", "max_seconds": 60}])
    rig.settle(90.0)
    assert rig.mover.calls == [("card-1", COLUMN_READY)]
    notify_rows = rig.notify_rows()
    assert len(notify_rows) == 1
    assert notify_rows[0]["slot_id"] == "budget:card-1"
    assert "slot-1" not in rig.ledger.park_notified_slot_ids()


def test_a_second_settle_of_a_parked_card_neither_moves_nor_notifies_again(tmp_path: Path) -> None:
    rig = BudgetRig(tmp_path, [{"stage": "flow", "max_seconds": 60}])
    rig.settle(90.0)
    assert rig.settle(5.0) is True
    assert rig.mover.calls == [("card-1", COLUMN_READY)]
    assert len(rig.notify_rows()) == 1


def test_every_attempt_of_the_card_counts_across_launch_and_resume(tmp_path: Path) -> None:
    rig = BudgetRig(tmp_path, [{"stage": "flow", "max_seconds": 60}])
    assert rig.settle(40.0, slot_id="slot-1") is False
    assert rig.settle(40.0, slot_id="slot-2") is True
    assert rig.mover.calls == [("card-1", COLUMN_READY)]


def test_resume_with_a_command_clears_the_park(tmp_path: Path) -> None:
    rig = BudgetRig(tmp_path, [{"stage": "flow", "max_seconds": 60}])
    rig.settle(90.0)
    assert (
        rig.budgets.park_log.resume("card-1", "holon slot resume card-1", datetime.fromtimestamp(_NOW, UTC).isoformat())
        is True
    )
    assert rig.budgets.park_log.is_parked("card-1") is False


def test_a_blank_resume_command_is_refused(tmp_path: Path) -> None:
    rig = BudgetRig(tmp_path, [{"stage": "flow", "max_seconds": 60}])
    rig.settle(90.0)
    with pytest.raises(ValueError):
        rig.budgets.park_log.resume("card-1", "  ", datetime.fromtimestamp(_NOW, UTC).isoformat())
    assert rig.budgets.park_log.is_parked("card-1") is True


def test_settle_exit_without_a_card_entry_does_nothing(tmp_path: Path) -> None:
    rig = BudgetRig(tmp_path, [{"stage": "flow", "max_seconds": 0}])
    assert rig.budgets.settle_exit("slot-1", None, {"status": "parked"}, _NOW) is False
    resume_entry = WorkEntry(entry_id="resume:slot-1", pick_class="resumable_halted")
    assert rig.budgets.settle_exit("slot-1", resume_entry, {"status": "parked"}, _NOW) is False
    assert rig.metrics.rows() == []


def test_settle_exit_measures_from_the_launch(tmp_path: Path) -> None:
    rig = BudgetRig(tmp_path)
    rig.budgets.launched("slot-1", _NOW - 30.0)
    card_entry = WorkEntry(entry_id="card-1", pick_class="ready")
    assert rig.budgets.settle_exit("slot-1", card_entry, {"status": "halted"}, _NOW) is False
    row = rig.metrics.rows()[0]
    assert row["ended_at"] - row["started_at"] == pytest.approx(30.0)


def test_a_resumed_attempt_counts_toward_the_card_that_halted(tmp_path: Path) -> None:
    rig = BudgetRig(tmp_path, [{"stage": "flow", "max_seconds": 60}])
    card_entry = WorkEntry(entry_id="card-1", pick_class="ready")
    rig.budgets.launched("slot-1", _NOW - 40.0)
    assert rig.budgets.settle_exit("slot-1", card_entry, {"status": "halted"}, _NOW) is False
    resume_entry = WorkEntry(entry_id="resume:slot-1", pick_class="resumable_halted")
    rig.budgets.launched("slot-2", _NOW - 40.0)
    assert rig.budgets.settle_exit("slot-2", resume_entry, {"status": "halted"}, _NOW) is True
    assert [row["card_id"] for row in rig.metrics.rows()] == ["card-1", "card-1"]


def test_unparked_drops_only_parked_cards(tmp_path: Path) -> None:
    rig = BudgetRig(tmp_path, [{"stage": "flow", "max_seconds": 60}])
    card_entry = WorkEntry(entry_id="card-1", pick_class="ready")
    rig.budgets.launched("slot-1", _NOW - 90.0)
    rig.budgets.settle_exit("slot-1", card_entry, {"status": "halted"}, _NOW)
    entries = [
        card_entry,
        WorkEntry(entry_id="card-2", pick_class="ready"),
        WorkEntry(entry_id="resume:slot-1", pick_class="resumable_halted"),
        WorkEntry(entry_id="acceptance:slot-1", pick_class="unmet_acceptance"),
        WorkEntry(entry_id="resume:slot-2", pick_class="resumable_halted"),
    ]
    kept = [entry.entry_id for entry in rig.budgets.unparked(entries)]
    assert kept == ["card-2", "resume:slot-2"]


def _stage_token_state(tokens_in: int, tokens_out: int) -> dict[str, object]:
    return {"status": "halted", "stage_token_totals": {"execute": {"tokens_in": tokens_in, "tokens_out": tokens_out}}}


def test_per_stage_totals_become_zero_duration_stage_rows_that_park_once(tmp_path: Path) -> None:
    rig = BudgetRig(tmp_path, [{"stage": "execute", "max_tokens": 100}])
    assert rig.settle(30.0, _stage_token_state(60, 20)) is False
    assert rig.settle(30.0, _stage_token_state(110, 40)) is True
    assert rig.settle(30.0, _stage_token_state(110, 40)) is True
    execute_rows = [row for row in rig.metrics.rows() if row["stage"] == "execute"]
    assert [(row["tokens_in"], row["tokens_out"]) for row in execute_rows] == [(60, 20), (50, 20)]
    assert all(row["started_at"] == row["ended_at"] == _NOW for row in execute_rows)
    assert [row["stage"] for row in rig.metrics.rows()].count("flow") == 3
    assert len(rig.park_rows()) == 1 and len(rig.notify_rows()) == 1
    assert rig.mover.calls == [("card-1", COLUMN_READY)]


def test_a_state_without_stage_totals_writes_only_the_flow_row(tmp_path: Path) -> None:
    rig = BudgetRig(tmp_path, [{"stage": "execute", "max_tokens": 100}])
    assert rig.settle(30.0, {"status": "halted", "tokens_in": 500, "tokens_out": 500}) is False
    assert [row["stage"] for row in rig.metrics.rows()] == ["flow"]


def test_a_legacy_stage_row_counts_toward_its_stage_and_is_not_doubled(tmp_path: Path) -> None:
    rig = BudgetRig(tmp_path)
    legacy = {"stage": "execute", "tokens_in": 60, "tokens_out": 20, **_stage_token_state(60, 20)}
    rig.settle(30.0, legacy)
    assert [(row["stage"], row["tokens_in"]) for row in rig.metrics.rows()] == [("execute", 60)]


def test_one_settle_with_stage_totals_summarises_as_one_attempt(tmp_path: Path) -> None:
    rig = BudgetRig(tmp_path)
    state = {
        "status": "ready",
        "stage_token_totals": {
            "execute": {"tokens_in": 9, "tokens_out": 1},
            "review": {"tokens_in": 4, "tokens_out": 2},
        },
    }
    rig.settle(30.0, state)
    totals = summarise(rig.metrics.rows())["per_card"]["card-1"]
    assert isinstance(totals, dict)
    assert totals["attempts"] == 1
    assert totals["review_iterations"] == 0
    assert totals["clean_finish_rate"] == 1.0


def test_settle_exit_recovers_launch_time_from_ledger_after_restart(tmp_path: Path) -> None:
    rig = BudgetRig(tmp_path)
    rig.ledger.append_row(
        {
            "kind": "launch",
            "slot_id": "slot-1",
            "entry_id": "card-1",
            "entry_class": "ready",
            "outcome": "launched",
            "timestamp": _NOW - 75.0,
        }
    )
    restarted = BudgetRig(tmp_path)
    card_entry = WorkEntry(entry_id="card-1", pick_class="ready")
    assert restarted.budgets.settle_exit("slot-1", card_entry, {"status": "halted"}, _NOW) is False
    row = restarted.metrics.rows()[0]
    assert row["ended_at"] - row["started_at"] == pytest.approx(75.0)


def test_settle_exit_recovers_resumed_card_id_from_ledger_after_restart(tmp_path: Path) -> None:
    rig = BudgetRig(tmp_path)
    rig.ledger.append_row(
        {
            "kind": "launch",
            "slot_id": "slot-1",
            "entry_id": "card-1",
            "entry_class": "ready",
            "outcome": "launched",
            "timestamp": _NOW - 120.0,
        }
    )
    rig.ledger.append_row(
        {
            "kind": "launch",
            "slot_id": "slot-1",
            "entry_id": "resume:slot-1",
            "entry_class": "resumable_halted",
            "outcome": "launched",
            "timestamp": _NOW - 50.0,
        }
    )
    restarted = BudgetRig(tmp_path)
    resume_entry = WorkEntry(entry_id="resume:slot-1", pick_class="resumable_halted")
    assert restarted.budgets.settle_exit("slot-1", resume_entry, {"status": "ready"}, _NOW) is False
    row = restarted.metrics.rows()[0]
    assert row["card_id"] == "card-1"
    assert row["ended_at"] - row["started_at"] == pytest.approx(50.0)
