from __future__ import annotations

import json
from pathlib import Path

from sandbox_executor.orchestration.card_moves import COLUMN_IN_PROGRESS, COLUMN_READY
from sandbox_executor.orchestration.flow_exit import flow_state_path
from sandbox_executor.orchestration.host_limits import HostReading
from sandbox_executor.orchestration.launch_ledger import LaunchLedger
from sandbox_executor.orchestration.slot_gate import close_all_slots, close_slots, reopen_slots
from sandbox_executor.orchestration.slot_keeper import active_leases
from sandbox_executor.orchestration.slot_orchestrator import LaunchedChild, OrchestratorSeams, SlotOrchestrator
from sandbox_executor.orchestration.slot_table import SlotRow


def _write_table(tmp_path: Path, slot_ids: list[str]) -> Path:
    path = tmp_path / "slots.json"
    rows = [
        {"slot_id": slot_id, "agent": "a", "model": "m", "runner_class": "local", "env_var_names": []}
        for slot_id in slot_ids
    ]
    path.write_text(json.dumps(rows), encoding="utf-8")
    return path


def _card(entry_id: str) -> dict[str, object]:
    return {"entry_id": entry_id, "files": [], "launch_ready": True}


class _StubLauncher:
    def __init__(self, state_dir: Path) -> None:
        self.launched: list[str] = []
        self._state_dir = state_dir

    def launch(self, row: SlotRow, child_env: dict[str, str]) -> LaunchedChild:
        self.launched.append(row.slot_id)
        flow_state_path(self._state_dir, row.slot_id).unlink(missing_ok=True)
        return LaunchedChild(poll=lambda: None)

    def reap(self) -> dict[str, int]:
        return {}


class _RecordingCardMover:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def move(self, card_id: str, column: str) -> None:
        self.calls.append((card_id, column))


class _Harness:
    def __init__(
        self,
        tmp_path: Path,
        slot_ids: list[str],
        cards: list[dict[str, object]],
        *,
        card_mover: _RecordingCardMover | None = None,
    ) -> None:
        self.tmp_path = tmp_path
        self.state_dir = tmp_path / "state"
        self.lease_dir = tmp_path / "leases"
        self.table = _write_table(tmp_path, slot_ids)
        self.launcher = _StubLauncher(self.state_dir)
        self.cards = cards
        self.card_mover = card_mover

    def orchestrator(self) -> SlotOrchestrator:
        seams = OrchestratorSeams(
            launcher=self.launcher,
            now=lambda: 1_000.0,
            sleep=lambda seconds: None,
            host_probe=lambda: HostReading(cpu_load=0.5, free_memory_mb=8_192.0),
            read_open_pr_files=lambda: frozenset(),
            read_intent_cards=lambda: tuple(self.cards),
            card_mover=self.card_mover,
        )
        return SlotOrchestrator(
            slot_table_path=self.table, state_dir=self.state_dir, lease_dir=self.lease_dir, seams=seams
        )

    def finish_flow(self, slot_id: str, status: str) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        flow_state_path(self.state_dir, slot_id).write_text(json.dumps({"status": status}), encoding="utf-8")


def _states(payload: dict[str, object]) -> dict[str, str]:
    return {str(slot["slot_id"]): str(slot["state"]) for slot in payload["slots"]}


def _card_move_rows(harness: _Harness) -> list[dict[str, object]]:
    return LaunchLedger(harness.state_dir / "launch-ledger.jsonl").card_move_rows()


def test_a_closed_slot_is_not_launched_while_another_slot_is(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, ["slot-1", "slot-2"], [_card("card-1"), _card("card-2")])
    close_slots(harness.state_dir, ["slot-1"])
    payload = harness.orchestrator().run_pass()
    assert harness.launcher.launched == ["slot-2"]
    assert _states(payload) == {"slot-1": "closed", "slot-2": "running"}
    assert payload["queue"] == [{"entry_id": "card-2", "pick_class": "launch_ready", "reason": "waiting"}]


def test_a_flow_in_a_slot_closed_mid_run_drains_and_still_gets_its_exit_action(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, ["slot-1"], [_card("card-1")])
    orchestrator = harness.orchestrator()
    orchestrator.run_pass()
    close_slots(harness.state_dir, ["slot-1"])
    assert _states(orchestrator.run_pass()) == {"slot-1": "draining"}
    harness.finish_flow("slot-1", "ready")
    payload = orchestrator.run_pass()
    assert harness.launcher.launched == ["slot-1"]
    assert _states(payload) == {"slot-1": "closed"}
    assert {"entry_id": "acceptance:slot-1", "pick_class": "unmet_acceptance", "reason": "waiting"} in payload["queue"]
    assert active_leases(harness.lease_dir) == []


def test_reopening_a_slot_resumes_launching_on_the_next_pass(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, ["slot-1"], [_card("card-1")])
    close_slots(harness.state_dir, ["slot-1"])
    orchestrator = harness.orchestrator()
    orchestrator.run_pass()
    assert harness.launcher.launched == []
    reopen_slots(harness.state_dir, ["slot-1"])
    payload = orchestrator.run_pass()
    assert harness.launcher.launched == ["slot-1"]
    assert _states(payload) == {"slot-1": "running"}


