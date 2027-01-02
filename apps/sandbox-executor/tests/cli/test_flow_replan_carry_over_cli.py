from __future__ import annotations

import functools
import json
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.cli import main
from sandbox_executor.flow import FlowContext, FlowStage, PipelineEngine, StageResult, StageStatus, admission
from sandbox_executor.flow.admission import check_admission as REAL_CHECK
from sandbox_executor.flow.checkpoint import load_checkpoint, save_checkpoint
from sandbox_executor.intent_assumption_rules import default_assumptions_fields
from sandbox_executor.intent_refresh import SELF_EXPLAINING_SENTENCE

from tests.flow.helpers import (
    FakeGh,
    _git,
    build_flow_repos,
    no_worktrees,
    stage4_halts_at_consensus,
)
from tests.flow.test_replan_carry_over import CarryOverRoleAgents, _is_ancestor


@pytest.fixture
def fake_gh(monkeypatch: pytest.MonkeyPatch) -> FakeGh:
    gh = FakeGh([], {})
    monkeypatch.setattr(admission, "check_admission", functools.partial(REAL_CHECK, run_gh=gh, run_git=no_worktrees))
    return gh


def _intent_file(tmp_path: Path, slug: str) -> Path:
    data = {
        **default_assumptions_fields(),
        "slug": slug,
        "goal": f"Update app safely. {SELF_EXPLAINING_SENTENCE}",
        "scope": ["src/app.py"],
        "target_branch": "main",
        "labels": ["flow"],
    }
    path = tmp_path / f"{slug}.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_cli_resume_after_stop_during_new_planning_carries_commits_once(
    tmp_path: Path, fake_gh: FakeGh, monkeypatch: pytest.MonkeyPatch
):
    build_flow_repos(tmp_path)
    host, origin = tmp_path / "host", tmp_path / "origin.git"
    intent_path = _intent_file(tmp_path, "cli-carry-over")
    checkpoint_path = tmp_path / "checkpoint.json"
    agents = CarryOverRoleAgents(
        tmp_path,
        origin,
        plan_touch_sets=[["src/app.py"], ["src/app.py", "lib/extra.py"]],
        second_changes_code=False,
    )
    fail_second_plan = {"active": True}
    original_plan = agents._plan

    def flaky_plan(work: Path, args: list[str], kwargs: dict[str, Any]) -> int:
        if agents.planner_calls == 1 and fail_second_plan["active"]:
            fail_second_plan["active"] = False
            return 1
        return original_plan(work, args, kwargs)

    agents._plan = flaky_plan  # type: ignore[method-assign]

    intent_data = json.loads(intent_path.read_text(encoding="utf-8"))
    ctx = FlowContext(
        target_worktree=str(host),
        intent_data=intent_data,
        agent="claude-agent",
        model="claude-opus-5-5",
        dispatcher=agents,
        skip_calibrate=True,
        token_reduce=False,
        checkpoint_path=str(checkpoint_path),
    )
    first_results = PipelineEngine(ctx, checkpoint_path=str(checkpoint_path)).run()
    assert first_results["plan"].status == StageStatus.FAILED
    assert agents.first_exec_branch is not None
    saved = load_checkpoint(str(checkpoint_path))
    assert saved.context.replan_carry_over_execution == agents.first_exec_branch

    monkeypatch.setattr(
        "sandbox_executor.launcher.role_dispatch.dispatch_role_agent",
        lambda role, *a, **kw: agents(role, *a, **kw),
    )

    with stage4_halts_at_consensus(), pytest.raises(SystemExit) as exc:
        main(
            [
                "flow",
                str(intent_path),
                "--checkpoint",
                str(checkpoint_path),
                "--agent",
                "claude-agent",
                "--model",
                "claude-opus-5-5",
                "--skip-calibrate",
            ]
        )

    assert exc.value.code in (0, 2)
    resumed_cp = load_checkpoint(str(checkpoint_path))
    assert resumed_cp.context.replan_carry_over_execution is None
    assert len(agents.executor_args_seen) == 2
    assert len(agents.executor_args_seen[1]) == 4
    _git(host, "fetch", "-q", "origin")
    old_tip = _git(host, "rev-parse", f"origin/{agents.first_exec_branch}")
    new_exec_tip = _git(host, "rev-parse", f"origin/{resumed_cp.context.execution_branch}")
    assert _is_ancestor(host, old_tip, new_exec_tip)


def test_legacy_checkpoint_without_carry_over_field_loads_and_resumes(tmp_path: Path):
    ctx = FlowContext(
        target_worktree=str(tmp_path),
        intent_data={"slug": "legacy", "target_branch": "main"},
        stage_results={"intent": StageResult(stage=FlowStage.INTENT, status=StageStatus.SUCCESS)},
        token_reduce=False,
    )
    cp_path = tmp_path / "legacy-cp.json"
    save_checkpoint(ctx, str(cp_path))
    raw = json.loads(cp_path.read_text(encoding="utf-8"))
    raw["context"].pop("replan_carry_over_execution", None)
    cp_path.write_text(json.dumps(raw), encoding="utf-8")

    loaded = load_checkpoint(str(cp_path))
    assert loaded.context.replan_carry_over_execution is None
    assert loaded.intent_slug == "legacy"
