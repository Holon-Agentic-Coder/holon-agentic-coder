from __future__ import annotations

import argparse
import json
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.budgets import MAX_REPLAN_ATTEMPTS
from sandbox_executor.cli.commands._flow_amend import apply_intent_amendment
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow import (
    FlowContext,
    FlowStage,
    PipelineEngine,
    StageResult,
    StageStatus,
    pipeline,
    run_execute_stage,
    run_plan_stage,
)
from sandbox_executor.flow.admission_decision import AdmissionDecision
from sandbox_executor.flow.checkpoint import load_checkpoint, save_checkpoint
from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.flow.github.merge import MergeResult
from sandbox_executor.flow.stages import plan_amend_refusal, touch_set_widening
from sandbox_executor.flow.stages.children import resume_children
from sandbox_executor.flow.stages.plan_amend import AMENDMENT_IN_PLACE_KEY
from sandbox_executor.flow.stages.plan_scope_guard import _out_of_scope_touch_set_paths
from sandbox_executor.flow.stages.touch_set_guard import TOUCH_SET_VIOLATION

from tests.flow.decomposition_fakes import UNSYNCED_GATE
from tests.flow.stages.test_plan_amend import LATER_SECOND, AmendedFlow
from tests.flow.test_amended_resume_cases import (
    AMENDED_CRITERIA,
    AMENDED_GOAL,
    _amend,
    _checkpoint_path,
    _declare_codemod,
    _refusal_of,
    _unpublish_plan_branch,
    _write_checkpoint,
    _written_since,
    executed,
)

__all__ = ["executed"]

CHILD_SLUG = "child"
PARENT_SLUG = "parent"
OLD_FORM_CHILD = "I-1-parent--1-child/_"
NEW_FORM_CHILD = "I-1-parent/P-2-a-m/P-3-a-m/_"
PLAN_BRANCH = "I-1-parent/P-2-a-m/_"
EXEC_BRANCH = "I-1-parent/P-2-a-m/E-3-a-m/_"
CHILD_FILE = "apps/child.py"
TEST_FILE = "tests/test_child.py"
ENGINE_EXPANSION = {"path": TEST_FILE, "reason": "execution changed the file", "stage": "execute"}
REPLAN_PLAN = f"# Plan\n\n## Touch Set\n\n- `{CHILD_FILE}`\n- `{TEST_FILE}`\n\n---\n"


def _halted_child(worktree: str, child_branch: str) -> FlowContext:
    context = FlowContext(
        target_worktree=worktree,
        intent_data={
            "slug": CHILD_SLUG,
            "goal": "Do the child",
            "scope": [CHILD_FILE],
            "scope_expansion": [ENGINE_EXPANSION],
            "target_branch": "main",
        },
        intent_branch=child_branch,
        plan_branch=PLAN_BRANCH,
        execution_branch=EXEC_BRANCH,
        replan_attempts=MAX_REPLAN_ATTEMPTS,
        skip_calibrate=True,
        token_reduce=False,
    )
    context.stage_results[FlowStage.INTENT.value] = StageResult(stage=FlowStage.INTENT, status=StageStatus.SUCCESS)
    context.stage_results[FlowStage.PLAN.value] = StageResult(stage=FlowStage.PLAN, status=StageStatus.SUCCESS)
    context.stage_results[FlowStage.EXECUTE.value] = _violation_result(pass_rate=0.5)
    return context


def _violation_result(*, pass_rate: float) -> StageResult:
    return StageResult(
        stage=FlowStage.EXECUTE,
        status=StageStatus.FAILED,
        error="Execute stage failed: outside the touch set",
        payload={
            "execution_branch": EXEC_BRANCH,
            TOUCH_SET_VIOLATION: [TEST_FILE],
            "replan_requested": True,
            "test_pass_rate": pass_rate,
        },
    )


