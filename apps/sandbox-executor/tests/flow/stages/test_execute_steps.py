from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

import pytest
from sandbox_executor.decomposition_rule import DECISION_DECOMPOSED, DECISION_OVER_BUDGET, DecompositionDecision
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.dispatch import _stage_failure
from sandbox_executor.flow.stages.execute import ExecuteStage, run_execute_stage
from sandbox_executor.git import EMPTY_DIFF_STATUS

from tests.flow.stages.test_execute import (
    EXEC_BRANCH,
    EXEC_ID,
    EXECUTE,
    NOTHING_KEPT,
    OUTCOME,
    PLAN,
    REMOTE_FAILURE,
    SUB_INTENT,
    SUPERSEDING_WRITER,
    host_remote_failure,
    run_stage3,
    stage3_context,
    summary_row,
)

PLAN_PREFIX = PLAN.removesuffix("/_")
EARLIER = f"{PLAN_PREFIX}/E-1-claude-agent-claude-opus-5-5/_"


class _Recorder:
    def __init__(self, return_value: Any = None) -> None:
        self.return_value = return_value
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((args, kwargs))
        return self.return_value


def prepared_stage(context: FlowContext, resume_partial: bool = False, **state: Any) -> ExecuteStage:
    stage = ExecuteStage(context, resume_partial)
    row = state.pop("summary_row", summary_row())
    exit_code = state.pop("exit_code", 0)
    fields: dict[str, Any] = {
        "plan_prefix": PLAN_PREFIX,
        "repo_dir": context.target_worktree,
        "preferred_suffix": "-CLA-CO5.5",
        "target_branch": "main",
        "existing_executions": {EARLIER},
        "executor_args": [PLAN, "claude-agent", "claude-opus-5-5"],
        "exit_code": exit_code,
        "exec_branch": EXEC_BRANCH,
        "exec_id": EXEC_ID,
        "exec_ref": f"refs/remotes/origin/{EXEC_BRANCH}",
        "summary_row": row,
        "container_status": str(row["status"]) if row else None,
        "base_payload": {
            "execution_id": EXEC_ID,
            "execution_branch": EXEC_BRANCH,
            "status": str(row["status"]) if row else None,
            "exit_code": exit_code,
            "token_reduce": context.token_reduce,
        },
        "changed": ["src/app.py"],
        **state,
    }
    for name, value in fields.items():
        setattr(stage.state, name, value)
    return stage


@pytest.fixture(autouse=True)
def isolated_cooldown_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


@pytest.fixture
def ctx(tmp_path) -> FlowContext:
    return stage3_context(tmp_path)


LAST_RUNG = "claude-haiku-4-5"


@pytest.fixture
def last_rung_ctx(tmp_path) -> FlowContext:
    return stage3_context(tmp_path, model=LAST_RUNG)


def test_steps_run_in_the_documented_order(ctx):
    stage = ExecuteStage(ctx)
    assert [step.__name__ for step in stage.steps()] == [
        "preflight",
        "admit_and_refresh_plan",
        "resume_point",
        "salvage_partial",
        "dispatch_executor",
        "adopt_execution_branch",
        "check_container_outcome",
        "guard_empty_diff",
    ]


def test_run_stops_at_the_first_step_result_and_logs_the_start(ctx, monkeypatch):
    stop = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED, error="stop")
    later = _Recorder()
    monkeypatch.setattr(ExecuteStage, "preflight", lambda _self: None)
    monkeypatch.setattr(ExecuteStage, "admit_and_refresh_plan", lambda _self: stop)
    monkeypatch.setattr(ExecuteStage, "resume_point", later)
    assert run_execute_stage(ctx) is stop
    assert later.calls == []
    assert "Starting Stage 3: Plan Execution" in ctx.logs[0]


