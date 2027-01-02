from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

import pytest
from sandbox_executor.orchestration.card_moves import COLUMN_IN_PROGRESS, COLUMN_IN_REVIEW
from sandbox_executor.orchestration.slot_drafting import DRAFTING_PICK_CLASS
from sandbox_executor.orchestration.slot_lifecycle import (
    OUTCOME_ADVANCED,
    OUTCOME_COMPLETE,
    OUTCOME_IDLE,
    OUTCOME_SKIPPED,
    OUTCOME_STOPPED,
    OUTCOME_WAITING,
    READY_TO_MERGE_HEADING,
    REASON_CARD_NOT_IN_REVIEW,
    REASON_LAUNCH_REFUSED,
    REASON_MISSING_READY_COMMENT,
    REASON_POST_MERGE_FAILED,
    REASON_PR_IS_DRAFT,
    REASON_PROMOTION_STATE_MISSING,
    STAGE_DIAGNOSE,
    STAGE_DRAFT,
    STAGE_LAUNCH,
    STAGE_ORDER,
    STAGE_PICK,
    STAGE_POST_MERGE,
    STAGE_READINESS,
    STAGE_VERIFY,
    LifecycleState,
    PromotionState,
    SlotLifecycle,
    StageRecord,
    has_ready_to_merge_comment,
    post_merge_gate_refusal,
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
from tests.orchestration.slot_rigs import SLOT_A

_INTENT_FILES = ("intents/x.md", "intents/x.coverage.md")
_DRAFTING = WorkEntry("card-1", DRAFTING_PICK_CLASS)
_READY = WorkEntry("card-1", "ready")
_Paths = tuple[str, ...]
_HEAD_SHA = "abc1234"
_READY_PROMOTION = PromotionState(
    is_draft=False,
    head_sha=_HEAD_SHA,
    comments=(f"**{READY_TO_MERGE_HEADING}**\n\nVerified at head `{_HEAD_SHA}`.",),
    card_column=COLUMN_IN_REVIEW,
)


@dataclass
class _Actions:
    entry: WorkEntry | None = None
    refusal: str | None = None
    launches: bool = True
    finished: bool = True
    merges: bool = True
    promotion: PromotionState | None = _READY_PROMOTION
    allowed: _Paths = _INTENT_FILES
    calls: list[str] = field(default_factory=list)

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

    def promotion_state(self, entry: WorkEntry) -> PromotionState | None:
        self.calls.append("promotion_state")
        return self.promotion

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


class _LifecycleRig:
    def __init__(self, *results: JobResult | None, root: Path | str | None = None, **actions: Any) -> None:
        self.actions = _Actions(**actions)
        self.queue = _Queue(*results)
        self.lifecycle = SlotLifecycle(self.actions, ModelJobDispatcher(self.queue), root=root)

    def step_at(self, stage: str, entry: WorkEntry = _DRAFTING) -> tuple[LifecycleState, StageRecord]:
        state = LifecycleState(entry=entry, completed=STAGE_ORDER[: STAGE_ORDER.index(stage)])
        return self.lifecycle.step(SLOT_A, state)


def _stages_and_outcomes(records: tuple[StageRecord, ...]) -> list[tuple[str, str]]:
    return [(record.stage, record.outcome) for record in records]


def test_stage_order_is_pick_draft_readiness_launch_verify_post_merge() -> None:
    assert STAGE_ORDER == ("pick", "draft", "readiness", "launch", "verify", "post_merge")


def test_pick_returning_none_is_idle_with_unchanged_state() -> None:
    state = LifecycleState()
    new_state, record = _LifecycleRig().lifecycle.step(SLOT_A, state)
    assert new_state is state
    assert (record.stage, record.outcome) == (STAGE_PICK, OUTCOME_IDLE)


def test_drafting_card_runs_draft_job_on_slot_model_then_stages_in_order_until_flow_waits() -> None:
    rig = _LifecycleRig(JobResult(ok=True, written_paths=_INTENT_FILES), entry=_DRAFTING, finished=False)
    state, records = rig.lifecycle.run(replace(SLOT_A, slot_id="slot-b", agent="codex", model="gpt"))
    assert _stages_and_outcomes(records) == [
        (STAGE_PICK, OUTCOME_ADVANCED),
        (STAGE_DRAFT, OUTCOME_ADVANCED),
        (STAGE_READINESS, OUTCOME_ADVANCED),
        (STAGE_LAUNCH, OUTCOME_ADVANCED),
        (STAGE_VERIFY, OUTCOME_WAITING),
    ]
    assert [(job.kind, job.agent, job.model, job.slot_id) for job in rig.queue.jobs] == [
        (JOB_DRAFT_INTENT, "codex", "gpt", "slot-b")
    ]
    assert rig.actions.calls == ["pick", "intent_files", "readiness_refusal", "launch", "flow_finished"]
    assert state.completed == STAGE_ORDER[:4]


def test_ready_card_skips_draft_without_a_job() -> None:
    rig = _LifecycleRig()
    state, record = rig.step_at(STAGE_DRAFT, _READY)
    assert (record.stage, record.outcome) == (STAGE_DRAFT, OUTCOME_SKIPPED)
    assert state.completed == (STAGE_PICK, STAGE_DRAFT)
    assert rig.queue.jobs == []


def test_readiness_refusal_stops_with_refusal_text_and_never_launches() -> None:
    rig = _LifecycleRig(entry=_READY, refusal="scope overlaps a running flow")
    state, records = rig.lifecycle.run(SLOT_A)
    assert (records[-1].stage, records[-1].outcome) == (STAGE_READINESS, OUTCOME_STOPPED)
    assert records[-1].detail == "scope overlaps a running flow"
    assert state.stopped_reason == "scope overlaps a running flow"
    assert "launch" not in rig.actions.calls


@pytest.mark.parametrize(
    ("stage", "answers", "reason"),
    [
        (STAGE_LAUNCH, {"launches": False}, REASON_LAUNCH_REFUSED),
        (STAGE_POST_MERGE, {"merges": False}, REASON_POST_MERGE_FAILED),
    ],
)
def test_launch_refused_or_failed_post_merge_stops_lifecycle(stage: str, answers: dict[str, bool], reason: str) -> None:
    state, record = _LifecycleRig(**answers).step_at(stage)
    assert (record.stage, record.outcome, record.detail) == (stage, OUTCOME_STOPPED, reason)
    assert state.stopped_reason == reason


def test_draft_writing_outside_intent_files_stops_naming_the_path() -> None:
    result = JobResult(ok=True, written_paths=(*_INTENT_FILES, "src/app.py"))
    state, record = _LifecycleRig(result).step_at(STAGE_DRAFT)
    assert record.outcome == OUTCOME_STOPPED
    assert "src/app.py" in record.detail
    assert state.stopped_reason == record.detail
    assert STAGE_DRAFT not in state.completed


def test_draft_writing_only_intent_and_coverage_files_advances() -> None:
    state, record = _LifecycleRig(JobResult(ok=True, written_paths=_INTENT_FILES)).step_at(STAGE_DRAFT)
    assert (record.stage, record.outcome) == (STAGE_DRAFT, OUTCOME_ADVANCED)
    assert state.completed == (STAGE_PICK, STAGE_DRAFT)


def test_draft_job_payload_is_read_only_target_with_intent_files_writable() -> None:
    rig = _LifecycleRig()
    rig.step_at(STAGE_DRAFT)
    assert rig.queue.jobs[0].payload == {"target_access": "read_only", "writable_paths": _INTENT_FILES}
    assert rig.queue.jobs[0].card_id == "card-1"


def test_verify_waits_without_job_until_flow_finished_then_dispatches_verify_with_card_id() -> None:
    rig = _LifecycleRig(finished=False)
    state = LifecycleState(entry=_DRAFTING, completed=STAGE_ORDER[:4])
    waiting_state, waiting = rig.lifecycle.step(SLOT_A, state)
    assert waiting_state is state
    assert (waiting.stage, waiting.outcome) == (STAGE_VERIFY, OUTCOME_WAITING)
    assert rig.queue.jobs == []
    rig.actions.finished = True
    verified_state, verified = rig.lifecycle.step(SLOT_A, state)
    assert (verified.stage, verified.outcome) == (STAGE_VERIFY, OUTCOME_ADVANCED)
    assert [(job.kind, job.payload) for job in rig.queue.jobs] == [(JOB_VERIFY_ACCEPTANCE, {"card_id": "card-1"})]
    assert verified_state.completed == STAGE_ORDER[:5]


def test_failed_verify_result_stops_lifecycle() -> None:
    state, record = _LifecycleRig(JobResult(ok=False, detail="criterion 2 unmet")).step_at(STAGE_VERIFY)
    assert (record.stage, record.outcome, record.detail) == (STAGE_VERIFY, OUTCOME_STOPPED, "criterion 2 unmet")
    assert state.stopped_reason == "criterion 2 unmet"


def test_full_run_completes_with_six_records_on_the_slot_rows_agent_and_model() -> None:
    slot = replace(SLOT_A, slot_id="slot-c", agent="gemini", model="pro")
    state, records = _LifecycleRig(entry=_DRAFTING).lifecycle.run(slot)
    assert [record.stage for record in records] == list(STAGE_ORDER)
    assert records[-1].outcome == OUTCOME_COMPLETE
    assert {(record.slot_id, record.card_id, record.agent, record.model) for record in records} == {
        ("slot-c", "card-1", "gemini", "pro")
    }
    assert state.completed == STAGE_ORDER


def test_two_slots_run_their_whole_lifecycle_on_their_own_agent_and_model() -> None:
    first, second = _LifecycleRig(entry=_DRAFTING), _LifecycleRig(entry=_DRAFTING)
    _, first_records = first.lifecycle.run(replace(SLOT_A, slot_id="slot-1", agent="claude", model="opus"))
    _, second_records = second.lifecycle.run(replace(SLOT_A, slot_id="slot-2", agent="codex", model="gpt"))
    assert {(record.agent, record.model) for record in first_records} == {("claude", "opus")}
    assert {(record.agent, record.model) for record in second_records} == {("codex", "gpt")}
    assert {(job.slot_id, job.agent, job.model) for job in first.queue.jobs} == {("slot-1", "claude", "opus")}
    assert {(job.slot_id, job.agent, job.model) for job in second.queue.jobs} == {("slot-2", "codex", "gpt")}
    assert [job.kind for job in second.queue.jobs] == [JOB_DRAFT_INTENT, JOB_VERIFY_ACCEPTANCE]


@pytest.mark.parametrize(
    ("state", "outcome", "detail"),
    [
        (LifecycleState(entry=_DRAFTING, stopped_reason="halted"), OUTCOME_STOPPED, "halted"),
        (LifecycleState(entry=_DRAFTING, completed=STAGE_ORDER), OUTCOME_COMPLETE, ""),
    ],
)
def test_stopped_or_complete_state_does_nothing_on_further_step(
    state: LifecycleState, outcome: str, detail: str
) -> None:
    rig = _LifecycleRig(entry=_DRAFTING)
    new_state, record = rig.lifecycle.step(SLOT_A, state)
    assert new_state is state
    assert (record.stage, record.outcome, record.detail) == ("", outcome, detail)
    assert rig.actions.calls == []
    assert rig.queue.jobs == []


def test_diagnose_halt_dispatches_diagnose_job_with_halt_text_on_slot_model() -> None:
    rig = _LifecycleRig(JobResult(ok=True, detail="transient"))
    record = rig.lifecycle.diagnose(replace(SLOT_A, slot_id="slot-d", agent="codex", model="gpt"), "card-9", "boom")
    assert (record.stage, record.outcome, record.card_id) == (STAGE_DIAGNOSE, OUTCOME_ADVANCED, "card-9")
    assert rig.queue.jobs == [ModelJob(JOB_DIAGNOSE_HALT, "card-9", "slot-d", "codex", "gpt", {"halt_text": "boom"})]


def test_draft_job_timeout_stops_lifecycle_with_timed_out() -> None:
    state, records = _LifecycleRig(None, entry=_DRAFTING).lifecycle.run(SLOT_A)
    assert (records[-1].stage, records[-1].outcome, records[-1].detail) == (
        STAGE_DRAFT,
        OUTCOME_STOPPED,
        REASON_TIMED_OUT,
    )
    assert state.stopped_reason == REASON_TIMED_OUT


def test_draft_entry_runs_one_read_only_draft_job_on_the_slot_model() -> None:
    rig = _LifecycleRig(JobResult(ok=True, written_paths=_INTENT_FILES))
    record = rig.lifecycle.draft_entry(replace(SLOT_A, slot_id="slot-e", agent="codex", model="gpt"), _DRAFTING)
    assert record == StageRecord("slot-e", "card-1", STAGE_DRAFT, "codex", "gpt", OUTCOME_ADVANCED)
    assert [(job.kind, job.payload) for job in rig.queue.jobs] == [
        (JOB_DRAFT_INTENT, {"target_access": "read_only", "writable_paths": _INTENT_FILES})
    ]


def test_draft_entry_stops_on_a_stray_written_path() -> None:
    rig = _LifecycleRig(JobResult(ok=True, written_paths=("src/app.py",)))
    record = rig.lifecycle.draft_entry(SLOT_A, _DRAFTING)
    assert (record.stage, record.outcome) == (STAGE_DRAFT, OUTCOME_STOPPED)
    assert "src/app.py" in record.detail


@pytest.mark.parametrize(
    ("result", "outcome", "detail"),
    [(JobResult(ok=True), OUTCOME_ADVANCED, ""), (None, OUTCOME_STOPPED, REASON_TIMED_OUT)],
)
def test_verify_acceptance_dispatches_verify_job_for_the_card(
    result: JobResult | None, outcome: str, detail: str
) -> None:
    rig = _LifecycleRig(result)
    record = rig.lifecycle.verify_acceptance(replace(SLOT_A, slot_id="slot-f", agent="gemini", model="pro"), "card-7")
    assert record == StageRecord("slot-f", "card-7", STAGE_VERIFY, "gemini", "pro", outcome, detail)
    assert [(job.kind, job.payload) for job in rig.queue.jobs] == [(JOB_VERIFY_ACCEPTANCE, {"card_id": "card-7"})]


def test_diagnose_records_a_diagnose_stage_on_the_slot_model() -> None:
    rig = _LifecycleRig(JobResult(ok=True))
    record = rig.lifecycle.diagnose(replace(SLOT_A, slot_id="slot-g", agent="codex", model="gpt"), "card-8", "boom")
    assert record == StageRecord("slot-g", "card-8", STAGE_DIAGNOSE, "codex", "gpt", OUTCOME_ADVANCED)
    assert rig.queue.jobs == [ModelJob(JOB_DIAGNOSE_HALT, "card-8", "slot-g", "codex", "gpt", {"halt_text": "boom"})]


def _draft(written: _Paths, allowed: _Paths = _INTENT_FILES, root: Path | str | None = None) -> StageRecord:
    rig = _LifecycleRig(JobResult(ok=True, written_paths=written), root=root)
    rig.actions.allowed = allowed
    return rig.lifecycle.draft_entry(SLOT_A, _DRAFTING)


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


@pytest.mark.parametrize("stage", [STAGE_VERIFY, STAGE_POST_MERGE])
@pytest.mark.parametrize(
    ("promotion", "expected_reason"),
    [
        (PromotionState(True, _HEAD_SHA, _READY_PROMOTION.comments, COLUMN_IN_REVIEW), REASON_PR_IS_DRAFT),
        (PromotionState(False, _HEAD_SHA, (), COLUMN_IN_REVIEW), REASON_MISSING_READY_COMMENT),
        (
            PromotionState(False, _HEAD_SHA, (f"**{READY_TO_MERGE_HEADING}**\n\nhead `old9999`",), COLUMN_IN_REVIEW),
            REASON_MISSING_READY_COMMENT,
        ),
        (
            PromotionState(False, _HEAD_SHA, _READY_PROMOTION.comments, COLUMN_IN_PROGRESS),
            REASON_CARD_NOT_IN_REVIEW,
        ),
        (None, REASON_PROMOTION_STATE_MISSING),
    ],
)
def test_verify_and_post_merge_fail_closed_when_pr_is_not_promoted_and_in_review(
    stage: str, promotion: PromotionState | None, expected_reason: str
) -> None:
    rig = _LifecycleRig(promotion=promotion)
    state, record = rig.step_at(stage)
    assert (record.stage, record.outcome) == (stage, OUTCOME_STOPPED)
    assert expected_reason in record.detail
    assert state.stopped_reason == record.detail
    assert "post_merge" not in rig.actions.calls
    assert STAGE_POST_MERGE not in state.completed


def test_promoted_pr_with_head_sha_comment_and_in_review_card_advances_through_post_merge() -> None:
    rig = _LifecycleRig(promotion=_READY_PROMOTION)
    verified_state, verify_record = rig.step_at(STAGE_VERIFY)
    assert (verify_record.stage, verify_record.outcome) == (STAGE_VERIFY, OUTCOME_ADVANCED)
    done_state, post_record = rig.lifecycle.step(SLOT_A, verified_state)
    assert (post_record.stage, post_record.outcome) == (STAGE_POST_MERGE, OUTCOME_COMPLETE)
    assert done_state.completed == STAGE_ORDER
    assert "post_merge" in rig.actions.calls


@pytest.mark.parametrize("stage", [STAGE_VERIFY, STAGE_POST_MERGE])
def test_actions_without_promotion_state_method_fail_closed(stage: str) -> None:
    class _LegacyActions:
        def pick(self, row: SlotRow) -> WorkEntry | None:
            return _DRAFTING

        def intent_files(self, entry: WorkEntry) -> tuple[str, ...]:
            return _INTENT_FILES

        def readiness_refusal(self, entry: WorkEntry) -> str | None:
            return None

        def launch(self, row: SlotRow, entry: WorkEntry) -> bool:
            return True

        def flow_finished(self, entry: WorkEntry) -> bool:
            return True

        def post_merge(self, row: SlotRow, entry: WorkEntry) -> bool:
            return True

    lifecycle = SlotLifecycle(cast(Any, _LegacyActions()), ModelJobDispatcher(_Queue()))
    state = LifecycleState(entry=_DRAFTING, completed=STAGE_ORDER[: STAGE_ORDER.index(stage)])
    new_state, record = lifecycle.step(SLOT_A, state)
    assert (record.stage, record.outcome, record.detail) == (stage, OUTCOME_STOPPED, REASON_PROMOTION_STATE_MISSING)
    assert new_state.stopped_reason == REASON_PROMOTION_STATE_MISSING


@pytest.mark.parametrize(
    ("comment", "expected"),
    [
        (f"**{READY_TO_MERGE_HEADING}**\n\nVerified at head `{_HEAD_SHA}`.", True),
        (f"## {READY_TO_MERGE_HEADING}\n\nVerified at `{_HEAD_SHA}`.", True),
        (f"{READY_TO_MERGE_HEADING}\n\n{_HEAD_SHA}", True),
        (f"### **{READY_TO_MERGE_HEADING}:**\n\nhead `{_HEAD_SHA}`", True),
        (f"not {READY_TO_MERGE_HEADING} at {_HEAD_SHA}", False),
        (f"This PR is not {READY_TO_MERGE_HEADING} at {_HEAD_SHA}", False),
        (f"This PR is {READY_TO_MERGE_HEADING} at {_HEAD_SHA}", False),
        (f"{READY_TO_MERGE_HEADING}? No, {_HEAD_SHA}", False),
        (f"**{READY_TO_MERGE_HEADING}**\n\nNo sha here", False),
        (f"**{READY_TO_MERGE_HEADING}**\n\nhead `old9999`", False),
    ],
)
def test_ready_to_merge_comment_requires_exact_standalone_heading_and_head_sha(comment: str, expected: bool) -> None:
    assert has_ready_to_merge_comment((comment,), _HEAD_SHA) is expected
    refusal = post_merge_gate_refusal(PromotionState(False, _HEAD_SHA, (comment,), COLUMN_IN_REVIEW))
    assert (refusal is None) is expected
    if not expected:
        assert refusal == REASON_MISSING_READY_COMMENT


def test_ready_to_merge_comment_rejects_empty_head_sha() -> None:
    assert not has_ready_to_merge_comment((f"**{READY_TO_MERGE_HEADING}**\n\n{_HEAD_SHA}",), "")
