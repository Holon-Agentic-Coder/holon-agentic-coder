from __future__ import annotations

import json
from pathlib import Path

from sandbox_executor.orchestration.flow_exit import flow_state_path
from sandbox_executor.orchestration.host_limits import HostReading
from sandbox_executor.orchestration.launch_ledger import LaunchLedger
from sandbox_executor.orchestration.slot_model_jobs import (
    JOB_DIAGNOSE_HALT,
    JOB_DRAFT_INTENT,
    JOB_VERIFY_ACCEPTANCE,
    JobResult,
    ModelJob,
    ModelJobDispatcher,
)
from sandbox_executor.orchestration.slot_orchestrator import LaunchedChild, OrchestratorSeams, SlotOrchestrator
from sandbox_executor.orchestration.slot_stage_runner import STAGE_LOG_FILE, SlotStageRunner, StageLog
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.work_queue import WorkEntry

_SLOT = "slot-1"


def _intent_files(entry: WorkEntry) -> tuple[str, ...]:
    return (f"intents/{entry.entry_id}.md",)


class _Queue:
    def __init__(self, result: JobResult | None = None) -> None:
        self.result = result
        self.jobs: list[ModelJob] = []

    def submit(self, job: ModelJob) -> str:
        self.jobs.append(job)
        return f"job-{len(self.jobs)}"

    def wait(self, job_id: str, timeout_seconds: float) -> JobResult | None:
        if self.result is not None:
            return self.result
        return JobResult(ok=True, written_paths=_intent_files(WorkEntry(self.jobs[-1].card_id, "")))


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
    def __init__(self) -> None:
        self.calls: list[str] = []

    def draft(self, row: SlotRow, entry: WorkEntry) -> bool:
        self.calls.append(entry.entry_id)
        return True


class _Harness:
    def __init__(self, tmp_path: Path, cards: list[dict[str, object]], *, staged: bool = True) -> None:
        self.state_dir = tmp_path / "state"
        self.lease_dir = tmp_path / "leases"
        self.table = tmp_path / "slots.json"
        tmp_path.mkdir(parents=True, exist_ok=True)
        row = {"slot_id": _SLOT, "agent": "agent-1", "model": "model-1", "runner_class": "local", "env_var_names": []}
        self.table.write_text(json.dumps([row]), encoding="utf-8")
        self.launcher = _StubLauncher(self.state_dir)
        self.queue = _Queue()
        self.cards = cards
        self.staged = staged

    def orchestrator(self, drafter: _StubDrafter | None = None) -> SlotOrchestrator:
        runner = SlotStageRunner(ModelJobDispatcher(self.queue), _intent_files) if self.staged else None
        seams = OrchestratorSeams(
            launcher=self.launcher,
            now=lambda: 1_000.0,
            sleep=lambda seconds: None,
            host_probe=lambda: HostReading(cpu_load=0.5, free_memory_mb=8_192.0),
            read_open_pr_files=lambda: frozenset(),
            read_intent_cards=lambda: tuple(self.cards),
            drafter=drafter,
            stage_runner=runner,
        )
        return SlotOrchestrator(
            slot_table_path=self.table, state_dir=self.state_dir, lease_dir=self.lease_dir, seams=seams
        )

    def exit_flow(self, orchestrator: SlotOrchestrator, status: str) -> dict[str, object]:
        orchestrator.run_pass()
        self.cards.clear()
        flow_state_path(self.state_dir, _SLOT).write_text(json.dumps({"status": status}), encoding="utf-8")
        return orchestrator.run_pass()

    def ledger_rows(self, kind: str) -> list[dict[str, object]]:
        return [row for row in LaunchLedger(self.state_dir / "launch-ledger.jsonl").rows() if row["kind"] == kind]

    def stage_rows(self) -> list[dict[str, object]]:
        return StageLog(self.state_dir / STAGE_LOG_FILE).rows()


def _draft_card() -> dict[str, object]:
    return {"entry_id": "card-1", "files": [], "needs_draft": True}


def _flow_card() -> dict[str, object]:
    return {"entry_id": "card-1", "files": [], "launch_ready": True}