class TestPreflight:
    def test_continues_and_records_the_plan_prefix_and_suffix(self, ctx):
        stage = ExecuteStage(ctx)
        assert stage.preflight() is None
        assert stage.state.plan_prefix == PLAN_PREFIX and stage.state.repo_dir == ctx.target_worktree
        assert stage.state.preferred_suffix.startswith("-")

    def test_stops_on_a_hard_veto_with_a_bare_result(self, ctx, monkeypatch):
        monkeypatch.setattr(f"{EXECUTE}.execution_veto_error", lambda *_a, **_kw: "vetoed")
        result = ExecuteStage(ctx).preflight()
        assert result is not None and result.error == "vetoed" and "execute" not in ctx.stage_results

    def test_stops_with_the_dry_run_result(self, tmp_path, monkeypatch):
        ctx = stage3_context(tmp_path, dry_run=True)
        admission = _Recorder()
        refresh = _Recorder()
        monkeypatch.setattr(f"{EXECUTE}.admission_stage_failure", admission)
        monkeypatch.setattr(f"{EXECUTE}.plan_refresh_stage_failure", refresh)
        result = ExecuteStage(ctx).preflight()
        assert result is not None and result.status == StageStatus.SUCCESS and result.payload["dry_run"] is True
        assert len(admission.calls) == 1
        assert len(refresh.calls) == 1


class TestAdmitAndRefreshPlan:
    @pytest.fixture(autouse=True)
    def _no_stage_conflicts(self, monkeypatch):
        monkeypatch.setattr(f"{EXECUTE}.at_stage_boundary", lambda *_a, **_kw: None)

    def test_continues_and_records_the_target_branch_and_decision(self, tmp_path, monkeypatch):
        ctx = stage3_context(tmp_path, intent_data={"slug": "x", "target_branch": "develop"})
        decision = DecompositionDecision("execute")
        monkeypatch.setattr(f"{EXECUTE}._plan_budget_decision", lambda *_a, **_kw: decision)
        monkeypatch.setattr(f"{EXECUTE}.admission_stage_failure", lambda *_a, **_kw: None)
        monkeypatch.setattr(f"{EXECUTE}.plan_refresh_stage_failure", lambda *_a, **_kw: None)
        stage = prepared_stage(ctx, target_branch="")
        assert stage.admit_and_refresh_plan() is None
        assert stage.state.target_branch == "develop" and stage.state.precheck is decision

    def test_stops_on_an_over_budget_plan(self, ctx, monkeypatch):
        decision = DecompositionDecision(DECISION_OVER_BUDGET, entropy=20.0, entropy_budget=15.0)
        monkeypatch.setattr(f"{EXECUTE}._plan_budget_decision", lambda *_a, **_kw: decision)
        result = prepared_stage(ctx).admit_and_refresh_plan()
        assert result is not None and result.payload["over_budget"] is True
        assert result.payload["dispatched"] is False


class TestResumePoint:
    def test_stops_when_the_snapshot_cannot_be_fetched(self, ctx, monkeypatch):
        fetch = _Recorder()
        monkeypatch.setattr(f"{EXECUTE}._snapshot_child_branches", lambda *_a, **_kw: None)
        monkeypatch.setattr(f"{EXECUTE}.fetch_base", fetch)
        result = prepared_stage(ctx).resume_point()
        assert result is not None and "could not fetch origin branches under" in str(result.error)
        assert fetch.calls == []

    def test_stops_when_the_base_cannot_be_fetched(self, ctx, monkeypatch):
        monkeypatch.setattr(f"{EXECUTE}._snapshot_child_branches", lambda *_a, **_kw: set())
        monkeypatch.setattr(f"{EXECUTE}.fetch_base", host_remote_failure)
        result = prepared_stage(ctx).resume_point()
        assert result is not None and result.error == f"Execute stage failed: {REMOTE_FAILURE}"

    def test_continues_with_the_snapshot_and_the_executor_arguments(self, ctx, monkeypatch):
        fetch = _Recorder()
        monkeypatch.setattr(f"{EXECUTE}._snapshot_child_branches", lambda *_a, **_kw: {EARLIER})
        monkeypatch.setattr(f"{EXECUTE}.fetch_base", fetch)
        stage = prepared_stage(ctx, existing_executions=set(), executor_args=[])
        assert stage.resume_point() is None
        assert fetch.calls == [((ctx.target_worktree, "main"), {})]
        assert stage.state.existing_executions == {EARLIER}
        assert stage.state.executor_args == [PLAN, "claude-agent", "claude-opus-5-5"]


