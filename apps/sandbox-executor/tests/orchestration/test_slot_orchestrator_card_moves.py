from __future__ import annotations

import json
from pathlib import Path

from sandbox_executor.orchestration.card_moves import (
    CAUSE_MOVE_FAILED,
    COLUMN_IN_PROGRESS,
    COLUMN_READY,
)
from sandbox_executor.orchestration.github_budget import QUOTA_EXHAUSTED_CAUSE, GitHubRequestBudget
from sandbox_executor.orchestration.host_limits import HostReading
from sandbox_executor.orchestration.launch_ledger import LaunchLedger
from sandbox_executor.orchestration.slot_card_moves import card_id_for_entry
from sandbox_executor.orchestration.slot_orchestrator import LaunchedChild, OrchestratorSeams, SlotOrchestrator
from sandbox_executor.orchestration.slot_table import SlotRow
from tests.orchestration.slot_rigs import LEDGER_FILE, RecordingMover, card_moves_to

_NOW = 1000.0


class StubLauncher:
    # why: poll reports None while the child runs and the set exit code once gone, matching the real handle's shape
    def __init__(self, exit_code: int | None = None) -> None:
        self.exit_codes: dict[str, int | None] = {}
        self._exit_code = exit_code

    def launch(self, row: SlotRow, child_env: dict[str, str]) -> LaunchedChild:
        self.exit_codes[row.slot_id] = self._exit_code
        return LaunchedChild(poll=lambda: self.exit_codes.get(row.slot_id))

    def reap(self) -> dict[str, int]:
        return {slot: code for slot, code in self.exit_codes.items() if code is not None}


class CardMoveRig:
    def __init__(
        self,
        cards: list[dict[str, object]],
        *,
        mover: RecordingMover | None = None,
        remaining: int | None = None,
        exit_code: int | None = None,
    ) -> None:
        self.cards = cards
        self.launcher = StubLauncher(exit_code)
        self.remaining = remaining
        self.mover = mover

    def start(self, tmp_path: Path) -> SlotOrchestrator:
        self.ledger = LaunchLedger(tmp_path / "state" / LEDGER_FILE)
        table = tmp_path / "slots.json"
        table.write_text(
            json.dumps(
                [
                    {
                        "slot_id": "slot-1",
                        "agent": "pi-agent/test",
                        "model": "m1",
                        "runner_class": "local",
                        "env_var_names": [],
                        "enabled": True,
                    }
                ]
            ),
            encoding="utf-8",
        )
        budget = GitHubRequestBudget(read_json=lambda _key: None, remaining_calls=lambda: self.remaining)
        seams = OrchestratorSeams(
            launcher=self.launcher,
            now=lambda: _NOW,
            sleep=lambda _seconds: None,
            host_probe=lambda: HostReading(cpu_load=0.5, free_memory_mb=8_192.0),
            read_open_pr_files=lambda: frozenset(),
            read_intent_cards=lambda: tuple(self.cards),
            budget=None if self.remaining is None else budget,
            card_mover=self.mover,
        )
        return SlotOrchestrator(
            slot_table_path=table,
            state_dir=tmp_path / "state",
            lease_dir=tmp_path / "leases",
            grace_seconds=5.0,
            seams=seams,
        )

    def write_flow_state(self, tmp_path: Path, status: str) -> None:
        state_dir = tmp_path / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "state-slot-1.json").write_text(json.dumps({"status": status}), encoding="utf-8")


def _card(entry_id: str) -> dict[str, object]:
    return {"entry_id": entry_id, "files": [], "launch_ready": True}


def test_a_launched_card_moves_to_in_progress(tmp_path: Path) -> None:
    mover = RecordingMover()
    rig = CardMoveRig([_card("card-1")], mover=mover)
    orchestrator = rig.start(tmp_path)
    payload = orchestrator.run_pass()
    assert payload["slots"][0]["state"] == "running"
    assert mover.calls == [("card-1", COLUMN_IN_PROGRESS)]
    rows = rig.ledger.card_move_rows()
    assert rows == [
        {
            "kind": "card_move",
            "slot_id": "slot-1",
            "card_id": "card-1",
            "column": COLUMN_IN_PROGRESS,
            "moved": True,
            "cause": None,
            "timestamp": _NOW,
        }
    ]


def test_a_failed_launch_moves_no_card(tmp_path: Path) -> None:
    mover = RecordingMover()
    rig = CardMoveRig([_card("card-1")], mover=mover, exit_code=1)
    orchestrator = rig.start(tmp_path)
    payload = orchestrator.run_pass()
    assert payload["slots"][0]["state"] == "open"
    assert mover.calls == []
    assert rig.ledger.card_move_rows() == []


