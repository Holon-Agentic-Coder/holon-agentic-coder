from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sandbox_executor.cli.commands._flow_amend import apply_intent_amendment
from sandbox_executor.flow import FlowContext, FlowStage, PipelineEngine, StageResult, StageStatus
from sandbox_executor.flow.checkpoint import load_checkpoint, save_checkpoint
from sandbox_executor.flow.stages.plan_amend import recorded_in_place_amendment
from sandbox_executor.intent_assumption_rules import default_assumptions_fields

from tests.flow.stage_templates import StageStart
from tests.process_helpers import checked_git

_SLUG = "dry-run-keeps-checkpoint"
_INTENT_BRANCH = "I-1-dry-run-keeps-checkpoint/_"
_PLAN_BRANCH = "I-1-dry-run-keeps-checkpoint/P-2-plan/_"
_EXECUTION_BRANCH = "I-1-dry-run-keeps-checkpoint/P-2-plan/E-3-exec/_"
_AMENDED_GOAL = "An amended goal the checkpoint must keep for the amended resume to record."


def _checkpoint_intent_fields() -> dict[str, Any]:
    return {**default_assumptions_fields(), "slug": _SLUG, "goal": "A dry run must keep the checkpoint untouched."}


def _checkpoint_context(tmp_path: Path) -> FlowContext:
    context = FlowContext(
        target_worktree=str(tmp_path),
        intent_data=_checkpoint_intent_fields(),
        agent="claude-agent",
        model="claude-opus-5-5",
        dry_run=True,
    )
    context.intent_branch = _INTENT_BRANCH
    context.plan_branch = _PLAN_BRANCH
    context.execution_branch = _EXECUTION_BRANCH
    context.stage_results["intent"] = StageResult(stage=FlowStage.INTENT, status=StageStatus.SUCCESS)
    context.stage_results["plan"] = StageResult(stage=FlowStage.PLAN, status=StageStatus.SUCCESS)
    return context


def _fake_stage_runner(stage: FlowStage, status: StageStatus):
    return lambda *_args, **_kwargs: StageResult(stage=stage, status=status)


def _run_engine_from_execute(
    tmp_path: Path,
    monkeypatch: Any,
    *,
    dry_run: bool,
    checkpoint_path: str,
) -> dict[str, StageResult]:
    context = _checkpoint_context(tmp_path)
    context.dry_run = dry_run
    monkeypatch.setattr(
        "sandbox_executor.flow.pipeline.run_execute_stage", _fake_stage_runner(FlowStage.EXECUTE, StageStatus.SUCCESS)
    )
    # why: a SUCCESS review would dispatch the real calibrate stage over the non-git tmp_path
    monkeypatch.setattr(
        "sandbox_executor.flow.pipeline.run_review_stage",
        _fake_stage_runner(FlowStage.REVIEW, StageStatus.HALTED_FOR_HUMAN),
    )
    engine = PipelineEngine(context, from_stage=FlowStage.EXECUTE, checkpoint_path=checkpoint_path)
    return engine.run()


def test_a_dry_run_resume_leaves_the_checkpoint_byte_identical(tmp_path, monkeypatch):
    checkpoint_path = str(tmp_path / "checkpoint.json")
    save_checkpoint(_checkpoint_context(tmp_path), checkpoint_path)
    before = Path(checkpoint_path).read_bytes()

    _run_engine_from_execute(tmp_path, monkeypatch, dry_run=True, checkpoint_path=checkpoint_path)

    assert Path(checkpoint_path).read_bytes() == before


def test_a_dry_run_without_a_checkpoint_file_still_saves_one(tmp_path, monkeypatch):
    checkpoint_path = str(tmp_path / "checkpoint.json")

    results = _run_engine_from_execute(tmp_path, monkeypatch, dry_run=True, checkpoint_path=checkpoint_path)

    assert Path(checkpoint_path).exists()
    assert results["execute"].status == StageStatus.SUCCESS


def test_a_real_run_still_overwrites_the_checkpoint(tmp_path, monkeypatch):
    checkpoint_path = str(tmp_path / "checkpoint.json")
    save_checkpoint(_checkpoint_context(tmp_path), checkpoint_path)
    before = Path(checkpoint_path).read_bytes()

    _run_engine_from_execute(
        tmp_path,
        monkeypatch,
        dry_run=False,
        checkpoint_path=checkpoint_path,
    )

    assert Path(checkpoint_path).read_bytes() != before


def _publish_plan_branch(worktree: Path) -> None:
    origin = worktree.parent / f"{worktree.name}-origin.git"
    checked_git(worktree.parent, "init", "-q", "--bare", str(origin))
    checked_git(worktree, "init", "-q")
    checked_git(worktree, "commit", "-q", "--allow-empty", "-m", "plan")
    checked_git(worktree, "branch", _PLAN_BRANCH)
    checked_git(worktree, "remote", "add", "origin", str(origin))
    checked_git(worktree, "push", "-q", "origin", _PLAN_BRANCH)


def test_a_dry_run_followed_by_an_amended_resume_still_records_the_amendment(tmp_path, monkeypatch):
    checkpoint_path = str(tmp_path / "checkpoint.json")
    save_checkpoint(_checkpoint_context(tmp_path), checkpoint_path)

    _run_engine_from_execute(tmp_path, monkeypatch, dry_run=True, checkpoint_path=checkpoint_path)

    loaded = load_checkpoint(checkpoint_path)
    _publish_plan_branch(tmp_path)
    intent_file = tmp_path / "intent.json"
    intent_file.write_text(json.dumps({**_checkpoint_intent_fields(), "goal": _AMENDED_GOAL}), encoding="utf-8")
    args = argparse.Namespace(
        intent_file=str(intent_file),
        amend_intent=True,
        dry_run=False,
        checkpoint=checkpoint_path,
        from_stage=loaded.current_stage.value,
    )
    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "sandbox_executor.cli.commands._flow_amend.record_amendment_row", lambda context, row: rows.append(dict(row))
    )

    apply_intent_amendment(args, loaded.context, checkpoint_path)

    assert len(rows) == 1
    assert rows[0]["status"] == "amended"
    assert rows[0]["goal"] == _AMENDED_GOAL


def test_a_dry_run_amended_resume_decides_in_place_and_keeps_the_checkpoint_bytes(
    stage_start: Callable[..., StageStart], tmp_path: Path
) -> None:
    executed = stage_start("execute").ctx
    checkpoint_path = str(tmp_path / "checkpoint.json")
    save_checkpoint(executed, checkpoint_path)
    before = Path(checkpoint_path).read_bytes()
    loaded = load_checkpoint(checkpoint_path)
    intent_file = tmp_path / "intent.json"
    user_fields = {key: value for key, value in executed.intent_data.items() if key != "branch"}
    intent_file.write_text(json.dumps({**user_fields, "goal": _AMENDED_GOAL}), encoding="utf-8")
    args = argparse.Namespace(intent_file=str(intent_file), amend_intent=True, dry_run=True, from_stage=None)

    apply_intent_amendment(args, loaded.context, checkpoint_path)

    decided = recorded_in_place_amendment(loaded.context.intent_data)
    assert decided is not None
    assert (decided.amended_fields, decided.plan_branch, decided.plan_revision) == (("goal",), executed.plan_branch, 1)
    assert decided.execution_branch == executed.execution_branch
    assert args.from_stage == FlowStage.PLAN.value
    assert Path(checkpoint_path).read_bytes() == before