class TestSalvagePartial:
    def test_does_nothing_without_a_resume(self, ctx, monkeypatch):
        salvage = _Recorder()
        monkeypatch.setattr(f"{EXECUTE}.salvage_for_resume", salvage)
        assert prepared_stage(ctx).salvage_partial() is None
        assert salvage.calls == []

    def test_stops_undispatched_when_salvage_fails(self, ctx, monkeypatch):
        monkeypatch.setattr(
            f"{EXECUTE}.salvage_for_resume", lambda *_a, **_kw: (set(), "Execute stage failed: salvage")
        )
        result = prepared_stage(ctx, resume_partial=True).salvage_partial()
        assert result is not None and result.payload == {"dispatched": False}

    def test_appends_the_partial_branch_and_logs_the_resume(self, ctx, monkeypatch):
        salvaged = {EARLIER, "salvaged"}
        find = _Recorder(EARLIER)
        monkeypatch.setattr(f"{EXECUTE}.salvage_for_resume", lambda *_a, **_kw: (salvaged, None))
        monkeypatch.setattr(f"{EXECUTE}._resumable_partial_branch", find)
        stage = prepared_stage(ctx, resume_partial=True)
        assert stage.salvage_partial() is None
        assert find.calls == [((ctx.target_worktree, salvaged), {})]
        assert stage.state.existing_executions == salvaged and stage.state.executor_args[-1] == EARLIER
        assert any(f"Stage 3 resume: continuing partial work from {EARLIER}" in line for line in ctx.logs)


class TestDispatchExecutor:
    @staticmethod
    def _dispatch(
        ctx,
        monkeypatch: pytest.MonkeyPatch,
        exit_code: int = 0,
        held: set[str] | None = None,
        push_fails: bool = False,
    ):
        dispatch = _Recorder(exit_code)
        publish = host_remote_failure if push_fails else (lambda *_a, **_kw: None)
        with monkeypatch.context() as mp:
            mp.setattr(f"{EXECUTE}._dispatch_role", dispatch)
            mp.setattr(f"{EXECUTE}.hold_unrecorded_executions", lambda _c, _p, before: before | (held or set()))
            mp.setattr(f"{EXECUTE}.publish_new_child_branches", publish)
            stage = prepared_stage(ctx, exit_code=-1)
            result = stage.dispatch_executor()
        assert dispatch.calls == [((ctx, "executor", [PLAN, "claude-agent", "claude-opus-5-5"]), {})]
        return stage, result

    def test_continues_after_a_clean_exit_and_push(self, ctx, monkeypatch):
        stage, result = self._dispatch(ctx, monkeypatch)
        assert result is None and stage.state.exit_code == 0 and stage.state.push_error is None

    def test_stops_on_a_failed_exit_before_the_push_error(self, ctx, monkeypatch):
        stage, result = self._dispatch(ctx, monkeypatch, exit_code=4, push_fails=True)
        assert result is not None and result.error == "Execute stage failed: executor agent exited with code 4."
        assert stage.state.push_error == REMOTE_FAILURE

    def test_stops_on_a_push_error(self, ctx, monkeypatch):
        _, result = self._dispatch(ctx, monkeypatch, push_fails=True)
        assert result is not None and result.error == f"Execute stage failed: {REMOTE_FAILURE}. {NOTHING_KEPT}"
        assert result.payload == {"exit_code": 0, "recovery_refs": [], "recovery_pushed": False}

    def test_stops_on_a_held_unrecorded_branch(self, ctx, monkeypatch):
        _, result = self._dispatch(ctx, monkeypatch, held={EXEC_BRANCH})
        assert result is not None and "kept local and not pushed" in str(result.error)


