from __future__ import annotations

import json
from pathlib import Path

from sandbox_executor.orchestration.flow_exit import flow_state_path
from sandbox_executor.orchestration.host_limits import HostReading
from sandbox_executor.orchestration.slot_drafting import DraftDispatcher
from sandbox_executor.orchestration.slot_gate import close_all_slots, close_slots, reopen_slots
from sandbox_executor.orchestration.slot_keeper import active_leases
from sandbox_executor.orchestration.slot_orchestrator import LaunchedChild, OrchestratorSeams, SlotOrchestrator
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.work_queue import WorkEntry


def _write_table(tmp_path: Path, slot_ids: list[str]) -> Path:
    path = tmp_path / "slots.json"
    rows = [
        {
            "slot_id": slot_id,
            "agent": f"agent-{slot_id}",
            "model": f"model-{slot_id}",
            "runner_class": "local",
            "env_var_names": [],
        }
        for slot_id in slot_ids
    ]
    path.write_text(json.dumps(rows), encoding="utf-8")
    return path


def _draft_card(entry_id: str) -> dict[str, object]:
    return {"entry_id": entry_id, "files": [], "needs_draft": True}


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


class _StubDrafter:
    def __init__(self, result: bool) -> None:
        self.calls: list[tuple[str, str, str, str]] = []
        self._result = result

    def draft(self, row: SlotRow, entry: WorkEntry) -> bool:
        self.calls.append((row.slot_id, row.agent, row.model, entry.entry_id))
        return self._result


class _Harness:
    def __init__(self, tmp_path: Path, slot_ids: list[str], drafter: DraftDispatcher | None) -> None:
        self.state_dir = tmp_path / "state"
        self.lease_dir = tmp_path / "leases"
        self.table = _write_table(tmp_path, slot_ids)
        self.launcher = _StubLauncher(self.state_dir)
        self.drafter = drafter
        self.cards: list[dict[str, object]] = [_draft_card("card-1")]

    def orchestrator(self) -> SlotOrchestrator:
        seams = OrchestratorSeams(
            launcher=self.launcher,
            now=lambda: 1_000.0,
            sleep=lambda seconds: None,
            host_probe=lambda: HostReading(cpu_load=0.5, free_memory_mb=8_192.0),
            read_open_pr_files=lambda: frozenset(),
            read_intent_cards=lambda: tuple(self.cards),
            drafter=self.drafter,
        )
        return SlotOrchestrator(
            slot_table_path=self.table, state_dir=self.state_dir, lease_dir=self.lease_dir, seams=seams
        )

    def ledger_rows(self, kind: str) -> list[dict[str, object]]:
        lines = (self.state_dir / "launch-ledger.jsonl").read_text(encoding="utf-8").splitlines()
        return [row for row in map(json.loads, lines) if row["kind"] == kind]


def _states(payload: dict[str, object]) -> dict[str, str]:
    return {str(slot["slot_id"]): str(slot["state"]) for slot in payload["slots"]}


_QUEUED_DRAFT = {"entry_id": "card-1", "pick_class": "drafting", "reason": "waiting"}


def test_an_open_slot_drafts_a_card_that_needs_an_intent(tmp_path: Path) -> None:
    drafter = _StubDrafter(result=True)
    harness = _Harness(tmp_path, ["slot-1"], drafter)
    orchestrator = harness.orchestrator()
    orchestrator.run_pass()
    assert drafter.calls == [("slot-1", "agent-slot-1", "model-slot-1", "card-1")]
    (launch_row,) = harness.ledger_rows("launch")
    assert launch_row["entry_class"] == "drafting"
    assert launch_row["outcome"] == "launched"
    assert (launch_row["agent"], launch_row["model"]) == ("agent-slot-1", "model-slot-1")
    assert harness.launcher.launched == []
    assert _states(orchestrator.run_pass()) == {"slot-1": "open"}


def test_a_closed_slot_takes_no_drafting_pick(tmp_path: Path) -> None:
    drafter = _StubDrafter(result=True)
    harness = _Harness(tmp_path, ["slot-1"], drafter)
    close_slots(harness.state_dir, ["slot-1"])
    payload = harness.orchestrator().run_pass()
    assert drafter.calls == []
    assert payload["queue"] == [_QUEUED_DRAFT]


def test_all_slots_closed_take_no_drafting_pick(tmp_path: Path) -> None:
    drafter = _StubDrafter(result=True)
    harness = _Harness(tmp_path, ["slot-1", "slot-2"], drafter)
    close_all_slots(harness.state_dir)
    payload = harness.orchestrator().run_pass()
    assert drafter.calls == []
    assert _states(payload) == {"slot-1": "closed", "slot-2": "closed"}


def test_a_slot_reopened_after_closing_drafts_again(tmp_path: Path) -> None:
    drafter = _StubDrafter(result=True)
    harness = _Harness(tmp_path, ["slot-1"], drafter)
    close_slots(harness.state_dir, ["slot-1"])
    orchestrator = harness.orchestrator()
    orchestrator.run_pass()
    assert drafter.calls == []
    reopen_slots(harness.state_dir, ["slot-1"])
    orchestrator.run_pass()
    assert len(drafter.calls) == 1


def test_a_slot_with_no_drafter_idles_with_no_drafter(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, ["slot-1"], drafter=None)
    payload = harness.orchestrator().run_pass()
    assert [row["cause"] for row in harness.ledger_rows("idle")] == ["no_drafter"]
    assert harness.ledger_rows("launch") == []
    assert payload["queue"] == [_QUEUED_DRAFT]


def test_a_failed_draft_records_a_failed_launch_row_and_idles_draft_failed(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, ["slot-1"], _StubDrafter(result=False))
    harness.orchestrator().run_pass()
    (launch_row,) = harness.ledger_rows("launch")
    assert (launch_row["entry_class"], launch_row["outcome"]) == ("drafting", "failed")
    assert [row["cause"] for row in harness.ledger_rows("idle")] == ["draft_failed"]


def test_a_draft_never_claims_a_lease_or_starts_a_flow(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, ["slot-1"], _StubDrafter(result=True))
    orchestrator = harness.orchestrator()
    orchestrator.run_pass()
    assert active_leases(harness.lease_dir) == []
    assert harness.launcher.launched == []
    harness.cards = [{"entry_id": "card-1", "files": [], "launch_ready": True}]
    payload = orchestrator.run_pass()
    assert harness.launcher.launched == ["slot-1"]
    assert _states(payload) == {"slot-1": "running"}