def _amend_the_root_scope(worktree: str, intent_file: Path) -> FlowContext:
    root = FlowContext(
        target_worktree=worktree,
        intent_data={"slug": PARENT_SLUG, "goal": "Run the children", "scope": [CHILD_FILE], "target_branch": "main"},
        token_reduce=False,
        skip_calibrate=True,
    )
    root.intent_branch = "I-1-parent/_"
    intent_file.write_text(
        json.dumps(
            {"slug": PARENT_SLUG, "goal": "Run the children", "scope": [CHILD_FILE, TEST_FILE], "target_branch": "main"}
        ),
        encoding="utf-8",
    )
    args = argparse.Namespace(intent_file=str(intent_file), amend_intent=True, dry_run=True, from_stage=None)
    apply_intent_amendment(args, root, str(Path(worktree) / "root-checkpoint.json"))
    return root


def _resume_payload(child_branch: str) -> dict[str, Any]:
    return {
        "decomposed": True,
        "plan_branch": PLAN_BRANCH,
        "sub_intents": [{"slug": CHILD_SLUG, "goal": "Do the child"}],
        "children_progress": [{"index": 1, "slug": CHILD_SLUG, "intent_branch": child_branch, "status": "failed"}],
    }


def _approved_review() -> StageResult:
    return StageResult(
        stage=FlowStage.REVIEW,
        status=StageStatus.APPROVED,
        payload={
            "consensus": {"approved": True, "score": 1.0, "iterations": 1, "status": "approved"},
            "pr": {"attempted": True, "success": True, "action": "create", "pr_number": 7},
        },
    )


@pytest.mark.parametrize("child_branch", [NEW_FORM_CHILD, OLD_FORM_CHILD], ids=["new-form", "old-form"])
def test_an_amended_resume_recovers_a_sub_intent_halted_on_out_of_touch_set_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, child_branch: str
) -> None:
    worktree = str(tmp_path)
    halted = _halted_child(worktree, child_branch)
    save_checkpoint(halted, str(get_default_checkpoint_path(worktree, child_branch.removesuffix("/_"))))
    root = _amend_the_root_scope(worktree, tmp_path / "intent.json")
    assert root.intent_amended is True

    observed: dict[str, Any] = {}
    execute_calls: list[int] = []

    def fake_plan(context: FlowContext) -> StageResult:
        observed["plan_scope_expansion"] = list(context.intent_data.get("scope_expansion") or [])
        observed["plan_touch_set_lists_the_expanded_file"] = (
            _out_of_scope_touch_set_paths(context.intent_data, REPLAN_PLAN) == []
        )
        context.plan_branch = PLAN_BRANCH
        return StageResult(stage=FlowStage.PLAN, status=StageStatus.SUCCESS)

    def fake_execute(context: FlowContext, **_kwargs: Any) -> StageResult:
        execute_calls.append(1)
        # why: the violation mirrors the pre-amendment plan touch set the ledger would resolve in production.
        return _violation_result(pass_rate=0.5 if len(execute_calls) == 1 else 1.0)

    def run_child(child: FlowContext, from_stage: FlowStage | None) -> dict[str, StageResult]:
        observed["from_stage"] = from_stage
        observed["replan_attempts"] = child.replan_attempts
        observed["root_scope"] = list(child.intent_data.get("root_scope") or [])
        observed["carried_scope_expansion"] = list(child.intent_data.get("scope_expansion") or [])
        return PipelineEngine(child, from_stage=from_stage).run()

    stages = "sandbox_executor.flow.stages.children"
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(pipeline, "run_plan_stage", fake_plan)
        mp.setattr(pipeline, "run_execute_stage", fake_execute)
        mp.setattr(pipeline, "run_review_stage", lambda _context: _approved_review())
        mp.setattr("sandbox_executor.flow.pipeline_replan.at_turn_boundary", lambda *_args: None)
        mp.setattr(
            touch_set_widening, "readmit_widened_touch_set", lambda _context, _widened: AdmissionDecision(admitted=True)
        )
        mp.setattr(f"{stages}.reconcile_with_origin", lambda *_args, **_kwargs: [])
        mp.setattr(f"{stages}._fetch_refspecs_error", lambda *_args, **_kwargs: None)
        mp.setattr(f"{stages}.check_child_plan_base_ci", lambda *_args, **_kwargs: None)
        mp.setattr(f"{stages}.save_checkpoint", lambda *_args, **_kwargs: None)
        mp.setattr(f"{stages}._sync_and_retest_child", lambda *_args, **_kwargs: UNSYNCED_GATE)
        mp.setattr(f"{stages}.merge_child_pr", lambda *_args, **_kwargs: MergeResult(True, "m1"))

        mp.setattr(
            f"{stages}.integrate_children",
            lambda context, _start_time, payload: StageResult(
                stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS, payload=payload
            ),
        )

        error = resume_children(
            root,
            StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED, payload=_resume_payload(child_branch)),
            run_child=run_child,
        )

    assert error is not None and error.status == StageStatus.SUCCESS
    assert observed["from_stage"] == FlowStage.EXECUTE
    assert observed["replan_attempts"] == 0
    assert observed["root_scope"] == [CHILD_FILE, TEST_FILE]
    assert observed["carried_scope_expansion"] == [ENGINE_EXPANSION]
    assert observed["plan_scope_expansion"] == [ENGINE_EXPANSION]
    assert observed["plan_touch_set_lists_the_expanded_file"] is True
    assert len(execute_calls) == 2
    assert any("widened touch set by 1 file(s)" in line and "re-admitted" in line for line in root.logs), root.logs
    summaries = root.stage_results["execute"].payload["children"]
    assert summaries[0]["merged"] is True
    assert summaries[0]["slug"] == CHILD_SLUG