class TestAdoptExecutionBranch:
    def test_continues_with_the_branch_summary_row_and_base_payload(self, ctx, monkeypatch):
        row = summary_row()
        discover = _Recorder((EXEC_BRANCH, None))
        track = _Recorder()
        monkeypatch.setattr(f"{OUTCOME}._fetch_refspecs_error", lambda *_a, **_kw: None)
        monkeypatch.setattr(f"{OUTCOME}._discover_child_branch", discover)
        monkeypatch.setattr(f"{OUTCOME}._track_local_branch", track)
        monkeypatch.setattr(f"{OUTCOME}._read_ledger_rows", lambda *_a, **_kw: [row])
        stage = prepared_stage(ctx, exec_branch="", summary_row=None, base_payload={}, exit_code=0)
        assert stage.adopt_execution_branch() is None
        assert discover.calls[-1][1] == {"before": {EARLIER}, "preferred_suffix": "-CLA-CO5.5"}
        assert track.calls == [((ctx, EXEC_BRANCH), {})]
        state = stage.state
        assert (state.exec_branch, state.exec_id, state.summary_row) == (EXEC_BRANCH, EXEC_ID, row)
        assert state.exec_ref == f"refs/remotes/origin/{EXEC_BRANCH}" and ctx.execution_branch == EXEC_BRANCH
        assert state.base_payload == {
            "execution_id": EXEC_ID,
            "execution_branch": EXEC_BRANCH,
            "status": "success",
            "exit_code": 0,
            "token_reduce": ctx.token_reduce,
        }

    def test_stops_on_an_ambiguous_branch_without_an_exit_code(self, ctx, monkeypatch):
        monkeypatch.setattr(f"{OUTCOME}._fetch_refspecs_error", lambda *_a, **_kw: None)
        monkeypatch.setattr(f"{OUTCOME}._discover_child_branch", lambda *_a, **_kw: (None, "two new branches"))
        result = prepared_stage(ctx).adopt_execution_branch()
        assert result is not None and result.error == "Execute stage failed: two new branches." and result.payload == {}


class TestCheckContainerOutcome:
    def test_continues_for_a_successful_container(self, ctx):
        assert prepared_stage(ctx).check_container_outcome() is None

    def test_stops_on_a_non_zero_exit(self, ctx):
        result = prepared_stage(ctx, exit_code=3).check_container_outcome()
        assert result is not None and result.error == "Execute stage failed: executor agent exited with code 3."
        assert result.payload["execution_branch"] == EXEC_BRANCH

    def test_stops_on_an_over_budget_row(self, ctx):
        row = summary_row(DECISION_OVER_BUDGET, entropy=20.0, entropy_budget=15.0)
        result = prepared_stage(ctx, summary_row=row).check_container_outcome()
        assert result is not None and result.payload["over_budget"] is True and result.payload["dispatched"] is True

    def test_runs_the_sub_intent_list_for_a_decomposed_plan(self, ctx, monkeypatch):
        done = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS)
        decision = DecompositionDecision(DECISION_DECOMPOSED, sub_intents=[SUB_INTENT])
        stage = prepared_stage(ctx, summary_row=summary_row(DECISION_DECOMPOSED), precheck=decision)
        run_children = _Recorder(done)
        monkeypatch.setattr(f"{OUTCOME}._run_decomposed_plan", run_children)
        assert stage.check_container_outcome() is done
        assert run_children.calls[-1][0][2]["plan_branch"] == PLAN


class TestGuardEmptyDiff:
    def test_continues_with_the_changed_paths(self, ctx, monkeypatch):
        changed = _Recorder(["a.py", "b.py"])
        monkeypatch.setattr(f"{OUTCOME}._resolve_branch_ref", lambda *_a, **_kw: "plan-sha")
        monkeypatch.setattr(f"{OUTCOME}.changed_paths", changed)
        stage = prepared_stage(ctx, changed=[])
        assert stage.guard_empty_diff() is None
        assert changed.calls == [((ctx.target_worktree, "plan-sha", f"refs/remotes/origin/{EXEC_BRANCH}"), {})]
        assert stage.state.changed == ["a.py", "b.py"]

    def test_stops_when_the_plan_branch_cannot_be_resolved(self, ctx, monkeypatch):
        monkeypatch.setattr(f"{OUTCOME}._resolve_branch_ref", lambda *_a, **_kw: None)
        result = prepared_stage(ctx).guard_empty_diff()
        assert result is not None and "could not verify the execution diff" in str(result.error)

    def test_stops_and_supersedes_a_claimed_success_on_an_empty_diff(self, ctx, monkeypatch):
        writer = _Recorder(None)
        monkeypatch.setattr(f"{OUTCOME}._resolve_branch_ref", lambda *_a, **_kw: "plan-sha")
        monkeypatch.setattr(f"{OUTCOME}.changed_paths", lambda *_a, **_kw: [])
        monkeypatch.setattr(SUPERSEDING_WRITER, writer)
        result = prepared_stage(ctx).guard_empty_diff()
        assert result is not None and result.payload["status"] == EMPTY_DIFF_STATUS
        assert result.payload["superseding_row_recorded"] is True
        assert writer.calls[-1][0][1] == EXEC_BRANCH


