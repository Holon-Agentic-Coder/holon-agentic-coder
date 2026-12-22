from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from sandbox_executor.orchestration.card_moves import COLUMN_IN_PROGRESS, COLUMN_READY
from sandbox_executor.orchestration.flow_exit import FlowExitClassification, flow_state_path
from sandbox_executor.orchestration.host_limits import HostReading
from sandbox_executor.orchestration.launch_ledger import (
    BUSY_ROW,
    LAUNCHED_OUTCOME,
    BusyRecord,
    CardMoveRecord,
    LaunchLedger,
    LaunchRecord,
    ParkNotificationRecord,
)
from sandbox_executor.orchestration.slot_exit_settlement import ALREADY_APPLIED_CAUSE, halt_cause_from_state
from sandbox_executor.orchestration.slot_keeper import active_leases
from sandbox_executor.orchestration.slot_lifecycle import OUTCOME_STOPPED
from sandbox_executor.orchestration.slot_model_jobs import JobResult, ModelJob, ModelJobDispatcher
from sandbox_executor.orchestration.slot_orchestrator import LaunchedChild, OrchestratorSeams, SlotOrchestrator
from sandbox_executor.orchestration.slot_stage_runner import STAGE_LOG_FILE, SlotStageRunner, StageLog
from sandbox_executor.orchestration.slot_table import SlotRow

_SLOT = "slot-1"


class _Clock:
    def __init__(self, start: float = 1_000.0) -> None:
        self.value = start

    def now(self) -> float:
        return self.value

    def advance(self, seconds: float) -> float:
        self.value += seconds
        return self.value


class _StubMover:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def move(self, card_id: str, column: str) -> None:
        self.calls.append((card_id, column))


class _StubQueue:
    def submit(self, job: ModelJob) -> str:
        return f"job:{job.card_id}"

    def wait(self, job_id: str, timeout_seconds: float) -> JobResult | None:
        return JobResult(ok=True, written_paths=())


class _ControllableLauncher:
    def __init__(self, state_dir: Path) -> None:
        self._state_dir = state_dir
        self.launched: list[str] = []
        self._reaped: dict[str, int] = {}

    def launch(self, row: SlotRow, child_env: dict[str, str]) -> LaunchedChild:
        self.launched.append(row.slot_id)
        self._reaped.pop(row.slot_id, None)
        flow_state_path(self._state_dir, row.slot_id).unlink(missing_ok=True)
        return LaunchedChild(poll=lambda: None)

    def mark_exited(self, slot_id: str, exit_code: int) -> None:
        self._reaped[slot_id] = exit_code

    def reap(self) -> dict[str, int]:
        exited = dict(self._reaped)
        self._reaped.clear()
        return exited


class _SettlementRig:
    def __init__(self, tmp_path: Path, cards: list[dict[str, object]]) -> None:
        self.state_dir = tmp_path / "state"
        self.lease_dir = tmp_path / "leases"
        self.table = tmp_path / "slots.json"
        row = {"slot_id": _SLOT, "agent": "agent-1", "model": "model-1", "runner_class": "local", "env_var_names": []}
        self.table.write_text(json.dumps([row]), encoding="utf-8")
        self.clock = _Clock()
        self.mover = _StubMover()
        self.launcher = _ControllableLauncher(self.state_dir)
        self.cards = cards
        runner = SlotStageRunner(ModelJobDispatcher(_StubQueue()), lambda entry: (f"intents/{entry.entry_id}.md",))
        seams = OrchestratorSeams(
            launcher=self.launcher,
            now=self.clock.now,
            sleep=lambda _seconds: None,
            host_probe=lambda: HostReading(cpu_load=0.5, free_memory_mb=8_192.0),
            read_open_pr_files=lambda: frozenset(),
            read_intent_cards=lambda: tuple(self.cards),
            card_mover=self.mover,
            stage_runner=runner,
        )
        self.orchestrator = SlotOrchestrator(
            slot_table_path=self.table,
            state_dir=self.state_dir,
            lease_dir=self.lease_dir,
            grace_seconds=5.0,
            seams=seams,
        )

    def write_state(self, payload: dict[str, Any]) -> None:
        path = flow_state_path(self.state_dir, _SLOT)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")

    def stage_rows(self) -> list[dict[str, Any]]:
        return StageLog(self.state_dir / STAGE_LOG_FILE).rows()

    def ledger_rows(self, kind: str) -> list[dict[str, Any]]:
        return [row for row in LaunchLedger(self.state_dir / "launch-ledger.jsonl").rows() if row["kind"] == kind]


