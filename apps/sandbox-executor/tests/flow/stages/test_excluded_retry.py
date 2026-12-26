from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import execution_notes_format
from sandbox_executor.budgets import (
    ENV_REPLAN_FEEDBACK,
    ENV_REPLAN_FEEDBACK_FILE,
    MAX_REPLAN_ATTEMPTS,
    REPLAN_FEEDBACK_INLINE_MAX_BYTES,
    read_replan_feedback,
)
from sandbox_executor.excluded_paths import EXCLUDED_CHANGE_HEADING
from sandbox_executor.flow import (
    FlowContext,
    FlowStage,
    PipelineEngine,
    StageResult,
    StageStatus,
    pipeline,
    pipeline_replan,
)
from sandbox_executor.flow.stages import execute
from sandbox_executor.flow.stages.excluded_retry_support import _excluded_retry_instruction
from sandbox_executor.flow.stages.execute import ExecuteStage
from sandbox_executor.flow.stages.plan_support import replan_feedback_env
from sandbox_executor.replan_touch_set import violated_files_in_feedback

from tests.executor_fixtures import (
    VALID_NOTES,
    _agent_turns_use_run_cmd,  # noqa: F401  (autouse fixture)
    _workspace_is_mounted,  # noqa: F401  (autouse fixture)
)
from tests.process_helpers import checked_git
from tests.test_executor_run import _NotesTurn, _run_incremental_notes

EXCLUDED = "lib/x.py"
SCOPE_FILE = "src/app.py"
PLAN_BRANCH = "I-1-parent/P-2-a-m/_"
EXEC_BRANCH = "I-1-parent/P-2-a-m/E-3-a-m/_"
WITHOUT_EXCLUDED = f"Do the work without `{EXCLUDED}`"
REVERT = "revert any change to it that is already on the execution branch"
CHILD_READS_FEEDBACK = (
    "from sandbox_executor.budgets import read_replan_feedback; print(read_replan_feedback(consume=True))"
)


def _intent() -> dict[str, Any]:
    return {"slug": "parent", "scope": [SCOPE_FILE], "reserved": [EXCLUDED]}


def _execute_result(*, excluded: bool, **summary: Any) -> StageResult:
    refusal = {"touch_set_widening_excluded": [EXCLUDED], "failure_reason": "touch_set_widening_excluded"}
    return StageResult(
        stage=FlowStage.EXECUTE,
        status=StageStatus.FAILED if excluded else StageStatus.SUCCESS,
        error=f"Execute stage failed: {EXCLUDED} is excluded by the intent" if excluded else None,
        payload={**refusal, **summary} if excluded else {},
    )


def _run_flow(
    monkeypatch: pytest.MonkeyPatch, execute_results: list[StageResult]
) -> tuple[dict[str, StageResult], list[Any], list[str]]:
    context = FlowContext(token_reduce=False, intent_data=_intent(), skip_calibrate=True)
    planner_feedback: list[Any] = []
    executor_feedback: list[str] = []
    results_iter = iter(execute_results)

    def plan(flow_context: FlowContext) -> StageResult:
        planner_feedback.append(flow_context.intent_data.get("replan_feedback"))
        flow_context.plan_branch = f"I-1-parent/P-{len(planner_feedback)}-a-b/_"
        return StageResult(stage=FlowStage.PLAN, status=StageStatus.SUCCESS)

    def run_execute(flow_context: FlowContext) -> StageResult:
        ExecuteStage(flow_context)._dispatch_agent_executor()
        return next(results_iter)

    def capture_dispatch(_context: FlowContext, _role: str, _args: list[str]) -> int:
        executor_feedback.append(read_replan_feedback())
        return 0

    monkeypatch.setattr(execute, "_dispatch_role", capture_dispatch)
    monkeypatch.setattr(
        pipeline, "run_intent_stage", lambda _c: StageResult(stage=FlowStage.INTENT, status=StageStatus.SUCCESS)
    )
    monkeypatch.setattr(pipeline, "run_plan_stage", plan)
    monkeypatch.setattr(pipeline, "run_execute_stage", run_execute)
    monkeypatch.setattr(pipeline, "save_checkpoint", lambda *_args, **_kwargs: "checkpoint.json")
    return PipelineEngine(context).run(), planner_feedback, executor_feedback


def _amended_execution_repo(repo: Path) -> None:
    repo.mkdir()
    checked_git(repo, "init", "-q", "-b", "main")
    for path, text in ((EXCLUDED, "base\n"), (SCOPE_FILE, "base\n")):
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text, encoding="utf-8")
    checked_git(repo, "add", "-A")
    checked_git(repo, "commit", "-q", "-m", "base")
    checked_git(repo, "branch", PLAN_BRANCH)
    checked_git(repo, "checkout", "-q", "-b", EXEC_BRANCH)
    for path in (EXCLUDED, SCOPE_FILE):
        (repo / path).write_text("changed by the earlier run\n", encoding="utf-8")
    checked_git(repo, "commit", "-q", "-am", "earlier run")


def test_the_retry_executor_receives_the_do_the_work_without_instruction(monkeypatch: pytest.MonkeyPatch):
    results, _planner, executor_feedback = _run_flow(
        monkeypatch, [_execute_result(excluded=True), _execute_result(excluded=False)]
    )

    assert results["execute"].status == StageStatus.SUCCESS
    assert len(executor_feedback) == 2
    assert executor_feedback[0] == ""
    assert executor_feedback[1].startswith(EXCLUDED_CHANGE_HEADING)
    assert WITHOUT_EXCLUDED in executor_feedback[1] and REVERT in executor_feedback[1]
    assert "reserved list; excluded by the intent" in executor_feedback[1]
    assert ENV_REPLAN_FEEDBACK not in os.environ and ENV_REPLAN_FEEDBACK_FILE not in os.environ