def test_case_c_parent_goal_amendment_of_a_split_plan_keeps_the_resume_stage(executed: AmendedFlow) -> None:
    progress = [{"index": 1, "slug": "child", "intent_branch": f"{executed.plan_branch.removesuffix('/_')}/P-9-a-m/_"}]
    payload = {"decomposed": True, "children_progress": progress, "plan_branch": executed.plan_branch}
    executed.context.stage_results[FlowStage.EXECUTE.value] = StageResult(
        FlowStage.EXECUTE, StageStatus.FAILED, payload=payload
    )
    _write_checkpoint(executed)

    context = _amend(executed, goal=AMENDED_GOAL)

    assert context.stage_results[FlowStage.EXECUTE.value].payload["parent_amendment"]["goal"] == AMENDED_GOAL
    assert AMENDMENT_IN_PLACE_KEY not in context.intent_data
    saved = load_checkpoint(str(_checkpoint_path(executed))).context
    assert saved.stage_results[FlowStage.EXECUTE.value].payload["parent_amendment"]["goal"] == AMENDED_GOAL


def test_case_c_child_acceptance_amendment_refused_names_field(executed: AmendedFlow) -> None:
    executed.context.intent_data["parent_intent_id"] = "I-1-parent"
    _write_checkpoint(executed)

    message = _refusal_of(executed, acceptance_criteria=AMENDED_CRITERIA)

    assert "field(s) acceptance_criteria of the sub-intent flow" in message


