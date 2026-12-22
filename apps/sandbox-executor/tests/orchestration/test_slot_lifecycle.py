from __future__ import annotations

from pathlib import Path

import pytest
from sandbox_executor.orchestration.slot_drafting import DRAFTING_PICK_CLASS
from sandbox_executor.orchestration.slot_lifecycle import (
    OUTCOME_ADVANCED,
    OUTCOME_COMPLETE,
    OUTCOME_IDLE,
    OUTCOME_SKIPPED,
    OUTCOME_STOPPED,
    OUTCOME_WAITING,
    REASON_LAUNCH_REFUSED,
    REASON_POST_MERGE_FAILED,
    STAGE_DIAGNOSE,
    STAGE_DRAFT,
    STAGE_LAUNCH,
    STAGE_ORDER,
    STAGE_PICK,
    STAGE_POST_MERGE,
    STAGE_READINESS,
    STAGE_VERIFY,
    LifecycleState,
    SlotLifecycle,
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
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.work_queue import WorkEntry

_INTENT_FILES = ("intents/x.md", "intents/x.coverage.md")
_READY_PICK_CLASS = "ready"
_Paths = tuple[str, ...]


class _Actions:
    def __init__(
        self,
        entry: WorkEntry | None,
        refusal: str | None = None,
        launches: bool = True,
        finished: bool = True,
        merges: bool = True,
    ) -> None:
        self.entry = entry
        self.refusal = refusal
        self.launches = launches
        self.finished = finished
        self.merges = merges
        self.allowed = _INTENT_FILES
        self.calls: list[str] = []

    def pick(self, row: SlotRow) -> WorkEntry | None:
        self.calls.append("pick")
        return self.entry

    def intent_files(self, entry: WorkEntry) -> tuple[str, ...]:
        self.calls.append("intent_files")
        return self.allowed

    def readiness_refusal(self, entry: WorkEntry) -> str | None:
        self.calls.append("readiness_refusal")
        return self.refusal

    def launch(self, row: SlotRow, entry: WorkEntry) -> bool:
        self.calls.append("launch")
        return self.launches

    def flow_finished(self, entry: WorkEntry) -> bool:
        self.calls.append("flow_finished")
        return self.finished

    def post_merge(self, row: SlotRow, entry: WorkEntry) -> bool:
        self.calls.append("post_merge")
        return self.merges


class _Queue:
    def __init__(self, *results: JobResult | None) -> None:
        self.results = list(results)
        self.jobs: list[ModelJob] = []

    def submit(self, job: ModelJob) -> str:
        self.jobs.append(job)
        return f"job-{len(self.jobs)}"

    def wait(self, job_id: str, timeout_seconds: float) -> JobResult | None:
        return self.results.pop(0) if self.results else JobResult(ok=True)


def _row(slot_id: str = "slot-a", agent: str = "claude", model: str = "opus") -> SlotRow:
    return SlotRow(slot_id, agent, model, "local", (), True)


def _card(pick_class: str = DRAFTING_PICK_CLASS) -> WorkEntry:
    return WorkEntry("card-1", pick_class)


def _lifecycle(actions: _Actions, queue: _Queue, root: Path | str | None = None) -> SlotLifecycle:
    return SlotLifecycle(actions, ModelJobDispatcher(queue), root=root)


def _stages_and_outcomes(records: tuple[StageRecord, ...]) -> list[tuple[str, str]]:
    return [(record.stage, record.outcome) for record in records]


def _state_at(stage: str, pick_class: str = DRAFTING_PICK_CLASS) -> LifecycleState:
    return LifecycleState(entry=_card(pick_class), completed=STAGE_ORDER[: STAGE_ORDER.index(stage)])


def test_stage_order_is_pick_draft_readiness_launch_verify_post_merge() -> None:
    assert STAGE_ORDER == ("pick", "draft", "readiness", "launch", "verify", "post_merge")


def test_pick_returning_none_is_idle_with_unchanged_state() -> None:
    state = LifecycleState()
    new_state, record = _lifecycle(_Actions(None), _Queue()).step(_row(), state)
    assert new_state is state
    assert (record.stage, record.outcome) == (STAGE_PICK, OUTCOME_IDLE)


def test_drafting_card_runs_draft_job_on_slot_model_then_stages_in_order_until_flow_waits() -> None:
    actions = _Actions(_card(), finished=False)
    queue = _Queue(JobResult(ok=True, written_paths=_INTENT_FILES))
    state, records = _lifecycle(actions, queue).run(_row("slot-b", "codex", "gpt"))
    assert _stages_and_outcomes(records) == [
        (STAGE_PICK, OUTCOME_ADVANCED),
        (STAGE_DRAFT, OUTCOME_ADVANCED),
        (STAGE_READINESS, OUTCOME_ADVANCED),
        (STAGE_LAUNCH, OUTCOME_ADVANCED),
        (STAGE_VERIFY, OUTCOME_WAITING),
    ]
    assert [(job.kind, job.agent, job.model, job.slot_id) for job in queue.jobs] == [
        (JOB_DRAFT_INTENT, "codex", "gpt", "slot-b")
    ]
    assert actions.calls == ["pick", "intent_files", "readiness_refusal", "launch", "flow_finished"]
    assert state.completed == STAGE_ORDER[:4]


def test_ready_card_skips_draft_without_a_job() -> None:
    queue = _Queue()
    state, record = _lifecycle(_Actions(None), queue).step(_row(), _state_at(STAGE_DRAFT, _READY_PICK_CLASS))
    assert (record.stage, record.outcome) == (STAGE_DRAFT, OUTCOME_SKIPPED)
    assert state.completed == (STAGE_PICK, STAGE_DRAFT)
    assert queue.jobs == []


def test_readiness_refusal_stops_with_refusal_text_and_never_launches() -> None:
    actions = _Actions(_card(_READY_PICK_CLASS), refusal="scope overlaps a running flow")
    state, records = _lifecycle(actions, _Queue()).run(_row())
    assert (records[-1].stage, records[-1].outcome) == (STAGE_READINESS, OUTCOME_STOPPED)
    assert records[-1].detail == "scope overlaps a running flow"
    assert state.stopped_reason == "scope overlaps a running flow"
    assert "launch" not in actions.calls


@pytest.mark.parametrize(
    ("stage", "actions", "reason"),
    [
        (STAGE_LAUNCH, _Actions(None, launches=False), REASON_LAUNCH_REFUSED),
        (STAGE_POST_MERGE, _Actions(None, merges=False), REASON_POST_MERGE_FAILED),
    ],
)
def test_launch_refused_or_failed_post_merge_stops_lifecycle(stage: str, actions: _Actions, reason: str) -> None:
    state, record = _lifecycle(actions, _Queue()).step(_row(), _state_at(stage))
    assert (record.stage, record.outcome, record.detail) == (stage, OUTCOME_STOPPED, reason)
    assert state.stopped_reason == reason


def test_draft_writing_outside_intent_files_stops_naming_the_path() -> None:
    queue = _Queue(JobResult(ok=True, written_paths=(*_INTENT_FILES, "src/app.py")))
    state, record = _lifecycle(_Actions(None), queue).step(_row(), _state_at(STAGE_DRAFT))
    assert record.outcome == OUTCOME_STOPPED
    assert "src/app.py" in record.detail
    assert state.stopped_reason == record.detail
    assert STAGE_DRAFT not in state.completed


def test_draft_writing_only_intent_and_coverage_files_advances() -> None:
    queue = _Queue(JobResult(ok=True, written_paths=_INTENT_FILES))
    state, record = _lifecycle(_Actions(None), queue).step(_row(), _state_at(STAGE_DRAFT))
    assert (record.stage, record.outcome) == (STAGE_DRAFT, OUTCOME_ADVANCED)
    assert state.completed == (STAGE_PICK, STAGE_DRAFT)


def test_draft_job_payload_is_read_only_target_with_intent_files_writable() -> None:
    queue = _Queue()
    _lifecycle(_Actions(None), queue).step(_row(), _state_at(STAGE_DRAFT))
    assert queue.jobs[0].payload == {"target_access": "read_only", "writable_paths": _INTENT_FILES}
    assert queue.jobs[0].card_id == "card-1"


def test_verify_waits_without_job_until_flow_finished_then_dispatches_verify_with_card_id() -> None:
    actions = _Actions(None, finished=False)
    queue = _Queue()
    lifecycle = _lifecycle(actions, queue)
    state = _state_at(STAGE_VERIFY)
    waiting_state, waiting = lifecycle.step(_row(), state)
    assert waiting_state is state
    assert (waiting.stage, waiting.outcome) == (STAGE_VERIFY, OUTCOME_WAITING)
    assert queue.jobs == []
    actions.finished = True
    verified_state, verified = lifecycle.step(_row(), state)
    assert (verified.stage, verified.outcome) == (STAGE_VERIFY, OUTCOME_ADVANCED)
    assert [(job.kind, job.payload) for job in queue.jobs] == [(JOB_VERIFY_ACCEPTANCE, {"card_id": "card-1"})]
    assert verified_state.completed == STAGE_ORDER[:5]


def test_failed_verify_result_stops_lifecycle() -> None:
    queue = _Queue(JobResult(ok=False, detail="criterion 2 unmet"))
    state, record = _lifecycle(_Actions(None), queue).step(_row(), _state_at(STAGE_VERIFY))
    assert (record.stage, record.outcome, record.detail) == (STAGE_VERIFY, OUTCOME_STOPPED, "criterion 2 unmet")
    assert state.stopped_reason == "criterion 2 unmet"


def test_full_run_completes_with_six_records_on_the_slot_rows_agent_and_model() -> None:
    state, records = _lifecycle(_Actions(_card()), _Queue()).run(_row("slot-c", "gemini", "pro"))
    assert [record.stage for record in records] == list(STAGE_ORDER)
    assert records[-1].outcome == OUTCOME_COMPLETE
    assert {(record.slot_id, record.card_id, record.agent, record.model) for record in records} == {
        ("slot-c", "card-1", "gemini", "pro")
    }
    assert state.completed == STAGE_ORDER


def test_two_slots_run_their_whole_lifecycle_on_their_own_agent_and_model() -> None:
    first_queue, second_queue = _Queue(), _Queue()
    _, first_records = _lifecycle(_Actions(_card()), first_queue).run(_row("slot-1", "claude", "opus"))
    _, second_records = _lifecycle(_Actions(_card()), second_queue).run(_row("slot-2", "codex", "gpt"))
    assert {(record.agent, record.model) for record in first_records} == {("claude", "opus")}
    assert {(record.agent, record.model) for record in second_records} == {("codex", "gpt")}
    assert {(job.slot_id, job.agent, job.model) for job in first_queue.jobs} == {("slot-1", "claude", "opus")}
    assert {(job.slot_id, job.agent, job.model) for job in second_queue.jobs} == {("slot-2", "codex", "gpt")}
    assert [job.kind for job in second_queue.jobs] == [JOB_DRAFT_INTENT, JOB_VERIFY_ACCEPTANCE]


@pytest.mark.parametrize(
    ("state", "outcome", "detail"),
    [
        (LifecycleState(entry=_card(), stopped_reason="halted"), OUTCOME_STOPPED, "halted"),
        (LifecycleState(entry=_card(), completed=STAGE_ORDER), OUTCOME_COMPLETE, ""),
    ],
)
def test_stopped_or_complete_state_does_nothing_on_further_step(
    state: LifecycleState, outcome: str, detail: str
) -> None:
    actions = _Actions(_card())
    queue = _Queue()
    new_state, record = _lifecycle(actions, queue).step(_row(), state)
    assert new_state is state
    assert (record.stage, record.outcome, record.detail) == ("", outcome, detail)
    assert actions.calls == []
    assert queue.jobs == []


def test_diagnose_halt_dispatches_diagnose_job_with_halt_text_on_slot_model() -> None:
    queue = _Queue(JobResult(ok=True, detail="transient"))
    record = _lifecycle(_Actions(None), queue).diagnose(_row("slot-d", "codex", "gpt"), "card-9", "boom")
    assert (record.stage, record.outcome, record.card_id) == (STAGE_DIAGNOSE, OUTCOME_ADVANCED, "card-9")
    assert queue.jobs == [ModelJob(JOB_DIAGNOSE_HALT, "card-9", "slot-d", "codex", "gpt", {"halt_text": "boom"})]


def test_draft_job_timeout_stops_lifecycle_with_timed_out() -> None:
    state, records = _lifecycle(_Actions(_card()), _Queue(None)).run(_row())
    assert (records[-1].stage, records[-1].outcome, records[-1].detail) == (
        STAGE_DRAFT,
        OUTCOME_STOPPED,
        REASON_TIMED_OUT,
    )
    assert state.stopped_reason == REASON_TIMED_OUT


def test_draft_entry_runs_one_read_only_draft_job_on_the_slot_model() -> None:
    queue = _Queue(JobResult(ok=True, written_paths=_INTENT_FILES))
    record = _lifecycle(_Actions(None), queue).draft_entry(_row("slot-e", "codex", "gpt"), _card())
    assert record == StageRecord("slot-e", "card-1", STAGE_DRAFT, "codex", "gpt", OUTCOME_ADVANCED)
    assert [(job.kind, job.payload) for job in queue.jobs] == [
        (JOB_DRAFT_INTENT, {"target_access": "read_only", "writable_paths": _INTENT_FILES})
    ]


def test_draft_entry_stops_on_a_stray_written_path() -> None:
    queue = _Queue(JobResult(ok=True, written_paths=("src/app.py",)))
    record = _lifecycle(_Actions(None), queue).draft_entry(_row(), _card())
    assert (record.stage, record.outcome) == (STAGE_DRAFT, OUTCOME_STOPPED)
    assert "src/app.py" in record.detail


@pytest.mark.parametrize(
    ("result", "outcome", "detail"),
    [(JobResult(ok=True), OUTCOME_ADVANCED, ""), (None, OUTCOME_STOPPED, REASON_TIMED_OUT)],
)
def test_verify_acceptance_dispatches_verify_job_for_the_card(
    result: JobResult | None, outcome: str, detail: str
) -> None:
    queue = _Queue(result)
    record = _lifecycle(_Actions(None), queue).verify_acceptance(_row("slot-f", "gemini", "pro"), "card-7")
    assert record == StageRecord("slot-f", "card-7", STAGE_VERIFY, "gemini", "pro", outcome, detail)
    assert [(job.kind, job.payload) for job in queue.jobs] == [(JOB_VERIFY_ACCEPTANCE, {"card_id": "card-7"})]


def test_diagnose_records_a_diagnose_stage_on_the_slot_model() -> None:
    queue = _Queue(JobResult(ok=True))
    record = _lifecycle(_Actions(None), queue).diagnose(_row("slot-g", "codex", "gpt"), "card-8", "boom")
    assert record == StageRecord("slot-g", "card-8", STAGE_DIAGNOSE, "codex", "gpt", OUTCOME_ADVANCED)
    assert queue.jobs == [ModelJob(JOB_DIAGNOSE_HALT, "card-8", "slot-g", "codex", "gpt", {"halt_text": "boom"})]


def _draft(written: _Paths, allowed: _Paths = _INTENT_FILES, root: Path | str | None = None) -> StageRecord:
    actions = _Actions(None)
    actions.allowed = allowed
    return _lifecycle(actions, _Queue(JobResult(ok=True, written_paths=written)), root).draft_entry(_row(), _card())


@pytest.mark.parametrize("case", ["abs_written", "dot_written", "abs_allowed"])
def test_draft_accepts_normalised_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    monkeypatch.chdir(tmp_path)
    abs_paths = tuple(str(tmp_path / p) for p in _INTENT_FILES)
    written = abs_paths if case == "abs_written" else tuple(f"./{p}" for p in _INTENT_FILES)
    written, allowed = (_INTENT_FILES, abs_paths) if case == "abs_allowed" else (written, _INTENT_FILES)
    record = _draft(written, allowed)
    assert (record.stage, record.outcome) == (STAGE_DRAFT, OUTCOME_ADVANCED)


@pytest.mark.parametrize("raw", ["src/app.py", "ABS:src/app.py", "intents/../src/app.py"])
def test_draft_rejects_unlisted_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.chdir(tmp_path)
    record = _draft((offending := str(tmp_path / raw[4:]) if raw.startswith("ABS:") else raw,))
    assert (record.outcome, offending in record.detail) == (OUTCOME_STOPPED, True)


@pytest.mark.parametrize("as_str", [False, True])
def test_draft_resolves_against_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, as_str: bool) -> None:
    monkeypatch.chdir(tmp_path)
    repo_root = tmp_path / "repo"
    root: Path | str = str(repo_root) if as_str else repo_root
    ok = _draft(tuple(str(repo_root / p) for p in _INTENT_FILES), root=root)
    bad = _draft((bad_path := str(tmp_path / _INTENT_FILES[0]),), root=root)
    assert (ok.outcome, bad.outcome, bad_path in bad.detail) == (OUTCOME_ADVANCED, OUTCOME_STOPPED, True)