def test_every_later_retry_still_carries_the_instruction(monkeypatch: pytest.MonkeyPatch):
    excluded = [_execute_result(excluded=True) for _ in range(MAX_REPLAN_ATTEMPTS + 1)]

    results, _planner, executor_feedback = _run_flow(monkeypatch, excluded)

    assert len(executor_feedback) == 1 + MAX_REPLAN_ATTEMPTS
    assert all(WITHOUT_EXCLUDED in feedback for feedback in executor_feedback[1:])
    assert all(feedback.count(WITHOUT_EXCLUDED) == 1 for feedback in executor_feedback[1:])
    assert results["execute"].error == (
        f"Execute stage failed: the execution changed file(s) the intent excludes ({EXCLUDED}) after "
        f"{MAX_REPLAN_ATTEMPTS} re-plan attempts; the flow halts because the intent excludes the changed file(s)."
    )


def test_the_planner_feedback_names_the_file_as_excluded(monkeypatch: pytest.MonkeyPatch):
    _results, planner_feedback, _executor = _run_flow(
        monkeypatch, [_execute_result(excluded=True), _execute_result(excluded=False)]
    )

    feedback = planner_feedback[1]
    assert EXCLUDED in feedback and "excluded by the intent" in feedback
    assert "scope expansion" not in feedback and "added to the scope" not in feedback
    assert violated_files_in_feedback(feedback) == []


def test_a_passing_excluded_execution_is_never_preserved(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        pipeline_replan,
        "try_preserve_passing_widening",
        lambda *_args, **_kwargs: pytest.fail("an excluded change must never be preserved"),
    )

    results, _planner, executor_feedback = _run_flow(
        monkeypatch, [_execute_result(excluded=True, test_pass_rate=1.0), _execute_result(excluded=False)]
    )

    assert "execution_branch_preserved" not in results["execute"].payload
    assert WITHOUT_EXCLUDED in executor_feedback[1]


def test_a_module_budget_refusal_still_runs_one_execution_without_retry(monkeypatch: pytest.MonkeyPatch):
    refusal = StageResult(
        stage=FlowStage.EXECUTE,
        status=StageStatus.FAILED,
        error="Execute stage failed: module budget change refused",
        payload={"failure_reason": "module_budget_change_refused"},
    )

    results, planner_feedback, executor_feedback = _run_flow(monkeypatch, [refusal])

    assert results["execute"] is refusal
    assert planner_feedback == [None] and executor_feedback == [""]


def test_an_amended_root_resume_tells_the_first_executor_to_revert_the_excluded_change(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    repo = tmp_path / "repo"
    _amended_execution_repo(repo)
    context = FlowContext(token_reduce=False, intent_data=_intent(), plan_branch=PLAN_BRANCH, target_worktree=str(repo))
    stage = ExecuteStage(context)
    stage.state.repo_dir, stage.state.continued_branch = str(repo), EXEC_BRANCH
    dispatched: list[str] = []
    monkeypatch.setattr(execute, "_dispatch_role", lambda *_args: dispatched.append(read_replan_feedback()) or 0)

    instruction = _excluded_retry_instruction(context, stage.state)
    stage._dispatch_agent_executor()

    assert instruction.startswith(EXCLUDED_CHANGE_HEADING)
    assert WITHOUT_EXCLUDED in instruction and REVERT in instruction
    assert SCOPE_FILE not in instruction
    assert dispatched == [instruction]


def test_an_unreadable_continued_branch_falls_back_to_the_carried_files(tmp_path: Path):
    context = FlowContext(
        token_reduce=False, intent_data=_intent(), plan_branch=PLAN_BRANCH, target_worktree=str(tmp_path)
    )
    stage = ExecuteStage(context)
    stage.state.repo_dir, stage.state.continued_branch = str(tmp_path), EXEC_BRANCH

    assert _excluded_retry_instruction(context, stage.state) == ""


def test_the_executor_prompt_carries_the_excluded_files_instruction(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
):
    instruction = f"{EXCLUDED_CHANGE_HEADING}\n\n- {WITHOUT_EXCLUDED}, and {REVERT} with a new commit."
    monkeypatch.setattr(execution_notes_format, "_prettier_failure", lambda *_args: None)

    run = _run_incremental_notes(
        monkeypatch, capsys, tmp_path, [_NotesTurn(VALID_NOTES)], env={ENV_REPLAN_FEEDBACK: instruction}
    )

    assert instruction in run["prompts"][0]


def test_the_executor_prompt_still_drops_feedback_without_a_known_heading(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
):
    feedback = "## Planner notes\n\nRe-plan the work."
    monkeypatch.setattr(execution_notes_format, "_prettier_failure", lambda *_args: None)

    run = _run_incremental_notes(
        monkeypatch, capsys, tmp_path, [_NotesTurn(VALID_NOTES)], env={ENV_REPLAN_FEEDBACK: feedback}
    )

    assert "Re-plan the work." not in run["prompts"][0]


@pytest.mark.parametrize("padding", [0, REPLAN_FEEDBACK_INLINE_MAX_BYTES], ids=["inline", "file"])
def test_executor_child_process_reads_excluded_instruction_from_env(padding: int):
    instruction = f"{EXCLUDED_CHANGE_HEADING}\n\n- {WITHOUT_EXCLUDED}, and {REVERT}.\n{'x' * padding}"

    with replan_feedback_env(instruction):
        child = subprocess.run([sys.executable, "-c", CHILD_READS_FEEDBACK], capture_output=True, text=True, check=True)

    assert child.stdout.strip() == instruction.strip()
    assert ENV_REPLAN_FEEDBACK not in os.environ and ENV_REPLAN_FEEDBACK_FILE not in os.environ
