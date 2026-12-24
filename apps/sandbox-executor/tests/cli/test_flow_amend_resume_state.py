from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext, FlowStage
from sandbox_executor.flow.checkpoint import load_checkpoint
from sandbox_executor.flow.review.loop import _review_window

from tests.cli.test_flow_amend_intent import (
    _AMENDED_GOAL,
    _INTENT_BRANCH,
    _checkpoint_intent,
    _run_flow,
    _stub_pipeline,
    _user_fields,
    _write_json,
)
from tests.process_helpers import assert_log_lines, checked_git

_RECORDED_PLAN = "I-1797263586-amend-resume/P-1797263600-CLA-CO5.5/_"
_RECORDED_EXECUTION = "I-1797263586-amend-resume/P-1797263600-CLA-CO5.5/E-1797000000-CLA-CO5.5/_"
_SPENT_ITERATIONS = 25
_BUDGET_RESET_LOG = f"reset the Stage 4 review iteration budget to {_SPENT_ITERATIONS} iteration(s)"


@pytest.fixture
def resume_workspace(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[dict[str, object]]:
    monkeypatch.setenv("HOLON_AGENT", "antigravity-agent")
    monkeypatch.setenv("HOLON_MODEL", "gemini-3.8-flash-medium")
    worktree = tmp_path / "worktree"
    subprocess.run(["git", "init", "-q", "-b", "feature-x", str(worktree)], check=True, capture_output=True)
    rows: list[dict[str, object]] = []
    monkeypatch.setattr(
        "sandbox_executor.cli.commands._flow_amend.record_amendment_row", lambda context, row: rows.append(dict(row))
    )
    return rows


def _spent_review_context(tmp_path: Path, execution_branch: str | None) -> FlowContext:
    context = FlowContext(target_worktree=str(tmp_path / "worktree"), intent_data=_checkpoint_intent())
    context.intent_branch = _INTENT_BRANCH
    context.execution_branch = execution_branch
    context.max_review_iterations = _SPENT_ITERATIONS
    context.review_iterations_done = _SPENT_ITERATIONS
    context.review_state = {"accounting": {"generation": 2}}
    return context


def _spent_review_checkpoint(tmp_path: Path, execution_branch: str | None = _RECORDED_EXECUTION) -> str:
    context = _spent_review_context(tmp_path, execution_branch)
    return _write_json(tmp_path / "checkpoint.json", {"context": context.to_dict(), "current_stage": "review"})


def _resume(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, intent: dict[str, object], *flags: str) -> Any:
    checkpoint_path = _spent_review_checkpoint(tmp_path)
    intent_file = _write_json(tmp_path / "intent.json", intent)
    captured: list[dict[str, object]] = []
    _stub_pipeline(monkeypatch, captured)
    code = _run_flow(monkeypatch, ["holon", "flow", intent_file, "--checkpoint", checkpoint_path, *flags])
    assert code == 0
    assert len(captured) == 1
    return captured[0]["context"]


def _amended_intent() -> dict[str, object]:
    return {**_user_fields(), "goal": _AMENDED_GOAL}


@pytest.mark.usefixtures("resume_workspace")
def test_amended_resume_restarts_review_budget_and_records_superseded_execution(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _resume(monkeypatch, tmp_path, _amended_intent(), "--amend-intent")

    saved = load_checkpoint(str(tmp_path / "checkpoint.json")).context
    assert saved.review_iterations_done == 0
    assert saved.review_state["accounting"]["generation"] == 3
    assert saved.amendment_superseded_execution == _RECORDED_EXECUTION
    assert_log_lines(saved.logs, _BUDGET_RESET_LOG)


@pytest.mark.usefixtures("resume_workspace")
def test_amendment_applied_in_place_saves_planning_as_the_resume_stage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    worktree = tmp_path / "worktree"
    identity = ("-c", "user.name=Flow Test", "-c", "user.email=flow@example.invalid")
    checked_git(worktree, *identity, "commit", "-q", "--allow-empty", "-m", "plan")
    checked_git(worktree, "update-ref", f"refs/remotes/origin/{_RECORDED_PLAN}", "HEAD")
    context = _spent_review_context(tmp_path, _RECORDED_EXECUTION)
    context.plan_branch = _RECORDED_PLAN
    checkpoint_path = _write_json(
        tmp_path / "checkpoint.json", {"context": context.to_dict(), "current_stage": "review"}
    )
    intent_file = _write_json(tmp_path / "intent.json", _amended_intent())
    _stub_pipeline(monkeypatch, [])

    code = _run_flow(monkeypatch, ["holon", "flow", intent_file, "--checkpoint", checkpoint_path, "--amend-intent"])

    assert code == 0
    saved = load_checkpoint(checkpoint_path)
    assert saved.current_stage is FlowStage.PLAN
    assert saved.context.intent_data["amendment_in_place"]["plan_branch"] == _RECORDED_PLAN


@pytest.mark.usefixtures("resume_workspace")
def test_amended_dry_run_restarts_review_budget_in_memory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    context = _resume(monkeypatch, tmp_path, _amended_intent(), "--amend-intent", "--dry-run")

    assert context.review_iterations_done == 0
    assert context.review_state["accounting"]["generation"] == 3
    assert context.amendment_superseded_execution == _RECORDED_EXECUTION
    assert_log_lines(context.logs, _BUDGET_RESET_LOG)


@pytest.mark.usefixtures("resume_workspace")
def test_amended_resume_without_recorded_execution_leaves_no_superseded_branch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    checkpoint_path = _spent_review_checkpoint(tmp_path, execution_branch=None)
    intent_file = _write_json(tmp_path / "intent.json", _amended_intent())
    _stub_pipeline(monkeypatch, [])

    code = _run_flow(monkeypatch, ["holon", "flow", intent_file, "--checkpoint", checkpoint_path, "--amend-intent"])

    assert code == 0
    saved = load_checkpoint(checkpoint_path).context
    assert saved.amendment_superseded_execution is None
    assert saved.review_iterations_done == 0


@pytest.mark.usefixtures("resume_workspace")
@pytest.mark.parametrize(
    ("intent", "flags"),
    [
        pytest.param(_checkpoint_intent(), ("--amend-intent",), id="identical-intent-file"),
        pytest.param(_amended_intent(), (), id="plain-resume"),
    ],
)
def test_unamended_resume_keeps_counting_review_iterations(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, intent: dict[str, object], flags: tuple[str, ...]
) -> None:
    context = _resume(monkeypatch, tmp_path, intent, *flags)

    assert context.review_iterations_done == _SPENT_ITERATIONS
    assert context.amendment_superseded_execution is None
    assert context.review_state["accounting"]["generation"] == 2
    assert_log_lines(context.logs, absent=(_BUDGET_RESET_LOG,))


@pytest.mark.usefixtures("resume_workspace")
def test_amended_resume_marks_the_context_as_amended_without_checkpointing_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    checkpoint_path = _spent_review_checkpoint(tmp_path)
    intent_file = _write_json(tmp_path / "intent.json", _amended_intent())
    captured: list[dict[str, object]] = []
    _stub_pipeline(monkeypatch, captured)

    code = _run_flow(monkeypatch, ["holon", "flow", intent_file, "--checkpoint", checkpoint_path, "--amend-intent"])

    assert code == 0
    assert captured[0]["context"].intent_amended is True
    assert "intent_amended" not in load_checkpoint(checkpoint_path).context.to_dict()


@pytest.mark.usefixtures("resume_workspace")
def test_amended_dry_run_marks_the_context_as_amended(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    context = _resume(monkeypatch, tmp_path, _amended_intent(), "--amend-intent", "--dry-run")

    assert context.intent_amended is True


@pytest.mark.usefixtures("resume_workspace")
def test_unamended_resume_leaves_the_amendment_flag_unset(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    context = _resume(monkeypatch, tmp_path, _checkpoint_intent())

    assert context.intent_amended is False


@pytest.mark.usefixtures("resume_workspace")
def test_a_refused_amendment_leaves_the_amendment_flag_unset(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    checkpoint_path = _spent_review_checkpoint(tmp_path)
    intent_file = _write_json(tmp_path / "intent.json", {**_user_fields(), "title": "Amended title"})
    captured: list[dict[str, object]] = []
    _stub_pipeline(monkeypatch, captured)

    code = _run_flow(monkeypatch, ["holon", "flow", intent_file, "--checkpoint", checkpoint_path])

    assert code == 1
    assert captured == []


@pytest.mark.usefixtures("resume_workspace")
def test_max_review_iterations_on_resume_raises_the_remaining_review_budget(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    context = _resume(monkeypatch, tmp_path, _checkpoint_intent(), "--max-review-iterations", "40")

    assert context.max_review_iterations == 40
    assert _review_window(context) == (26, 15)
