from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from sandbox_executor.orchestration.flow_exit import FlowExitClassification
from sandbox_executor.orchestration.slot_drafting import DRAFTING_PICK_CLASS
from sandbox_executor.orchestration.slot_lifecycle import (
    OUTCOME_ADVANCED,
    OUTCOME_SKIPPED,
    OUTCOME_STOPPED,
    STAGE_DIAGNOSE,
    STAGE_DRAFT,
    STAGE_VERIFY,
    PromotionState,
    StageRecord,
)
from sandbox_executor.orchestration.slot_model_jobs import (
    JOB_DIAGNOSE_HALT,
    JOB_DRAFT_INTENT,
    JOB_VERIFY_ACCEPTANCE,
    REASON_TIMED_OUT,
    JobResult,
    ModelJob,
    ModelJobDispatcher,
)
from sandbox_executor.orchestration.slot_stage_runner import (
    ACCEPTANCE_ACTION,
    STAGE_LOG_FILE,
    SlotStageRunner,
    StageDrafter,
    StageExitHooks,
    StageLog,
    acceptance_verified,
)
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.work_queue import WorkEntry

_INTENT_FILES = ("intents/card-1.md", "intents/card-1.coverage.md")
_ROW = SlotRow("s1", "agent-s1", "model-s1", "local", (), True)
_DRAFTING = WorkEntry("card-1", DRAFTING_PICK_CLASS)


class _Queue:
    def __init__(self, *results: JobResult | None) -> None:
        self.results = list(results)
        self.jobs: list[ModelJob] = []

    def submit(self, job: ModelJob) -> str:
        self.jobs.append(job)
        return f"job-{len(self.jobs)}"

    def wait(self, job_id: str, timeout_seconds: float) -> JobResult | None:
        return self.results.pop(0) if self.results else JobResult(ok=True, written_paths=_INTENT_FILES)


def _run_stage(queue: _Queue, stage: str, *subject: object) -> StageRecord:
    lifecycle = SlotStageRunner(ModelJobDispatcher(queue), lambda entry: _INTENT_FILES).lifecycle
    steps: dict[str, Callable[..., StageRecord]] = {
        STAGE_DRAFT: lifecycle.draft_entry,
        STAGE_VERIFY: lifecycle.verify_acceptance,
        STAGE_DIAGNOSE: lifecycle.diagnose,
    }
    return steps[stage](_ROW, *subject)


def test_draft_runs_a_draft_intent_job_and_advances() -> None:
    queue = _Queue()
    record = _run_stage(queue, STAGE_DRAFT, _DRAFTING)
    assert (record.stage, record.outcome, record.card_id) == (STAGE_DRAFT, OUTCOME_ADVANCED, "card-1")
    assert [job.kind for job in queue.jobs] == [JOB_DRAFT_INTENT]


def test_draft_payload_reads_the_target_read_only_and_writes_only_intent_files() -> None:
    queue = _Queue()
    _run_stage(queue, STAGE_DRAFT, _DRAFTING)
    assert queue.jobs[0].payload == {"target_access": "read_only", "writable_paths": _INTENT_FILES}


def test_draft_stops_when_the_job_writes_a_stray_path() -> None:
    queue = _Queue(JobResult(ok=True, written_paths=(*_INTENT_FILES, "src/app.py")))
    record = _run_stage(queue, STAGE_DRAFT, _DRAFTING)
    assert record.outcome == OUTCOME_STOPPED
    assert "src/app.py" in record.detail


def test_draft_skips_an_entry_that_is_not_drafting() -> None:
    queue = _Queue()
    record = _run_stage(queue, STAGE_DRAFT, WorkEntry("card-2", "ready"))
    assert (record.stage, record.outcome) == (STAGE_DRAFT, OUTCOME_SKIPPED)
    assert queue.jobs == []


def test_verify_dispatches_a_verify_acceptance_job_and_advances() -> None:
    queue = _Queue(JobResult(ok=True))
    record = _run_stage(queue, STAGE_VERIFY, "card-3")
    assert (record.stage, record.outcome, record.card_id) == (STAGE_VERIFY, OUTCOME_ADVANCED, "card-3")
    assert [(job.kind, job.payload) for job in queue.jobs] == [(JOB_VERIFY_ACCEPTANCE, {"card_id": "card-3"})]


def test_diagnose_dispatches_a_diagnose_halt_job_with_the_halt_text() -> None:
    queue = _Queue(JobResult(ok=True))
    record = _run_stage(queue, STAGE_DIAGNOSE, "card-4", '{"status": "exploded"}')
    assert (record.stage, record.outcome, record.card_id) == (STAGE_DIAGNOSE, OUTCOME_ADVANCED, "card-4")
    assert [(job.kind, job.payload) for job in queue.jobs] == [
        (JOB_DIAGNOSE_HALT, {"halt_text": '{"status": "exploded"}'})
    ]


_STAGE_SUBJECTS: dict[str, tuple[object, ...]] = {
    STAGE_DRAFT: (_DRAFTING,),
    STAGE_VERIFY: ("card-1",),
    STAGE_DIAGNOSE: ("card-1", "halt"),
}


@pytest.mark.parametrize("stage", list(_STAGE_SUBJECTS))
def test_a_timed_out_job_stops_the_stage_with_timed_out(stage: str) -> None:
    record = _run_stage(_Queue(None), stage, *_STAGE_SUBJECTS[stage])
    assert (record.stage, record.outcome, record.detail) == (stage, OUTCOME_STOPPED, REASON_TIMED_OUT)


