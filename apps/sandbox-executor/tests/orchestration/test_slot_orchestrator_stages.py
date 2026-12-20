from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

from sandbox_executor.orchestration.card_moves import COLUMN_READY
from sandbox_executor.orchestration.flow_exit import flow_state_path
from sandbox_executor.orchestration.host_limits import HostReading
from sandbox_executor.orchestration.launch_ledger import LaunchLedger
from sandbox_executor.orchestration.slot_keeper import active_leases
from sandbox_executor.orchestration.slot_model_jobs import (
    JOB_DIAGNOSE_HALT,
    JOB_DRAFT_INTENT,
    JOB_VERIFY_ACCEPTANCE,
    JobResult,
    ModelJob,
    ModelJobDispatcher,
)
from sandbox_executor.orchestration.slot_orchestrator import LaunchedChild, OrchestratorSeams, SlotOrchestrator
from sandbox_executor.orchestration.slot_stage_runner import (
    READINESS_RECHECK_SECONDS,
    STAGE_LOG_FILE,
    SlotStageRunner,
    StageLog,
)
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

    def orchestrator(self, drafter: _StubDrafter | None = None, **card_seams: Any) -> SlotOrchestrator:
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
            slot_table_path=self.table,
            state_dir=self.state_dir,
            lease_dir=self.lease_dir,
            seams=replace(seams, **card_seams),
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


class _Readiness:
    def __init__(self, refusal: str | None) -> None:
        self.refusal_text = refusal
        self.asked: list[str] = []

    def refusal(self, entry: WorkEntry) -> str | None:
        self.asked.append(entry.entry_id)
        return self.refusal_text


class _CardLauncher(_StubLauncher):
    def __init__(self, flow_state_dir: Path, *, starts: bool = True) -> None:
        super().__init__(flow_state_dir)
        self.starts = starts
        self.cards: list[tuple[str, str]] = []

    def launch_card(self, row: SlotRow, entry: WorkEntry, child_env: dict[str, str]) -> LaunchedChild | None:
        self.cards.append((row.slot_id, entry.entry_id))
        return self.launch(row, child_env) if self.starts else None


class _RecordingMover:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def move(self, card_id: str, column: str) -> None:
        self.calls.append((card_id, column))


class _RecordingPostMerge:
    def __init__(self) -> None:
        self.awaited: list[tuple[str, str, str]] = []
        self.checks = 0

    def await_merge(self, row: SlotRow, card_id: str, pr_ref: str) -> bool:
        self.awaited.append((row.slot_id, card_id, pr_ref))
        return False

    def check_awaiting(self) -> tuple[str, ...]:
        self.checks += 1
        return ()


def _stage_outcomes(harness: _Harness) -> list[tuple[object, ...]]:
    return [(row["stage"], row["outcome"], row["agent"], row["model"]) for row in harness.stage_rows()]


def test_a_readiness_refusal_parks_the_card_and_never_launches_it(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, [_flow_card()])
    mover = _RecordingMover()
    payload = harness.orchestrator(readiness=_Readiness("scope file missing"), card_mover=mover).run_pass()
    (stage_row,) = harness.stage_rows()
    assert (stage_row["stage"], stage_row["outcome"], stage_row["detail"]) == (
        "readiness",
        "stopped",
        "scope file missing",
    )
    assert (stage_row["agent"], stage_row["model"]) == ("agent-1", "model-1")
    assert [(row["entry_id"], row["outcome"]) for row in harness.ledger_rows("launch")] == [("card-1", "failed")]
    assert mover.calls == [("card-1", COLUMN_READY)]
    assert len(harness.ledger_rows("card_move")) == 1
    assert harness.launcher.launched == []
    assert active_leases(harness.lease_dir, now=1_000.0) == []
    assert [row["cause"] for row in harness.ledger_rows("idle")] == ["readiness_refused"]
    assert payload["slots"][0]["state"] == "open"


def test_a_ready_card_launches_its_intent_and_records_readiness_then_launch(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, [_flow_card()])
    launcher = _CardLauncher(harness.state_dir)
    readiness = _Readiness(None)
    payload = harness.orchestrator(readiness=readiness, launcher=launcher).run_pass()
    assert readiness.asked == ["card-1"]
    assert launcher.cards == [(_SLOT, "card-1")]
    assert _stage_outcomes(harness) == [
        ("readiness", "advanced", "agent-1", "model-1"),
        ("launch", "advanced", "agent-1", "model-1"),
    ]
    assert [(row["entry_id"], row["outcome"]) for row in harness.ledger_rows("launch")] == [("card-1", "launched")]
    assert payload["slots"][0]["state"] == "running"


def test_a_card_launch_that_starts_nothing_is_a_failed_launch(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, [_flow_card()])
    harness.orchestrator(launcher=_CardLauncher(harness.state_dir, starts=False)).run_pass()
    assert [(row["stage"], row["outcome"], row["detail"]) for row in harness.stage_rows()] == [
        ("launch", "stopped", "launch refused")
    ]
    assert [(row["entry_id"], row["outcome"]) for row in harness.ledger_rows("launch")] == [("card-1", "failed")]
    assert active_leases(harness.lease_dir, now=1_000.0) == []


