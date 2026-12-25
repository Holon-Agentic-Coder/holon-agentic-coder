from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.budgets import MAX_REPLAN_ATTEMPTS
from sandbox_executor.flow import FlowContext, FlowStage, PipelineEngine, StageResult, StageStatus, pipeline
from sandbox_executor.flow.admission_decision import AdmissionConflict, AdmissionDecision
from sandbox_executor.flow.stages import touch_set_guard, touch_set_widening, widened_plan_row_write
from sandbox_executor.flow.stages.touch_set_guard import (
    _TOUCH_SET_WIDENING_EXCLUDED,
    TOUCH_SET_VIOLATION,
    touch_set_violation_result,
)
from sandbox_executor.flow.stages.touch_set_widening import (
    MAX_BOUNDED_COMPANION_FILES,
    are_bounded_companions,
    widen_touch_set,
)
from sandbox_executor.module_budget_guard import MODULE_BUDGET_CHANGE_REFUSED, MODULE_BUDGET_CONFIG
from sandbox_executor.out_of_touch_set_evidence import CORRECTION_RECORDED_BY
from sandbox_executor.touch_set import TouchSet, TouchSetEntry

EXEC_BRANCH = "I-1-keep/P-1-a-b/E-1-a-b/_"
PLAN_BRANCH = "I-1-keep/P-1-a-b/_"
DECLARED_FILE = "apps/sandbox-executor/src/sandbox_executor/flow/stages/touch_set_guard.py"
SIBLING_COMPANION = "apps/sandbox-executor/src/sandbox_executor/flow/stages/touch_set_helper.py"
TEST_MIRROR_COMPANION = "apps/sandbox-executor/tests/flow/stages/test_touch_set_guard.py"
UNRELATED_FILE = "apps/other-app/src/other/unrelated.py"
START_TIME = "2026-12-20T00:00:00Z"


def _context(scope: list[str] | None = None, **extra_intent: Any) -> FlowContext:
    intent_data: dict[str, Any] = {"slug": "keep-passing", "scope": scope or [DECLARED_FILE], **extra_intent}
    return FlowContext(
        token_reduce=False,
        intent_data=intent_data,
        plan_branch=PLAN_BRANCH,
        execution_branch=EXEC_BRANCH,
        skip_calibrate=True,
    )