def test_case_d_failed_probe_refused_names_probe(executed: AmendedFlow, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_checkpoint(executed)
    probed_ref = f"refs/remotes/origin/{executed.plan_branch}^{{commit}}"
    real_run_git = plan_amend_refusal.run_git

    def failing_probe(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[:2] == ["rev-parse", "--verify"] and argv[-1] == probed_ref:
            return subprocess.CompletedProcess(["git", *argv], 128, "", "fatal: bad object")
        return real_run_git(argv, **kwargs)

    monkeypatch.setattr(plan_amend_refusal, "run_git", failing_probe)

    message = _refusal_of(executed, goal=AMENDED_GOAL)

    assert f"git rev-parse --verify --quiet {probed_ref}" in message
    assert "exit code 128" in message


@dataclass(frozen=True)
class _DryRunCase:
    prepare: Callable[[AmendedFlow, pytest.MonkeyPatch], None]
    changes: dict[str, Any]
    expected: tuple[str, ...]
    replan_feedback: str = ""
    codemod_gate: str = ""


def _become_sub_intent(flow: AmendedFlow, _monkeypatch: pytest.MonkeyPatch) -> None:
    flow.context.intent_data["parent_intent_id"] = "I-1-parent"


def _record_missing_plan_branch(flow: AmendedFlow, _monkeypatch: pytest.MonkeyPatch) -> None:
    flow.context.plan_branch = f"{flow.intent_prefix}/P-1797000000-CLA-CO5.5/_"


def _forget_plan_branch(flow: AmendedFlow, _monkeypatch: pytest.MonkeyPatch) -> None:
    flow.context.plan_branch = None


def _leave_flow_as_is(_flow: AmendedFlow, _monkeypatch: pytest.MonkeyPatch) -> None:
    return None


_CONTINUED = ("plan:existing", "execution:existing")
_DRY_RUN_CASES = {
    "A": _DryRunCase(_leave_flow_as_is, {"goal": AMENDED_GOAL}, _CONTINUED, replan_feedback="Write a smaller plan."),
    "B": _DryRunCase(_leave_flow_as_is, {"goal": AMENDED_GOAL}, _CONTINUED, codemod_gate="true"),
    "C": _DryRunCase(_become_sub_intent, {"acceptance_criteria": AMENDED_CRITERIA}, ("refused", "sub-intent flow")),
    "D": _DryRunCase(_unpublish_plan_branch, {"goal": AMENDED_GOAL}, ("refused", "exists only locally")),
    "F": _DryRunCase(_record_missing_plan_branch, {"goal": AMENDED_GOAL}, ("refused", "neither on origin nor locally")),
    "no_record_goal": _DryRunCase(_forget_plan_branch, {"goal": AMENDED_GOAL}, ("plan:new", "execution:new")),
    "no_record_scope": _DryRunCase(
        _leave_flow_as_is, {"scope": ["src/app.py", "src/extra.py"]}, ("plan:existing", "execution:new")
    ),
}


def _decision(kind: str, branch: Any, existing: set[str]) -> str:
    return f"{kind}:existing" if branch in existing else f"{kind}:new"


def _resume_outcome(flow: AmendedFlow, case: _DryRunCase, dry_run: bool) -> tuple[str, ...]:
    plans, executions = flow.plan_branches(flow.origin), flow.execution_branches(flow.origin)
    try:
        context = _amend(flow, dry_run=dry_run, **case.changes)
    except CliRefusal as refusal:
        return ("refused", refusal.message)
    context.dry_run = dry_run
    if case.replan_feedback:
        context.intent_data["replan_feedback"] = case.replan_feedback
    plan = run_plan_stage(context)
    context.intent_data.pop("replan_feedback", None)
    assert plan.status == StageStatus.SUCCESS, plan.error
    execute = run_execute_stage(context)
    assert execute.status == StageStatus.SUCCESS, execute.error
    return (
        _decision("plan", plan.payload.get("plan_branch"), plans),
        _decision("execution", execute.payload.get("execution_branch"), executions),
    )


@pytest.mark.parametrize("name", list(_DRY_RUN_CASES))
def test_dry_run_writes_nothing(executed: AmendedFlow, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setattr(
        "sandbox_executor.flow.github.merge.gh_runner",
        lambda *_a, **_kw: lambda args, _cwd: subprocess.CompletedProcess(["gh", *args], 0, "[]", ""),
    )
    case = _DRY_RUN_CASES[name]
    case.prepare(executed, monkeypatch)
    if case.codemod_gate:
        _declare_codemod(executed, monkeypatch, case.codemod_gate)
    # why: branches are named after the second, so a fresh name must never collide with the fixture's branches
    executed.agents.clock_offset = 60
    for module in ("plan_amend", "execute_amend"):
        monkeypatch.setattr(f"sandbox_executor.flow.stages.{module}.time", SimpleNamespace(time=lambda: LATER_SECOND))
    written_before = _write_checkpoint(executed)

    dry = _resume_outcome(executed, case, dry_run=True)

    assert _written_since(written_before, executed) == []
    real = _resume_outcome(executed, case, dry_run=False)
    assert dry == real
    assert dry[0] == case.expected[0]
    assert case.expected[1] in dry[1]
