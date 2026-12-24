from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.budgets import MAX_REPLAN_ATTEMPTS
from sandbox_executor.cli.commands._flow_amend import apply_intent_amendment
from sandbox_executor.flow import FlowContext, FlowStage, PipelineEngine, StageResult, StageStatus, pipeline
from sandbox_executor.flow.admission_decision import AdmissionDecision
from sandbox_executor.flow.checkpoint import save_checkpoint
from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.flow.github.merge import MergeResult
from sandbox_executor.flow.stages import touch_set_widening
from sandbox_executor.flow.stages.children import resume_children
from sandbox_executor.flow.stages.plan_scope_guard import _out_of_scope_touch_set_paths
from sandbox_executor.flow.stages.touch_set_guard import TOUCH_SET_VIOLATION

from tests.flow.decomposition_fakes import UNSYNCED_GATE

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