def _card(entry_id: str) -> dict[str, object]:
    return {"entry_id": entry_id, "files": [], "launch_ready": True}


def test_halted_flow_with_state_file_records_stage_log_parks_card_and_resumes_picking(tmp_path: Path) -> None:
    rig = _SettlementRig(tmp_path, [_card("card-1")])
    rig.orchestrator.run_pass()
    assert rig.mover.calls == [("card-1", COLUMN_IN_PROGRESS)]

    rig.clock.advance(60.0)
    rig.cards.clear()
    rig.write_state({"status": "parked", "stage": "execute", "error": "budget exceeded\non retry"})
    rig.orchestrator.run_pass()

    halt_rows = [row for row in rig.stage_rows() if row["stage"] == "execute"]
    assert len(halt_rows) == 1
    assert halt_rows[0]["slot_id"] == _SLOT
    assert halt_rows[0]["card_id"] == "card-1"
    assert halt_rows[0]["outcome"] == OUTCOME_STOPPED
    assert halt_rows[0]["detail"] == "budget exceeded on retry"
    assert active_leases(rig.lease_dir, now=rig.clock.now()) == []
    assert rig.mover.calls == [("card-1", COLUMN_IN_PROGRESS), ("card-1", COLUMN_READY)]

    rig.clock.advance(60.0)
    rig.cards.append(_card("card-2"))
    rig.orchestrator.run_pass()
    assert rig.mover.calls[-1] == ("card-2", COLUMN_IN_PROGRESS)
    assert len(rig.launcher.launched) == 2


def test_exited_flow_without_state_file_settles_releases_lease_and_resumes_picking(tmp_path: Path) -> None:
    rig = _SettlementRig(tmp_path, [_card("card-10")])
    rig.orchestrator.run_pass()

    rig.clock.advance(60.0)
    rig.cards.clear()
    rig.launcher.mark_exited(_SLOT, 137)
    rig.orchestrator.run_pass()

    halt_rows = [row for row in rig.stage_rows() if row["stage"] == "flow"]
    assert len(halt_rows) == 1
    assert halt_rows[0]["slot_id"] == _SLOT
    assert halt_rows[0]["card_id"] == "card-10"
    assert halt_rows[0]["outcome"] == OUTCOME_STOPPED
    assert "137" in halt_rows[0]["detail"]
    assert active_leases(rig.lease_dir, now=rig.clock.now()) == []
    assert rig.mover.calls == [("card-10", COLUMN_IN_PROGRESS), ("card-10", COLUMN_READY)]

    busy_before_empty_pass = len(rig.ledger_rows(BUSY_ROW))
    rig.clock.advance(60.0)
    rig.orchestrator.run_pass()
    assert len(rig.ledger_rows(BUSY_ROW)) == busy_before_empty_pass
    assert active_leases(rig.lease_dir, now=rig.clock.now()) == []

    rig.clock.advance(60.0)
    rig.cards.append(_card("card-11"))
    rig.orchestrator.run_pass()
    assert rig.mover.calls[-1] == ("card-11", COLUMN_IN_PROGRESS)
    assert len(rig.launcher.launched) == 2