def test_the_gate_survives_building_a_fresh_orchestrator_on_the_same_state_dir(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, ["slot-1"], [_card("card-1")])
    close_slots(harness.state_dir, ["slot-1"])
    harness.orchestrator().run_pass()
    payload = harness.orchestrator().run_pass()
    assert harness.launcher.launched == []
    assert _states(payload) == {"slot-1": "closed"}


def test_close_all_keeps_a_slot_added_to_the_table_later_closed(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, ["slot-1"], [_card("card-1")])
    close_all_slots(harness.state_dir)
    orchestrator = harness.orchestrator()
    orchestrator.run_pass()
    _write_table(tmp_path, ["slot-1", "slot-2"])
    payload = orchestrator.run_pass()
    assert harness.launcher.launched == []
    assert _states(payload) == {"slot-1": "closed", "slot-2": "closed"}


def test_all_idle_is_true_only_when_nothing_runs_or_drains(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, ["slot-1", "slot-2"], [_card("card-1")])
    orchestrator = harness.orchestrator()
    assert orchestrator.run_pass()["all_idle"] is False
    close_all_slots(harness.state_dir)
    draining = orchestrator.run_pass()
    assert _states(draining) == {"slot-1": "draining", "slot-2": "closed"}
    assert draining["all_idle"] is False
    harness.finish_flow("slot-1", "parked")
    idle = orchestrator.run_pass()
    assert _states(idle) == {"slot-1": "closed", "slot-2": "closed"}
    assert idle["all_idle"] is True


def test_a_parked_flow_in_a_closed_slot_still_moves_its_card_back_to_ready(tmp_path: Path) -> None:
    mover = _RecordingCardMover()
    harness = _Harness(tmp_path, ["slot-1"], [_card("card-1")], card_mover=mover)
    orchestrator = harness.orchestrator()
    orchestrator.run_pass()
    close_slots(harness.state_dir, ["slot-1"])
    harness.finish_flow("slot-1", "parked")
    payload = orchestrator.run_pass()
    assert mover.calls == [("card-1", COLUMN_IN_PROGRESS), ("card-1", COLUMN_READY)]
    assert _states(payload) == {"slot-1": "closed"}
    assert harness.launcher.launched == ["slot-1"]
    park_rows = [row for row in _card_move_rows(harness) if row["column"] == COLUMN_READY]
    assert len(park_rows) == 1
    assert park_rows[0]["moved"] is True


def test_a_parked_flow_with_every_slot_closed_still_moves_its_card_back_to_ready(tmp_path: Path) -> None:
    mover = _RecordingCardMover()
    harness = _Harness(tmp_path, ["slot-1", "slot-2"], [_card("card-1"), _card("card-2")], card_mover=mover)
    orchestrator = harness.orchestrator()
    # why: slot-2 is closed before the first pass so only card-1 launches and card-2 stays queued
    close_slots(harness.state_dir, ["slot-2"])
    orchestrator.run_pass()
    close_all_slots(harness.state_dir)
    harness.finish_flow("slot-1", "parked")
    payload = orchestrator.run_pass()
    assert mover.calls == [("card-1", COLUMN_IN_PROGRESS), ("card-1", COLUMN_READY)]
    assert _states(payload) == {"slot-1": "closed", "slot-2": "closed"}
    assert harness.launcher.launched == ["slot-1"]
    assert {"entry_id": "card-2", "pick_class": "launch_ready", "reason": "waiting"} in payload["queue"]
    park_rows = [row for row in _card_move_rows(harness) if row["column"] == COLUMN_READY]
    assert len(park_rows) == 1
    assert park_rows[0]["moved"] is True


def test_a_closed_slot_does_not_move_a_card_for_a_pick_that_never_launches(tmp_path: Path) -> None:
    mover = _RecordingCardMover()
    harness = _Harness(tmp_path, ["slot-1"], [_card("card-1")], card_mover=mover)
    close_slots(harness.state_dir, ["slot-1"])
    payload = harness.orchestrator().run_pass()
    assert mover.calls == []
    assert _card_move_rows(harness) == []
    assert _states(payload) == {"slot-1": "closed"}
    assert harness.launcher.launched == []


def test_a_ready_flow_in_a_closed_slot_gets_its_acceptance_request_and_no_card_move(tmp_path: Path) -> None:
    mover = _RecordingCardMover()
    harness = _Harness(tmp_path, ["slot-1"], [_card("card-1")], card_mover=mover)
    orchestrator = harness.orchestrator()
    orchestrator.run_pass()
    close_slots(harness.state_dir, ["slot-1"])
    harness.finish_flow("slot-1", "ready")
    payload = orchestrator.run_pass()
    assert {"entry_id": "acceptance:slot-1", "pick_class": "unmet_acceptance", "reason": "waiting"} in payload["queue"]
    assert ("card-1", COLUMN_READY) not in mover.calls
    assert [row for row in _card_move_rows(harness) if row["column"] == COLUMN_READY] == []


def test_all_idle_is_true_for_open_slots_with_no_work(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, ["slot-1"], [])
    payload = harness.orchestrator().run_pass()
    assert _states(payload) == {"slot-1": "open"}
    assert payload["all_idle"] is True