def test_a_parked_flow_moves_its_card_back_to_ready(tmp_path: Path) -> None:
    mover = RecordingMover()
    rig = CardMoveRig([_card("card-1")], mover=mover)
    orchestrator = rig.start(tmp_path)
    orchestrator.run_pass()
    rig.write_flow_state(tmp_path, "parked")
    orchestrator.run_pass()
    assert ("card-1", COLUMN_READY) in mover.calls
    park_rows = card_moves_to(tmp_path / "state", COLUMN_READY)
    assert len(park_rows) == 1
    assert park_rows[0]["moved"] is True
    assert park_rows[0]["cause"] is None


def test_a_park_moves_the_card_once_across_passes(tmp_path: Path) -> None:
    mover = RecordingMover()
    rig = CardMoveRig([_card("card-1")], mover=mover)
    orchestrator = rig.start(tmp_path)
    orchestrator.run_pass()
    rig.write_flow_state(tmp_path, "parked")
    orchestrator.run_pass()
    # why: with the state file gone the relaunched flow counts as running, so later passes cannot park it again
    (tmp_path / "state" / "state-slot-1.json").unlink()
    orchestrator.run_pass()
    assert mover.calls.count(("card-1", COLUMN_READY)) == 1
    assert len(card_moves_to(tmp_path / "state", COLUMN_READY)) == 1


def test_a_relaunched_flow_that_parks_again_moves_its_card_back_to_ready(tmp_path: Path) -> None:
    mover = RecordingMover()
    rig = CardMoveRig([_card("card-1")], mover=mover)
    orchestrator = rig.start(tmp_path)
    orchestrator.run_pass()
    rig.write_flow_state(tmp_path, "parked")
    orchestrator.run_pass()
    orchestrator.run_pass()
    park_rows = card_moves_to(tmp_path / "state", COLUMN_READY)
    assert len(park_rows) == 2
    assert all(row["moved"] is True for row in park_rows)
    notify_rows = [row for row in rig.ledger.rows() if row.get("kind") == "notify"]
    assert len(notify_rows) == 1


def test_a_ready_flow_requests_acceptance_and_moves_no_card(tmp_path: Path) -> None:
    mover = RecordingMover()
    rig = CardMoveRig([_card("card-1")], mover=mover)
    orchestrator = rig.start(tmp_path)
    orchestrator.run_pass()
    rig.write_flow_state(tmp_path, "ready")
    payload = orchestrator.run_pass()
    assert payload["slots"][0]["entry_id"] == "acceptance:slot-1"
    assert mover.calls == [("card-1", COLUMN_IN_PROGRESS)]
    assert len(rig.ledger.card_move_rows()) == 1


def test_a_halted_flow_that_requeues_moves_no_card(tmp_path: Path) -> None:
    mover = RecordingMover()
    rig = CardMoveRig([_card("card-1")], mover=mover)
    orchestrator = rig.start(tmp_path)
    orchestrator.run_pass()
    rig.write_flow_state(tmp_path, "halted")
    orchestrator.run_pass()
    assert mover.calls == [("card-1", COLUMN_IN_PROGRESS)]
    assert len(rig.ledger.card_move_rows()) == 1


def test_pending_entries_are_not_cards() -> None:
    assert card_id_for_entry("card-1") == "card-1"
    assert card_id_for_entry("acceptance:slot-1") is None
    assert card_id_for_entry("resume:slot-1") is None


def test_no_mover_injected_writes_no_card_move_rows(tmp_path: Path) -> None:
    rig = CardMoveRig([_card("card-1")])
    orchestrator = rig.start(tmp_path)
    orchestrator.run_pass()
    rig.write_flow_state(tmp_path, "parked")
    orchestrator.run_pass()
    assert rig.ledger.card_move_rows() == []


def test_a_failing_mover_is_recorded_and_the_launch_still_counts(tmp_path: Path) -> None:
    mover = RecordingMover(fails=True)
    rig = CardMoveRig([_card("card-1")], mover=mover)
    orchestrator = rig.start(tmp_path)
    payload = orchestrator.run_pass()
    assert payload["slots"][0]["state"] == "running"
    rows = rig.ledger.card_move_rows()
    assert len(rows) == 1
    assert rows[0]["moved"] is False
    assert rows[0]["cause"] == CAUSE_MOVE_FAILED


def test_an_exhausted_budget_skips_the_park_move_and_records_the_cause(tmp_path: Path) -> None:
    mover = RecordingMover()
    rig = CardMoveRig([_card("card-1")], mover=mover, remaining=500)
    orchestrator = rig.start(tmp_path)
    orchestrator.run_pass()
    rig.remaining = 0
    rig.write_flow_state(tmp_path, "parked")
    orchestrator.run_pass()
    assert mover.calls == [("card-1", COLUMN_IN_PROGRESS)]
    assert rig.ledger.park_notified_slot_ids() == {"slot-1"}
    park_rows = card_moves_to(tmp_path / "state", COLUMN_READY)
    assert len(park_rows) == 1
    assert park_rows[0]["moved"] is False
    assert park_rows[0]["cause"] == QUOTA_EXHAUSTED_CAUSE