def test_running_slot_emits_periodic_busy_rows_until_exit(tmp_path: Path) -> None:
    rig = _SettlementRig(tmp_path, [_card("card-20")])
    rig.orchestrator.run_pass()
    rig.cards.clear()
    rig.clock.advance(30.0)
    rig.orchestrator.run_pass()
    rig.clock.advance(30.0)
    rig.orchestrator.run_pass()

    busy_rows = rig.ledger_rows(BUSY_ROW)
    assert [(row["slot_id"], row["entry_id"], row["timestamp"]) for row in busy_rows] == [
        (_SLOT, "card-20", 1_000.0),
        (_SLOT, "card-20", 1_030.0),
        (_SLOT, "card-20", 1_060.0),
    ]

    rig.clock.advance(30.0)
    rig.launcher.mark_exited(_SLOT, 1)
    rig.orchestrator.run_pass()
    assert len(rig.ledger_rows(BUSY_ROW)) == 3
    assert any(row["slot_id"] == _SLOT and row["timestamp"] == 1_090.0 for row in rig.ledger_rows("idle"))


def test_launch_ledger_record_busy_preserves_existing_readers(tmp_path: Path) -> None:
    ledger = LaunchLedger(tmp_path / "launch-ledger.jsonl")
    ledger.append_row(
        LaunchRecord(
            slot_id=_SLOT,
            entry_id="card-30",
            entry_class="ready",
            outcome=LAUNCHED_OUTCOME,
            timestamp=100.0,
        ).to_row()
    )
    ledger.append_row(BusyRecord(_SLOT, "card-30", 130.0).to_row())
    ledger.append_row(ParkNotificationRecord(_SLOT, "park:slot-1", 160.0).to_row())
    ledger.append_row(
        CardMoveRecord(
            slot_id=_SLOT,
            card_id="card-30",
            column=COLUMN_READY,
            moved=True,
            cause=None,
            timestamp=160.0,
        ).to_row()
    )

    busy_rows = [row for row in ledger.rows() if row["kind"] == BUSY_ROW]
    assert busy_rows == [{"kind": "busy", "slot_id": _SLOT, "entry_id": "card-30", "timestamp": 130.0}]
    assert ledger.launched_entry_ids() == {"card-30"}
    assert ledger.park_notified_slot_ids() == {_SLOT}
    assert len(ledger.card_move_rows()) == 1


def test_halt_cause_from_state_collapses_whitespace_and_falls_back() -> None:
    classification = FlowExitClassification(
        flow_class="parked", action="park_and_notify_once", status="parked", exit_code=2
    )
    assert halt_cause_from_state({"halt_cause": "first\n  line", "error": "ignored"}, classification) == "first line"
    assert halt_cause_from_state({"error": "  boom  "}, classification) == "boom"
    assert halt_cause_from_state({"detail": "from detail"}, classification) == "from detail"
    assert halt_cause_from_state({}, classification) == "parked (exit_code=2)"


def test_halt_cause_from_state_names_a_no_changes_halt_already_applied() -> None:
    classification = FlowExitClassification(
        flow_class="parked", action="park_and_notify_once", status="parked", exit_code=0
    )
    halt_text = "Execution produced no changes outside holon-knowledge/ledger/, plans/ and executions/ relative to main"
    assert halt_cause_from_state({"halt_cause": halt_text}, classification) == ALREADY_APPLIED_CAUSE
    assert (
        halt_cause_from_state({"halt_cause": "EXECUTION   PRODUCED\nNO CHANGES outside ledger/"}, classification)
        == ALREADY_APPLIED_CAUSE
    )


def test_halt_cause_from_state_leaves_every_other_cause_unchanged() -> None:
    classification = FlowExitClassification(
        flow_class="parked", action="park_and_notify_once", status="parked", exit_code=2
    )
    assert halt_cause_from_state({"halt_cause": "runner died", "error": "ignored"}, classification) == "runner died"
    assert halt_cause_from_state({"error": "timeout waiting for stage"}, classification) == "timeout waiting for stage"
    assert halt_cause_from_state({"reason": "budget exhausted"}, classification) == "budget exhausted"
    assert halt_cause_from_state({"detail": "killed by signal"}, classification) == "killed by signal"
    assert halt_cause_from_state({"halt_cause": "first\n  line", "error": "ignored"}, classification) == "first line"
    assert halt_cause_from_state({}, classification) == "parked (exit_code=2)"