class TestRecordExecution:
    def test_records_a_successful_stage(self, ctx, monkeypatch):
        monkeypatch.setattr(f"{EXECUTE}.touch_set_violation_result", lambda *_a, **_kw: None)
        result = prepared_stage(ctx).record_execution()
        assert result.status == StageStatus.SUCCESS and ctx.stage_results["execute"] is result
        assert result.payload["changed_files"] == 1 and result.payload["execution_id"] == EXEC_ID

    def test_captures_tested_head_before_stage_end_sync(self, ctx, monkeypatch):
        from types import SimpleNamespace

        heads = iter(["tested-sha", "merged-sha"])

        def fake_git(*_a, **_k):
            return SimpleNamespace(returncode=0, stdout=f"{next(heads)}\n")

        sync_end = _Recorder(None)
        monkeypatch.setattr(f"{EXECUTE}.touch_set_violation_result", lambda *_a, **_kw: None)
        monkeypatch.setattr(f"{EXECUTE}.run_git", fake_git)
        monkeypatch.setattr(f"{EXECUTE}.at_stage_boundary", sync_end)
        result = prepared_stage(ctx).record_execution()
        assert len(sync_end.calls) == 1
        assert result.status == StageStatus.SUCCESS
        assert result.payload["head_sha"] == "tested-sha"

    def test_stops_on_a_non_success_status(self, ctx):
        result = prepared_stage(ctx, summary_row=summary_row("failure")).record_execution()
        assert result.status == StageStatus.FAILED
        assert result.error == "Execute stage failed: executor agent recorded status 'failure': did it"

    def test_stops_on_a_missing_summary_row(self, ctx):
        result = prepared_stage(ctx, summary_row=None).record_execution()
        assert result.status == StageStatus.FAILED and "carries no executions.jsonl summary row" in str(result.error)


QUOTA_SUMMARY = "Plan execution failed with exit code 3 (quota (resets 2026-11-27T10:30Z))"
RECORDED_STATUS_ERROR = f"Execute stage failed: executor agent recorded status 'failure': {QUOTA_SUMMARY}"
SECONDS_STAMP = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z"


def run_only(stage: ExecuteStage, monkeypatch: pytest.MonkeyPatch, *steps: str) -> StageResult:
    def prepared_steps(live: ExecuteStage) -> tuple[Callable[[], StageResult | None], ...]:
        live.state = stage.state
        return tuple(getattr(live, name) for name in steps)

    with monkeypatch.context() as mp:
        mp.setattr(ExecuteStage, "steps", prepared_steps)
        mp.setattr(f"{OUTCOME}._resolve_branch_ref", lambda *_a, **_kw: "plan-sha")
        mp.setattr(f"{OUTCOME}.changed_paths", lambda *_a, **_kw: [])
        mp.setattr(SUPERSEDING_WRITER, lambda *_a, **_kw: None)
        return run_execute_stage(stage.context, stage.resume_partial)


def parked_lines(ctx: FlowContext) -> list[str]:
    return [line for line in ctx.logs if "parked_quota" in line]