def _stub_guard_writes(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    recorded: list[dict[str, Any]] = []
    monkeypatch.setattr(
        touch_set_guard,
        "_append_superseding_execution_row",
        lambda _ctx, _branch, row, _base_ref=None: recorded.append(row),
    )
    return recorded


def _run_pipeline_with_execute_results(
    monkeypatch: pytest.MonkeyPatch,
    ctx: FlowContext,
    execute_results: list[StageResult],
) -> tuple[dict[str, StageResult], dict[str, int]]:
    counts = {"plan": 0, "execute": 0}
    results_iter = iter(execute_results)
    intent_ok = StageResult(stage=FlowStage.INTENT, status=StageStatus.SUCCESS)

    def fake_plan(context: FlowContext) -> StageResult:
        counts["plan"] += 1
        context.plan_branch = f"I-1-keep/P-{counts['plan']}-a-b/_"
        return StageResult(stage=FlowStage.PLAN, status=StageStatus.SUCCESS)

    def fake_execute(context: FlowContext) -> StageResult:
        counts["execute"] += 1
        res = next(results_iter)
        if res.payload.get("execution_branch"):
            context.execution_branch = str(res.payload["execution_branch"])
        return res

    monkeypatch.setattr(pipeline, "run_intent_stage", lambda _c: intent_ok)
    monkeypatch.setattr(pipeline, "run_plan_stage", fake_plan)
    monkeypatch.setattr(pipeline, "run_execute_stage", fake_execute)
    monkeypatch.setattr(
        pipeline,
        "run_review_stage",
        lambda _c: StageResult(stage=FlowStage.REVIEW, status=StageStatus.SUCCESS),
    )
    monkeypatch.setattr(pipeline, "save_checkpoint", lambda *_args, **_kwargs: "checkpoint.json")
    return PipelineEngine(ctx).run(), counts


def _violation_result(files: list[str], **extra_payload: Any) -> StageResult:
    return StageResult(
        stage=FlowStage.EXECUTE,
        status=StageStatus.FAILED,
        start_time=START_TIME,
        end_time=START_TIME,
        error="Execute stage failed: outside the touch set",
        payload={
            "execution_branch": EXEC_BRANCH,
            TOUCH_SET_VIOLATION: files,
            "replan_requested": True,
            "failure_reason": TOUCH_SET_VIOLATION,
            **extra_payload,
        },
    )


def test_bounded_companions_allow_list_and_limit():
    declared = TouchSet((TouchSetEntry(DECLARED_FILE),))
    assert are_bounded_companions(declared, [SIBLING_COMPANION, TEST_MIRROR_COMPANION]) is True
    assert are_bounded_companions(declared, [UNRELATED_FILE]) is False
    too_many = [
        f"apps/sandbox-executor/src/sandbox_executor/flow/stages/extra_{idx}.py"
        for idx in range(MAX_BOUNDED_COMPANION_FILES + 1)
    ]
    assert are_bounded_companions(declared, too_many) is False
    assert are_bounded_companions(declared, [MODULE_BUDGET_CONFIG]) is False


def test_widen_touch_set_preserves_order_and_symbols():
    declared = TouchSet((TouchSetEntry(DECLARED_FILE, ("touch_set_violation_result",)),))
    widened = widen_touch_set(declared, [DECLARED_FILE, SIBLING_COMPANION, TEST_MIRROR_COMPANION])
    assert widened.entries == (
        TouchSetEntry(DECLARED_FILE, ("touch_set_violation_result",)),
        TouchSetEntry(SIBLING_COMPANION),
        TouchSetEntry(TEST_MIRROR_COMPANION),
    )


def test_guard_preserves_passing_execution_for_bounded_companions(monkeypatch: pytest.MonkeyPatch):
    ctx = _context()
    refusals = _stub_guard_writes(monkeypatch)
    readmitted: list[TouchSet] = []

    def fake_readmit(_ctx: FlowContext, widened: TouchSet) -> AdmissionDecision:
        readmitted.append(widened)
        return AdmissionDecision(admitted=True)

    monkeypatch.setattr(touch_set_widening, "readmit_widened_touch_set", fake_readmit)
    base_payload: dict[str, Any] = {"execution_branch": EXEC_BRANCH, "status": "success"}
    summary_row = {"execution_id": "E-1", "test_pass_rate": 1.0}

    result = touch_set_violation_result(
        ctx, START_TIME, summary_row, [DECLARED_FILE, SIBLING_COMPANION, TEST_MIRROR_COMPANION], base_payload
    )

    assert result is None
    assert refusals == []
    assert len(readmitted) == 1
    assert [e.path for e in readmitted[0].entries] == [DECLARED_FILE, SIBLING_COMPANION, TEST_MIRROR_COMPANION]
    assert base_payload["execution_branch"] == EXEC_BRANCH
    assert base_payload["touch_set_widened"] is True
    assert base_payload["widened_touch_set_paths"] == [SIBLING_COMPANION, TEST_MIRROR_COMPANION]
    assert base_payload["execution_branch_preserved"] is True
    assert [entry["path"] for entry in ctx.intent_data["scope_expansion"]] == [SIBLING_COMPANION, TEST_MIRROR_COMPANION]


@pytest.mark.parametrize(
    "expansion_signal",
    [
        {"touch_set_expansion_requested": True},
        {"touch_set_expansion": [UNRELATED_FILE]},
    ],
    ids=["boolean-flag", "explicit-path-list"],
)
def test_guard_preserves_passing_execution_on_explicit_expansion_request(
    monkeypatch: pytest.MonkeyPatch, expansion_signal: dict[str, Any]
):
    ctx = _context()
    _stub_guard_writes(monkeypatch)
    readmitted: list[TouchSet] = []
    monkeypatch.setattr(
        touch_set_widening,
        "readmit_widened_touch_set",
        lambda _ctx, widened: readmitted.append(widened) or AdmissionDecision(admitted=True),
    )
    base_payload: dict[str, Any] = {"execution_branch": EXEC_BRANCH, "status": "success"}
    summary_row = {"execution_id": "E-1", "test_pass_rate": 1.0, **expansion_signal}

    result = touch_set_violation_result(ctx, START_TIME, summary_row, [DECLARED_FILE, UNRELATED_FILE], base_payload)

    assert result is None
    assert len(readmitted) == 1
    assert [e.path for e in readmitted[0].entries] == [DECLARED_FILE, UNRELATED_FILE]
    assert base_payload["touch_set_widened"] is True
    assert base_payload["execution_branch"] == EXEC_BRANCH


def test_guard_falls_back_to_replan_when_widened_admission_is_refused(monkeypatch: pytest.MonkeyPatch):
    ctx = _context()
    refusals = _stub_guard_writes(monkeypatch)
    conflict = AdmissionConflict("pull request #9", (SIBLING_COMPANION,))
    monkeypatch.setattr(
        touch_set_widening,
        "readmit_widened_touch_set",
        lambda _ctx, _widened: AdmissionDecision(admitted=False, conflicts=(conflict,)),
    )
    base_payload: dict[str, Any] = {"execution_branch": EXEC_BRANCH, "status": "success"}
    summary_row = {"execution_id": "E-1", "test_pass_rate": 1.0}

    result = touch_set_violation_result(ctx, START_TIME, summary_row, [DECLARED_FILE, SIBLING_COMPANION], base_payload)

    assert result is not None
    assert result.status == StageStatus.FAILED
    assert result.payload["replan_requested"] is True
    assert result.payload[TOUCH_SET_VIOLATION] == [SIBLING_COMPANION]
    assert len(refusals) == 1
    assert any("admission refused" in line for line in ctx.logs)


@pytest.mark.parametrize(
    ("files", "extra_payload"),
    [
        ([SIBLING_COMPANION], {"test_pass_rate": 1.0}),
        ([UNRELATED_FILE], {"test_pass_rate": 1.0, "touch_set_expansion_requested": True}),
    ],
    ids=["bounded-companion", "explicit-expansion"],
)
def test_pipeline_preserves_passing_execution_branch_without_rerunning_stages(
    monkeypatch: pytest.MonkeyPatch, files: list[str], extra_payload: dict[str, Any]
):
    ctx = _context()
    readmitted: list[TouchSet] = []
    monkeypatch.setattr(
        touch_set_widening,
        "readmit_widened_touch_set",
        lambda _ctx, widened: readmitted.append(widened) or AdmissionDecision(admitted=True),
    )

    results, counts = _run_pipeline_with_execute_results(monkeypatch, ctx, [_violation_result(files, **extra_payload)])

    execute = results["execute"]
    assert execute.status == StageStatus.SUCCESS
    assert ctx.execution_branch == EXEC_BRANCH
    assert counts == {"plan": 1, "execute": 1}
    assert ctx.replan_attempts == 0
    assert len(readmitted) == 1
    assert [e.path for e in readmitted[0].entries] == [DECLARED_FILE, *files]
    assert execute.payload["execution_branch"] == EXEC_BRANCH
    assert execute.payload["touch_set_widened"] is True
    assert execute.payload["widened_touch_set_paths"] == files
    assert execute.payload["execution_branch_preserved"] is True
    assert TOUCH_SET_VIOLATION not in execute.payload
    assert "replan_requested" not in execute.payload


def test_pipeline_falls_back_to_max_replans_when_admission_refused(monkeypatch: pytest.MonkeyPatch):
    ctx = _context()
    conflict = AdmissionConflict("pull request #12", (SIBLING_COMPANION,))
    monkeypatch.setattr(
        touch_set_widening,
        "readmit_widened_touch_set",
        lambda _ctx, _widened: AdmissionDecision(admitted=False, conflicts=(conflict,)),
    )
    failures = [_violation_result([SIBLING_COMPANION], test_pass_rate=1.0) for _ in range(MAX_REPLAN_ATTEMPTS + 1)]

    results, counts = _run_pipeline_with_execute_results(monkeypatch, ctx, failures)

    assert results["execute"].status == StageStatus.FAILED
    assert counts == {"plan": 1 + MAX_REPLAN_ATTEMPTS, "execute": 1 + MAX_REPLAN_ATTEMPTS}
    assert ctx.replan_attempts == MAX_REPLAN_ATTEMPTS
    assert results["execute"].payload["replan_attempts"] == MAX_REPLAN_ATTEMPTS


def test_pipeline_falls_back_to_max_replans_for_non_companions_without_expansion_request(
    monkeypatch: pytest.MonkeyPatch,
):
    ctx = _context()
    readmit_calls = 0

    def fail_if_called(_ctx: FlowContext, _widened: TouchSet) -> AdmissionDecision:
        nonlocal readmit_calls
        readmit_calls += 1
        return AdmissionDecision(admitted=True)

    monkeypatch.setattr(touch_set_widening, "readmit_widened_touch_set", fail_if_called)
    failures = [_violation_result([UNRELATED_FILE], test_pass_rate=1.0) for _ in range(MAX_REPLAN_ATTEMPTS + 1)]

    results, counts = _run_pipeline_with_execute_results(monkeypatch, ctx, failures)

    assert results["execute"].status == StageStatus.FAILED
    assert readmit_calls == 0
    assert counts == {"plan": 1 + MAX_REPLAN_ATTEMPTS, "execute": 1 + MAX_REPLAN_ATTEMPTS}
    assert ctx.replan_attempts == MAX_REPLAN_ATTEMPTS


@pytest.mark.parametrize("pass_rate", [0.5, None], ids=["partial-pass", "unmeasured"])
def test_pipeline_falls_back_to_max_replans_for_non_passing_execution(
    monkeypatch: pytest.MonkeyPatch, pass_rate: float | None
):
    ctx = _context()
    readmit_calls = 0

    def fail_if_called(_ctx: FlowContext, _widened: TouchSet) -> AdmissionDecision:
        nonlocal readmit_calls
        readmit_calls += 1
        return AdmissionDecision(admitted=True)

    monkeypatch.setattr(touch_set_widening, "readmit_widened_touch_set", fail_if_called)
    failures = [
        _violation_result([SIBLING_COMPANION], test_pass_rate=pass_rate) for _ in range(MAX_REPLAN_ATTEMPTS + 1)
    ]

    results, counts = _run_pipeline_with_execute_results(monkeypatch, ctx, failures)

    assert results["execute"].status == StageStatus.FAILED
    assert readmit_calls == 0
    assert counts == {"plan": 1 + MAX_REPLAN_ATTEMPTS, "execute": 1 + MAX_REPLAN_ATTEMPTS}
    assert ctx.replan_attempts == MAX_REPLAN_ATTEMPTS


@pytest.mark.parametrize("list_name", ["out_of_scope", "reserved"])
def test_guard_still_halts_excluded_paths_even_when_passing(monkeypatch: pytest.MonkeyPatch, list_name: str):
    ctx = _context(**{list_name: [SIBLING_COMPANION]})
    _stub_guard_writes(monkeypatch)
    monkeypatch.setattr(
        touch_set_widening,
        "readmit_widened_touch_set",
        lambda _ctx, _widened: pytest.fail("admission must not run for excluded paths"),
    )
    base_payload: dict[str, Any] = {"execution_branch": EXEC_BRANCH, "status": "success"}
    summary_row = {"execution_id": "E-1", "test_pass_rate": 1.0, "touch_set_expansion_requested": True}

    result = touch_set_violation_result(ctx, START_TIME, summary_row, [DECLARED_FILE, SIBLING_COMPANION], base_payload)

    assert result is not None
    assert result.status == StageStatus.FAILED
    assert result.payload["failure_reason"] == _TOUCH_SET_WIDENING_EXCLUDED
    assert "replan_requested" not in result.payload


def test_guard_still_refuses_budget_config_changes_even_when_passing(monkeypatch: pytest.MonkeyPatch):
    ctx = _context()
    _stub_guard_writes(monkeypatch)
    monkeypatch.setattr(
        touch_set_widening,
        "readmit_widened_touch_set",
        lambda _ctx, _widened: pytest.fail("admission must not run for budget config changes"),
    )
    base_payload: dict[str, Any] = {"execution_branch": EXEC_BRANCH, "status": "success"}
    summary_row = {"execution_id": "E-1", "test_pass_rate": 1.0, "touch_set_expansion_requested": True}

    result = touch_set_violation_result(
        ctx, START_TIME, summary_row, [DECLARED_FILE, MODULE_BUDGET_CONFIG], base_payload
    )

    assert result is not None
    assert result.status == StageStatus.FAILED
    assert result.payload["failure_reason"] == MODULE_BUDGET_CHANGE_REFUSED
    assert "replan_requested" not in result.payload


def test_pipeline_preserves_passing_execution_returned_on_replan_iteration(monkeypatch: pytest.MonkeyPatch):
    ctx = _context()
    readmitted: list[TouchSet] = []
    monkeypatch.setattr(
        touch_set_widening,
        "readmit_widened_touch_set",
        lambda _ctx, widened: readmitted.append(widened) or AdmissionDecision(admitted=True),
    )
    replan_exec_branch = "I-1-keep/P-2-a-b/E-2-a-b/_"
    execute_results = [
        _violation_result([SIBLING_COMPANION], test_pass_rate=0.5),
        _violation_result([SIBLING_COMPANION], test_pass_rate=1.0, execution_branch=replan_exec_branch),
    ]

    results, counts = _run_pipeline_with_execute_results(monkeypatch, ctx, execute_results)

    execute = results["execute"]
    assert execute.status == StageStatus.SUCCESS
    assert counts == {"plan": 2, "execute": 2}
    assert ctx.replan_attempts == 1
    assert ctx.execution_branch == replan_exec_branch
    assert execute.payload["execution_branch_preserved"] is True
    assert len(readmitted) == 1


def test_pipeline_preserves_passing_execution_on_final_replan_attempt(monkeypatch: pytest.MonkeyPatch):
    ctx = _context()
    monkeypatch.setattr(
        touch_set_widening,
        "readmit_widened_touch_set",
        lambda _ctx, _widened: AdmissionDecision(admitted=True),
    )
    final_branch = "I-1-keep/P-final/E-final/_"
    execute_results = [
        _violation_result([SIBLING_COMPANION], test_pass_rate=0.5) for _ in range(MAX_REPLAN_ATTEMPTS)
    ] + [_violation_result([SIBLING_COMPANION], test_pass_rate=1.0, execution_branch=final_branch)]

    results, counts = _run_pipeline_with_execute_results(monkeypatch, ctx, execute_results)

    assert results["execute"].status == StageStatus.SUCCESS
    assert counts == {"plan": 1 + MAX_REPLAN_ATTEMPTS, "execute": 1 + MAX_REPLAN_ATTEMPTS}
    assert ctx.replan_attempts == MAX_REPLAN_ATTEMPTS
    assert ctx.execution_branch == final_branch


def test_persist_widened_plan_touch_set_merges_scope_widening_and_resolves_parent_branch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    (tmp_path / ".git").mkdir()
    ctx = _context()
    ctx.target_worktree = str(tmp_path)
    ctx.plan_branch = None
    ctx.execution_branch = EXEC_BRANCH
    prior = {"path": SIBLING_COMPANION, "reason": "prior widening", "recorded_by_stage": "execute"}
    written: list[tuple[str, dict[str, Any]]] = []

    monkeypatch.setattr(touch_set_widening, "_has_origin_remote", lambda _repo: True)
    monkeypatch.setattr(
        touch_set_widening,
        "_latest_plan_row",
        lambda _repo, branch: {
            "plan_id": "P-1",
            "plan_branch": branch,
            "ledger_revision": 2,
            "scope_widening": [prior],
        },
    )

    def fake_append(_ctx: FlowContext, branch: str, _file: str, row: dict[str, Any], _msg: str) -> str | None:
        written.append((branch, row))
        return None

    monkeypatch.setattr(touch_set_widening, "_append_ledger_row", fake_append)
    widened = TouchSet(
        (TouchSetEntry(DECLARED_FILE), TouchSetEntry(SIBLING_COMPANION), TouchSetEntry(TEST_MIRROR_COMPANION))
    )
    new_entries = [
        {"path": SIBLING_COMPANION, "reason": "duplicate", "recorded_by_stage": "execute"},
        {"path": TEST_MIRROR_COMPANION, "reason": "new widening", "recorded_by_stage": "execute"},
    ]

    error = touch_set_widening._persist_widened_plan_touch_set(ctx, widened, new_entries)

    assert error is None
    assert len(written) == 1
    branch, row = written[0]
    assert branch == PLAN_BRANCH
    assert row["ledger_revision"] == 3
    assert [entry["path"] for entry in row["scope_widening"]] == [SIBLING_COMPANION, TEST_MIRROR_COMPANION]
    assert row["scope_widening"][0]["reason"] == "prior widening"


def test_persist_widened_plan_touch_set_numbers_above_an_execution_branch_revision(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    (tmp_path / ".git").mkdir()
    ctx = _context()
    ctx.target_worktree = str(tmp_path)
    ctx.execution_branch = EXEC_BRANCH
    branches_read: list[tuple[str, str | None]] = []
    written: list[dict[str, Any]] = []

    def revision_on_branches(_repo: str, plan_branch: str, execution_branch: str | None = None) -> int:
        branches_read.append((plan_branch, execution_branch))
        return 3

    monkeypatch.setattr(touch_set_widening, "_has_origin_remote", lambda _repo: True)
    monkeypatch.setattr(
        touch_set_widening,
        "_latest_plan_row",
        lambda _repo, branch: {"plan_id": "P-1", "plan_branch": branch, "ledger_revision": 1},
    )
    monkeypatch.setattr(widened_plan_row_write, "next_plan_revision", revision_on_branches)
    monkeypatch.setattr(touch_set_widening, "_append_ledger_row", lambda _c, _b, _f, row, _m: written.append(row))

    error = touch_set_widening._persist_widened_plan_touch_set(ctx, TouchSet((TouchSetEntry(DECLARED_FILE),)), [])

    assert error is None
    assert branches_read == [(PLAN_BRANCH, EXEC_BRANCH)]
    assert [row["ledger_revision"] for row in written] == [3]


def _amended_then_widened_rows() -> list[dict[str, Any]]:
    plan = {"plan_id": "P-1-a-b", "intent_branch": "I-1-keep/_", "touch_set": [{"path": DECLARED_FILE}]}
    return [
        {**plan, "ev": 10.9425, "p_success": 0.7, "created_at": "2026-12-24T00:00:00Z"},
        {**plan, "ev": 10.59, "p_success": 0.75, "ledger_revision": 2, "created_at": "2026-12-24T03:20:00Z"},
        {
            **plan,
            "ev": 10.9425,
            "p_success": 0.7,
            "ledger_revision": 3,
            "created_at": "2026-12-24T04:49:00Z",
            "correction_recorded_by": CORRECTION_RECORDED_BY,
            "scope_widening": [{"path": SIBLING_COMPANION, "stage": "review"}],
        },
    ]


def test_persist_widened_plan_touch_set_after_an_amendment_carries_its_metrics_without_the_review_marker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    (tmp_path / ".git").mkdir()
    ctx = _context()
    ctx.target_worktree = str(tmp_path)
    written: list[dict[str, Any]] = []
    monkeypatch.setattr(touch_set_widening, "_has_origin_remote", lambda _repo: True)
    monkeypatch.setattr(widened_plan_row_write, "_resolve_branch_ref", lambda _repo, branch: f"refs/heads/{branch}")
    monkeypatch.setattr(widened_plan_row_write, "read_merged_rows_at_ref", lambda *_a: _amended_then_widened_rows())
    monkeypatch.setattr(widened_plan_row_write, "next_plan_revision", lambda *_a: 4)
    monkeypatch.setattr(touch_set_widening, "_append_ledger_row", lambda _c, _b, _f, row, _m: written.append(row))
    widened = TouchSet((TouchSetEntry(DECLARED_FILE), TouchSetEntry(SIBLING_COMPANION)))

    error = touch_set_widening._persist_widened_plan_touch_set(ctx, widened, [])

    assert error is None
    [row] = written
    assert (row["ledger_revision"], row["ev"], row["p_success"]) == (4, 10.59, 0.75)
    assert "correction_recorded_by" not in row
    assert row["scope_widening"] == [{"path": SIBLING_COMPANION, "stage": "review"}]


def test_guard_falls_back_to_replan_when_persisting_widened_plan_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    (tmp_path / ".git").mkdir()
    ctx = _context()
    ctx.target_worktree = str(tmp_path)
    refusals = _stub_guard_writes(monkeypatch)
    monkeypatch.setattr(
        touch_set_widening,
        "readmit_widened_touch_set",
        lambda _ctx, _widened: AdmissionDecision(admitted=True),
    )
    monkeypatch.setattr(touch_set_widening, "_has_origin_remote", lambda _repo: True)
    monkeypatch.setattr(
        touch_set_widening,
        "_latest_plan_row",
        lambda _repo, branch: {"plan_id": "P-1", "plan_branch": branch, "ledger_revision": 1},
    )
    monkeypatch.setattr(
        touch_set_widening,
        "_append_ledger_row",
        lambda *_args, **_kwargs: "push rejected: non-fast-forward",
    )
    base_payload: dict[str, Any] = {"execution_branch": EXEC_BRANCH, "status": "success"}
    summary_row = {"execution_id": "E-1", "test_pass_rate": 1.0}

    result = touch_set_violation_result(ctx, START_TIME, summary_row, [DECLARED_FILE, SIBLING_COMPANION], base_payload)

    assert result is not None
    assert result.status == StageStatus.FAILED
    assert result.payload["replan_requested"] is True
    assert result.payload[TOUCH_SET_VIOLATION] == [SIBLING_COMPANION]
    assert "execution_branch_preserved" not in base_payload
    assert len(refusals) == 1
    assert any("could not persist widened touch set" in line for line in ctx.logs)


def test_guard_preserves_passing_execution_for_files_inside_the_root_scope(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    (tmp_path / ".git").mkdir()
    ctx = _context(root_scope=[DECLARED_FILE, UNRELATED_FILE])
    ctx.target_worktree = str(tmp_path)
    refusals = _stub_guard_writes(monkeypatch)
    monkeypatch.setattr(
        touch_set_guard,
        "_resolve_plan_touch_set",
        lambda _context, _repo_dir, _plan_branch, _head_ref: TouchSet((TouchSetEntry(DECLARED_FILE),)),
    )
    monkeypatch.setattr(
        touch_set_widening,
        "readmit_widened_touch_set",
        lambda _ctx, _widened: AdmissionDecision(admitted=True),
    )
    base_payload: dict[str, Any] = {"execution_branch": EXEC_BRANCH, "status": "success"}
    summary_row = {"execution_id": "E-1", "test_pass_rate": 1.0}

    result = touch_set_violation_result(ctx, START_TIME, summary_row, [UNRELATED_FILE], base_payload)

    assert result is None
    assert refusals == []
    assert base_payload["touch_set_widened"] is True
    assert base_payload["widened_touch_set_paths"] == [UNRELATED_FILE]
    assert base_payload["execution_branch_preserved"] is True
    assert [entry["path"] for entry in ctx.intent_data["scope_expansion"]] == [UNRELATED_FILE]


def test_guard_resolves_effective_touch_set_once(monkeypatch: pytest.MonkeyPatch):
    ctx = _context()
    _stub_guard_writes(monkeypatch)
    monkeypatch.setattr(
        touch_set_widening,
        "readmit_widened_touch_set",
        lambda _ctx, _widened: AdmissionDecision(admitted=True),
    )
    calls = 0
    original = touch_set_guard._resolve_effective_touch_set

    def counting_resolve(context: FlowContext, *, head_ref: str | None = None) -> TouchSet | None:
        nonlocal calls
        calls += 1
        return original(context, head_ref=head_ref)

    monkeypatch.setattr(touch_set_guard, "_resolve_effective_touch_set", counting_resolve)
    base_payload: dict[str, Any] = {"execution_branch": EXEC_BRANCH, "status": "success"}
    summary_row = {"execution_id": "E-1", "test_pass_rate": 1.0}

    result = touch_set_violation_result(ctx, START_TIME, summary_row, [DECLARED_FILE, SIBLING_COMPANION], base_payload)

    assert result is None
    assert calls == 1