@pytest.mark.parametrize("stage", list(_STAGE_SUBJECTS))
def test_every_record_and_job_carries_the_slot_rows_agent_and_model(stage: str) -> None:
    queue = _Queue()
    record = _run_stage(queue, stage, *_STAGE_SUBJECTS[stage])
    assert (record.slot_id, record.agent, record.model) == ("s1", "agent-s1", "model-s1")
    assert [(job.slot_id, job.agent, job.model) for job in queue.jobs] == [("s1", "agent-s1", "model-s1")]


def test_stage_log_round_trips_appended_records(tmp_path: Path) -> None:
    log = StageLog(tmp_path / "state" / STAGE_LOG_FILE)
    log.append(StageRecord("s1", "card-1", STAGE_DRAFT, "agent-s1", "model-s1", OUTCOME_ADVANCED), 10.0)
    log.append(StageRecord("s1", "card-1", STAGE_VERIFY, "agent-s1", "model-s1", OUTCOME_STOPPED, "unmet"), 11.0)
    assert log.rows() == [
        {
            "agent": "agent-s1",
            "card_id": "card-1",
            "detail": "",
            "model": "model-s1",
            "outcome": OUTCOME_ADVANCED,
            "slot_id": "s1",
            "stage": STAGE_DRAFT,
            "timestamp": 10.0,
        },
        {
            "agent": "agent-s1",
            "card_id": "card-1",
            "detail": "unmet",
            "model": "model-s1",
            "outcome": OUTCOME_STOPPED,
            "slot_id": "s1",
            "stage": STAGE_VERIFY,
            "timestamp": 11.0,
        },
    ]


def test_stage_log_reads_a_missing_file_as_empty(tmp_path: Path) -> None:
    assert StageLog(tmp_path / STAGE_LOG_FILE).rows() == []


def test_stage_log_skips_a_corrupt_line(tmp_path: Path) -> None:
    path = tmp_path / STAGE_LOG_FILE
    log = StageLog(path)
    log.append(StageRecord("s1", "card-1", STAGE_DRAFT, "a", "m", OUTCOME_ADVANCED), 1.0)
    with path.open("a", encoding="utf-8") as handle:
        handle.write("{not json\n[1, 2]\n")
    assert [row["stage"] for row in log.rows()] == [STAGE_DRAFT]


@pytest.mark.parametrize(
    ("result", "written"),
    [(JobResult(ok=True, written_paths=_INTENT_FILES), True), (JobResult(ok=False, detail="refused"), False)],
)
def test_stage_drafter_reports_written_only_for_an_advanced_draft_and_logs_once(
    tmp_path: Path, result: JobResult, written: bool
) -> None:
    log = StageLog(tmp_path / STAGE_LOG_FILE)
    runner = SlotStageRunner(ModelJobDispatcher(_Queue(result)), lambda entry: _INTENT_FILES)
    drafter = StageDrafter(runner, log, lambda: 5.0)
    assert drafter.draft(_ROW, _DRAFTING) is written
    (row,) = log.rows()
    assert (row["stage"], row["timestamp"]) == (STAGE_DRAFT, 5.0)


@pytest.mark.parametrize(
    ("record", "verified"),
    [
        (StageRecord("s1", "card-1", STAGE_VERIFY, "agent-s1", "model-s1", OUTCOME_ADVANCED), True),
        (StageRecord("s1", "card-1", STAGE_VERIFY, "agent-s1", "model-s1", OUTCOME_STOPPED, "unmet"), False),
        (StageRecord("s1", "card-1", STAGE_DRAFT, "agent-s1", "model-s1", OUTCOME_ADVANCED), False),
        (None, False),
    ],
)
def test_acceptance_verified_only_for_an_advanced_verify_record(record: StageRecord | None, verified: bool) -> None:
    assert acceptance_verified(record) is verified


def test_stage_exit_hooks_forwards_pr_number_into_verify_acceptance_when_present(tmp_path: Path) -> None:
    queue = _Queue(JobResult(ok=True), JobResult(ok=True))
    runner = SlotStageRunner(ModelJobDispatcher(queue), lambda entry: _INTENT_FILES)
    hooks = StageExitHooks(runner, StageLog(tmp_path / STAGE_LOG_FILE), lambda: 12.0)
    classification = FlowExitClassification(flow_class="ready", action=ACCEPTANCE_ACTION, status="ready", exit_code=0)
    hooks.flow_exited(_ROW, classification, WorkEntry("4242", "ready"), {"status": "ready", "pr_number": 77})
    hooks.flow_exited(_ROW, classification, WorkEntry("4242", "ready"), {"status": "ready"})
    assert [job.payload for job in queue.jobs] == [{"card_id": "4242", "pr_number": 77}, {"card_id": "4242"}]


def test_slot_stage_runner_forwards_promotion_state_from_init_and_setter() -> None:
    entry = WorkEntry("4242", "ready")
    default_runner = SlotStageRunner(ModelJobDispatcher(_Queue()), lambda _entry: _INTENT_FILES)
    assert default_runner.lifecycle.actions.promotion_state(entry) is None

    initial_state = PromotionState(is_draft=False, head_sha="abc1234", comments=("ok",), card_column="In review")
    seen: list[WorkEntry] = []

    def init_reader(item: WorkEntry) -> PromotionState | None:
        seen.append(item)
        return initial_state

    runner = SlotStageRunner(ModelJobDispatcher(_Queue()), lambda _entry: _INTENT_FILES, promotion_state=init_reader)
    assert runner.lifecycle.actions.promotion_state(entry) == initial_state
    assert seen == [entry]

    updated_state = PromotionState(is_draft=True, head_sha="def5678", comments=(), card_column="In progress")
    runner.set_promotion_state(lambda _item: updated_state)
    assert runner.lifecycle.actions.promotion_state(entry) == updated_state
    assert runner.lifecycle.actions.intent_files(entry) == _INTENT_FILES

    runner.set_promotion_state(None)
    assert runner.lifecycle.actions.promotion_state(entry) is None