@pytest.mark.parametrize(
    ("steps", "row_status", "exit_code"),
    [
        ((), "failure", 0),
        (("guard_empty_diff",), "failure", 0),
        (("check_container_outcome",), "failure", 3),
        (("check_container_outcome",), "failure", 1),
    ],
)
def test_failed_quota_run_records_the_park_on_each_path(last_rung_ctx, monkeypatch, steps, row_status, exit_code):
    row = summary_row(row_status, summary=QUOTA_SUMMARY)
    result = run_only(prepared_stage(last_rung_ctx, summary_row=row, exit_code=exit_code), monkeypatch, *steps)
    record = result.payload["quota_park"]
    assert result.status == StageStatus.FAILED
    assert (record["status"], record["stage"]) == ("parked_quota", "execute")
    assert (record["reset_at"], record["resume_after"]) == ("2026-11-27T10:30:00Z", "2026-11-27T10:31:00Z")
    assert re.fullmatch(SECONDS_STAMP, record["recorded_at"])
    assert last_rung_ctx.stage_results["execute"].payload["quota_park"] is record
    assert len(parked_lines(last_rung_ctx)) == 1


def test_recorded_status_error_text_is_unchanged_by_the_park(last_rung_ctx, monkeypatch):
    result = run_only(
        prepared_stage(last_rung_ctx, summary_row=summary_row("failure", summary=QUOTA_SUMMARY)), monkeypatch
    )
    assert result.error == RECORDED_STATUS_ERROR


@pytest.mark.parametrize("exit_code", [3, 1])
def test_exit_code_error_text_is_unchanged_by_the_park(last_rung_ctx, monkeypatch, exit_code):
    row = summary_row("failure", summary=QUOTA_SUMMARY)
    result = run_only(
        prepared_stage(last_rung_ctx, summary_row=row, exit_code=exit_code), monkeypatch, "check_container_outcome"
    )
    assert result.error == f"Execute stage failed: executor agent exited with code {exit_code}."


def test_empty_diff_error_text_is_unchanged_by_the_park(tmp_path, monkeypatch):
    row = summary_row("failure", summary=QUOTA_SUMMARY)
    parked = run_only(
        prepared_stage(stage3_context(tmp_path / "a", model=LAST_RUNG), summary_row=row),
        monkeypatch,
        "guard_empty_diff",
    )
    unparked_stage = prepared_stage(stage3_context(tmp_path / "b", model=LAST_RUNG), summary_row=row)
    with monkeypatch.context() as mp:
        mp.setattr(f"{OUTCOME}._resolve_branch_ref", lambda *_a, **_kw: "plan-sha")
        mp.setattr(f"{OUTCOME}.changed_paths", lambda *_a, **_kw: [])
        mp.setattr(SUPERSEDING_WRITER, lambda *_a, **_kw: None)
        unparked = unparked_stage.guard_empty_diff()
    assert unparked is not None and "quota_park" not in unparked.payload
    assert parked.error == unparked.error


def test_bare_quota_summary_records_null_times(last_rung_ctx, monkeypatch):
    row = summary_row("failure", summary="Plan execution failed with exit code 3 (quota)")
    record = run_only(prepared_stage(last_rung_ctx, summary_row=row), monkeypatch).payload["quota_park"]
    assert (record["reset_at"], record["resume_after"]) == (None, None)
    assert "no reset time was named" in parked_lines(last_rung_ctx)[0]


@pytest.mark.parametrize(
    ("named", "expected"),
    [
        ({"agent": "codex-agent", "model": "gpt-9"}, ("codex-agent", "gpt-9")),
        ({}, ("claude-agent", LAST_RUNG)),
    ],
)
def test_exhausted_runner_comes_from_the_row_then_the_context(last_rung_ctx, monkeypatch, named, expected):
    row = summary_row("failure", summary=QUOTA_SUMMARY, **named)
    record = run_only(prepared_stage(last_rung_ctx, summary_row=row), monkeypatch).payload["quota_park"]
    assert (record["exhausted_agent"], record["exhausted_model"]) == expected
    line = parked_lines(last_rung_ctx)[0]
    assert all(part in line for part in (*expected, "2026-11-27T10:31:00Z"))


@pytest.mark.parametrize(
    ("steps", "row", "exit_code"),
    [
        ((), summary_row("failure"), 0),
        (("guard_empty_diff",), summary_row("failure"), 0),
        (("check_container_outcome",), summary_row("failure"), 3),
        ((), None, 0),
    ],
)
def test_failure_without_quota_cause_has_no_park(ctx, monkeypatch, steps, row, exit_code):
    result = run_only(prepared_stage(ctx, summary_row=row, exit_code=exit_code), monkeypatch, *steps)
    assert result.status == StageStatus.FAILED
    assert "quota_park" not in result.payload
    assert parked_lines(ctx) == []