def test_the_flow_state_is_read_from_the_flow_state_dir(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, [_flow_card()])
    flow_dir = tmp_path / "worktree" / ".holon" / "flow"
    flow_dir.mkdir(parents=True)
    orchestrator = harness.orchestrator(launcher=_CardLauncher(flow_dir), flow_state_dir=flow_dir)
    orchestrator.run_pass()
    harness.cards.clear()
    flow_state_path(flow_dir, _SLOT).write_text(json.dumps({"status": "ready"}), encoding="utf-8")
    payload = orchestrator.run_pass()
    assert [(row["stage"], row["outcome"]) for row in harness.stage_rows()][-1] == ("verify", "advanced")
    assert payload["slots"][0]["state"] == "open"
    assert not harness.state_dir.joinpath(flow_state_path(harness.state_dir, _SLOT).name).exists()


def test_a_verified_acceptance_hands_the_card_to_post_merge_with_its_pull_request(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, [_flow_card()])
    post_merge = _RecordingPostMerge()
    orchestrator = harness.orchestrator(launcher=_CardLauncher(harness.state_dir), post_merge=post_merge)
    orchestrator.run_pass()
    harness.cards.clear()
    state = {"status": "ready", "pr_number": 17}
    flow_state_path(harness.state_dir, _SLOT).write_text(json.dumps(state), encoding="utf-8")
    orchestrator.run_pass()
    assert post_merge.awaited == [(_SLOT, "card-1", "17")]
    assert post_merge.checks == 2


def test_a_fresh_orchestrator_settles_a_flow_whose_lease_is_still_held(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, [_flow_card()])
    harness.orchestrator(launcher=_CardLauncher(harness.state_dir)).run_pass()
    assert [lease.slot_id for lease in active_leases(harness.lease_dir, now=1_000.0)] == [_SLOT]
    harness.cards.clear()
    flow_state_path(harness.state_dir, _SLOT).write_text(json.dumps({"status": "ready"}), encoding="utf-8")
    payload = harness.orchestrator(launcher=_CardLauncher(harness.state_dir)).run_pass()
    assert [(row["stage"], row["outcome"]) for row in harness.stage_rows()][-1] == ("verify", "advanced")
    assert active_leases(harness.lease_dir, now=1_000.0) == []
    assert payload["slots"][0]["state"] == "open"


def test_unset_card_seams_write_no_stage_log(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, [_flow_card()], staged=False)
    harness.orchestrator().run_pass()
    assert harness.launcher.launched == [_SLOT]
    assert not (harness.state_dir / STAGE_LOG_FILE).exists()


def test_a_fresh_orchestrator_credits_the_exit_to_the_newest_card_on_the_slot(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, [_flow_card()])
    orchestrator = harness.orchestrator(launcher=_CardLauncher(harness.state_dir))
    orchestrator.run_pass()
    harness.cards[:] = [{"entry_id": "card-2", "files": [], "launch_ready": True}]
    flow_state_path(harness.state_dir, _SLOT).write_text(json.dumps({"status": "ready"}), encoding="utf-8")
    orchestrator.run_pass()
    harness.cards.clear()
    flow_state_path(harness.state_dir, _SLOT).write_text(json.dumps({"status": "ready"}), encoding="utf-8")
    harness.orchestrator(launcher=_CardLauncher(harness.state_dir)).run_pass()
    assert [job.card_id for job in harness.queue.jobs] == ["card-1", "card-2"]


class _StampedReadiness(_Readiness):
    def __init__(self, refusal: str | None, written_at: float) -> None:
        super().__init__(refusal)
        self.written_at = written_at

    def intent_written_at(self, entry: WorkEntry) -> float:
        return self.written_at


def test_a_refused_card_with_an_unchanged_intent_is_not_rechecked_or_moved_again(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, [_flow_card()])
    mover = _RecordingMover()
    readiness = _StampedReadiness("scope file missing", written_at=500.0)
    orchestrator = harness.orchestrator(readiness=readiness, card_mover=mover)
    orchestrator.run_pass()
    orchestrator.run_pass()
    assert readiness.asked == ["card-1"]
    assert mover.calls == [("card-1", COLUMN_READY)]
    assert len(harness.ledger_rows("launch")) == 1
    assert [row["cause"] for row in harness.ledger_rows("idle")] == ["readiness_refused", "readiness_refused"]


def test_a_refused_card_whose_intent_changed_is_rechecked(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, [_flow_card()])
    readiness = _StampedReadiness("scope file missing", written_at=500.0)
    orchestrator = harness.orchestrator(readiness=readiness, launcher=_CardLauncher(harness.state_dir))
    orchestrator.run_pass()
    readiness.refusal_text, readiness.written_at = None, 1_000.0
    payload = orchestrator.run_pass()
    assert readiness.asked == ["card-1", "card-1"]
    assert payload["slots"][0]["state"] == "running"


def test_a_refused_card_is_rechecked_after_the_backoff_with_an_unchanged_intent(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, [_flow_card()])
    clock = [1_000.0]
    readiness = _StampedReadiness("base CI blocked", written_at=500.0)
    orchestrator = harness.orchestrator(
        readiness=readiness, launcher=_CardLauncher(harness.state_dir), now=lambda: clock[0]
    )
    orchestrator.run_pass()
    readiness.refusal_text = None
    clock[0] += READINESS_RECHECK_SECONDS
    payload = orchestrator.run_pass()
    assert readiness.asked == ["card-1", "card-1"]
    assert payload["slots"][0]["state"] == "running"