def test_an_open_slot_drafts_through_a_job_on_its_own_agent_and_model(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, [_draft_card()])
    harness.orchestrator().run_pass()
    assert [(job.kind, job.slot_id, job.agent, job.model) for job in harness.queue.jobs] == [
        (JOB_DRAFT_INTENT, _SLOT, "agent-1", "model-1")
    ]
    (stage_row,) = harness.stage_rows()
    assert (stage_row["stage"], stage_row["outcome"]) == ("draft", "advanced")
    assert (stage_row["agent"], stage_row["model"], stage_row["timestamp"]) == ("agent-1", "model-1", 1_000.0)
    (launch_row,) = harness.ledger_rows("launch")
    assert (launch_row["entry_id"], launch_row["outcome"]) == ("draft:card-1", "launched")
    assert harness.launcher.launched == []


def test_a_draft_writing_a_stray_path_is_a_failed_draft(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, [_draft_card()])
    harness.queue.result = JobResult(ok=True, written_paths=("src/app.py",))
    harness.orchestrator().run_pass()
    (stage_row,) = harness.stage_rows()
    assert stage_row["outcome"] == "stopped"
    assert "src/app.py" in str(stage_row["detail"])
    (launch_row,) = harness.ledger_rows("launch")
    assert (launch_row["entry_id"], launch_row["outcome"]) == ("draft:card-1", "failed")
    assert [row["cause"] for row in harness.ledger_rows("idle")] == ["draft_failed"]


def test_a_ready_exit_verified_by_a_job_leaves_no_acceptance_entry(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, [_flow_card()])
    payload = harness.exit_flow(harness.orchestrator(), "ready")
    assert [(job.kind, job.card_id, job.agent, job.model) for job in harness.queue.jobs] == [
        (JOB_VERIFY_ACCEPTANCE, "card-1", "agent-1", "model-1")
    ]
    assert [(row["stage"], row["outcome"]) for row in harness.stage_rows()] == [("verify", "advanced")]
    assert (payload["slots"][0]["state"], payload["slots"][0]["entry_id"]) == ("open", "")
    assert payload["queue"] == []
    assert harness.launcher.launched == [_SLOT]


def test_a_ready_exit_whose_verify_job_fails_still_queues_acceptance(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, [_flow_card()])
    harness.queue.result = JobResult(ok=False, detail="no")
    payload = harness.exit_flow(harness.orchestrator(), "ready")
    assert [(row["stage"], row["outcome"]) for row in harness.stage_rows()] == [("verify", "stopped")]
    assert payload["slots"][0]["entry_id"] == "acceptance:slot-1"


def test_an_unknown_exit_dispatches_the_diagnose_job_and_parks_once(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, [_flow_card()])
    orchestrator = harness.orchestrator()
    harness.exit_flow(orchestrator, "exploded")
    orchestrator.run_pass()
    (job,) = harness.queue.jobs
    assert (job.kind, job.card_id, job.agent, job.model) == (JOB_DIAGNOSE_HALT, "card-1", "agent-1", "model-1")
    assert "exploded" in str(job.payload["halt_text"])
    assert [row["stage"] for row in harness.stage_rows()] == ["diagnose"]
    assert len(harness.ledger_rows("notify")) == 1


def test_an_unknown_exit_leaves_the_launch_ledger_as_the_unset_seam_does(tmp_path: Path) -> None:
    staged = _Harness(tmp_path / "staged", [_flow_card()])
    unset = _Harness(tmp_path / "unset", [_flow_card()], staged=False)
    staged.exit_flow(staged.orchestrator(), "exploded")
    unset.exit_flow(unset.orchestrator(), "exploded")
    assert staged.ledger_rows("launch") + staged.ledger_rows("notify") + staged.ledger_rows("card_move") == (
        unset.ledger_rows("launch") + unset.ledger_rows("notify") + unset.ledger_rows("card_move")
    )
    assert not (unset.state_dir / STAGE_LOG_FILE).exists()


def test_an_unset_seam_runs_no_job_and_leaves_a_drafting_pick_without_a_drafter(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, [_draft_card()], staged=False)
    payload = harness.orchestrator().run_pass()
    assert harness.queue.jobs == []
    assert not (harness.state_dir / STAGE_LOG_FILE).exists()
    assert harness.ledger_rows("launch") == []
    assert [row["cause"] for row in harness.ledger_rows("idle")] == ["no_drafter"]
    assert [entry["entry_id"] for entry in payload["queue"]] == ["card-1"]


def test_an_injected_drafter_wins_over_the_stage_runner(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, [_draft_card()])
    drafter = _StubDrafter()
    harness.orchestrator(drafter).run_pass()
    assert drafter.calls == ["card-1"]
    assert harness.queue.jobs == []
    assert harness.stage_rows() == []