def test_successful_run_has_no_park(ctx, monkeypatch):
    stage = prepared_stage(ctx, summary_row=summary_row(summary=QUOTA_SUMMARY))
    monkeypatch.setattr(f"{EXECUTE}.touch_set_violation_result", lambda *_a, **_kw: None)
    result = run_only(stage, monkeypatch)
    assert result.status == StageStatus.SUCCESS
    assert "quota_park" not in result.payload
    assert parked_lines(ctx) == []


def test_quota_failure_steps_down_and_retries_from_the_partial_work(ctx, monkeypatch):
    attempts: list[tuple[str, bool, str, Any]] = []

    def run_steps(live: ExecuteStage) -> StageResult:
        attempts.append((ctx.model, live.resume_partial, live.state.start_time, live.state.summary_row))
        if len(attempts) == 1:
            live.state.summary_row = summary_row("failure", summary=QUOTA_SUMMARY)
            return _stage_failure(ctx, FlowStage.EXECUTE, live.state.start_time, RECORDED_STATUS_ERROR)
        return StageResult(stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS, payload={"status": "success"})

    monkeypatch.setattr(ExecuteStage, "_run_steps", run_steps)
    result = run_execute_stage(ctx)
    start_time = attempts[0][2]

    assert result.status == StageStatus.SUCCESS
    assert [attempt[:3] for attempt in attempts] == [
        ("claude-opus-5-5", False, start_time),
        ("claude-sonnet-4-6", True, start_time),
    ]
    assert attempts[1][3] is None
    [step_down] = result.payload["model_step_downs"]
    assert (step_down["exhausted_model"], step_down["replacement_model"]) == ("claude-opus-5-5", "claude-sonnet-4-6")
    assert "quota_park" not in result.payload
    assert parked_lines(ctx) == []


def test_step_down_redispatches_the_executor_on_the_next_rung_with_its_partial_head(ctx):
    partial = f"{PLAN_PREFIX}/E-2-claude-agent-CO5.5/_"
    rows = [[summary_row("failure", summary=QUOTA_SUMMARY)], [summary_row()]]
    result, mocks = run_stage3(
        ctx,
        _read_ledger_rows={"side_effect": rows},
        _republish_recorded_execution={"return_value": (None, None)},
        _newest_partial_head={"return_value": (partial, "partial-sha")},
    )

    assert result.status == StageStatus.SUCCESS, result.error
    dispatched = [call.args[2] for call in mocks["_dispatch_role"].call_args_list]
    assert dispatched == [
        [PLAN, "claude-agent", "claude-opus-5-5"],
        [PLAN, "claude-agent", "claude-sonnet-4-6", partial],
    ]
    assert [record["replacement_model"] for record in result.payload["model_step_downs"]] == ["claude-sonnet-4-6"]


def test_quota_failures_walk_the_ladder_then_park_on_the_last_rung(ctx):
    quota_row = [summary_row("failure", summary=QUOTA_SUMMARY)]
    result, mocks = run_stage3(ctx, _read_ledger_rows={"return_value": quota_row})

    assert result.status == StageStatus.FAILED
    assert [call.args[2][2] for call in mocks["_dispatch_role"].call_args_list] == [
        "claude-opus-5-5",
        "claude-sonnet-4-6",
        LAST_RUNG,
    ]
    assert len(result.payload["model_step_downs"]) == 2
    assert (result.payload["quota_park"]["stage"], result.payload["quota_park"]["exhausted_model"]) == (
        "execute",
        LAST_RUNG,
    )


def test_non_quota_failure_makes_exactly_one_attempt(ctx):
    result, mocks = run_stage3(ctx, _read_ledger_rows={"return_value": [summary_row("failure")]})

    assert result.status == StageStatus.FAILED
    assert mocks["_dispatch_role"].call_count == 1
    assert "model_step_downs" not in result.payload
