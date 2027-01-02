from __future__ import annotations

import functools
import json
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext, FlowStage, PipelineEngine, StageStatus, admission
from sandbox_executor.flow.admission import check_admission as REAL_CHECK
from sandbox_executor.flow.checkpoint import load_checkpoint, save_checkpoint
from sandbox_executor.flow.stages import replanned_touch_set
from sandbox_executor.flow.stages.execute import ExecuteStage
from sandbox_executor.flow.stages.touch_set_guard import touch_set_violation
from sandbox_executor.ledger import read_merged_rows_at_ref

from tests.flow.helpers import (
    FakeGh,
    FakeRoleAgents,
    _configure_identity,
    _dispatch_context,
    _git,
    no_worktrees,
    stage4_halts_at_consensus,
)

PLAN_BRANCH = "I-1-rep/P-2-a-b/_"
PLANS_LEDGER = "holon-knowledge/ledger/plans.jsonl"


def _seed_plan_branch(host: Path, touch_set: list[str], *, decision: str = "execute") -> None:
    _configure_identity(host)
    _git(host, "checkout", "-q", "-B", PLAN_BRANCH, "main")
    row: dict[str, Any] = {
        "plan_id": "P-2-a-b",
        "intent_branch": "I-1-rep/_",
        "touch_set": [{"path": path} for path in touch_set],
        "decomposition_decision": decision,
        "entropy_budget": 15.0,
    }
    if decision == "decomposed":
        row["sub_intents"] = [
            {"slug": "child-1", "description": "part 1", "goal": "do part 1", "scope": ["src/app.py"]}
        ]
    with (host / PLANS_LEDGER).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")
    _git(host, "commit", "-q", "-am", "record plan row")
    _git(host, "push", "-q", "origin", f"HEAD:refs/heads/{PLAN_BRANCH}")
    _git(host, "fetch", "-q", "origin")


def _replan_context(host: Path, expanded: list[str], **extra_intent: Any) -> FlowContext:
    return FlowContext(
        target_worktree=str(host),
        plan_branch=PLAN_BRANCH,
        intent_data={
            "slug": "replanned-touch",
            "target_branch": "main",
            "scope": ["src/app.py"],
            "scope_expansion": [{"path": path, "reason": "violation", "stage": "execute"} for path in expanded],
            **extra_intent,
        },
        agent="claude-agent",
        model="claude-opus-4-6",
        token_reduce=False,
    )


class _OmittingReplanAgents(FakeRoleAgents):
    def __init__(self, root: Path, origin: Path, extra_file: str):
        super().__init__(root, origin)
        self.extra_file = extra_file

    def _plan(self, work: Path, args: list[str], kwargs: dict[str, Any]) -> int:
        self.clock_offset += 1
        return super()._plan(work, args, kwargs)

    def _recorded(self, work: Path, row: dict[str, Any], plan_content: str) -> dict[str, Any]:
        return {**super()._recorded(work, row, plan_content), "touch_set": [{"path": "src/app.py"}]}

    def _execute(self, work: Path, args: list[str], kwargs: dict[str, Any]) -> int:
        target = work / self.extra_file
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("extra\n", encoding="utf-8")
        return super()._execute(work, args, kwargs)


@pytest.fixture
def fake_gh(monkeypatch: pytest.MonkeyPatch) -> FakeGh:
    gh = FakeGh([], {})
    monkeypatch.setattr(admission, "check_admission", functools.partial(REAL_CHECK, run_gh=gh, run_git=no_worktrees))
    return gh


def test_engine_adds_missing_violation_files_to_plan_row_so_second_execution_passes(
    flow_repos: tuple[Path, Path], tmp_path: Path, fake_gh: FakeGh
):
    host, origin = flow_repos
    agents = _OmittingReplanAgents(tmp_path, origin, "lib/extra.py")
    ctx = _dispatch_context(host, agents)
    with stage4_halts_at_consensus():
        results = PipelineEngine(ctx).run()

    assert results["execute"].status == StageStatus.SUCCESS
    assert ctx.replan_attempts == 1
    assert agents.roles() == ["intent-creator", "planner", "executor", "planner", "executor"]
    plan_rows = read_merged_rows_at_ref(str(host), f"origin/{ctx.plan_branch}", "plans.jsonl")
    latest = [row for row in plan_rows if row.get("touch_set")][-1]
    assert [entry["path"] for entry in latest["touch_set"]] == ["src/app.py", "lib/extra.py"]
    assert touch_set_violation(ctx, ["src/app.py", "lib/extra.py"]) == []


def test_engine_adds_missing_files_after_checkpoint_resume(
    flow_repos: tuple[Path, Path], tmp_path: Path, fake_gh: FakeGh
):
    host, _origin = flow_repos
    _seed_plan_branch(host, ["src/app.py"])
    ctx = _replan_context(host, ["lib/extra.py"])
    checkpoint = tmp_path / "checkpoint.json"
    save_checkpoint(ctx, str(checkpoint))
    resumed = load_checkpoint(str(checkpoint)).context
    resumed.target_worktree = str(host)

    stage = ExecuteStage(resumed)
    assert stage.admit_and_refresh_plan() is None
    plan_rows = read_merged_rows_at_ref(str(host), f"origin/{PLAN_BRANCH}", "plans.jsonl")
    latest = [row for row in plan_rows if row.get("plan_id") == "P-2-a-b"][-1]
    assert [entry["path"] for entry in latest["touch_set"]] == ["src/app.py", "lib/extra.py"]


def test_already_listed_file_is_not_added_twice(flow_repos: tuple[Path, Path], fake_gh: FakeGh):
    host, _origin = flow_repos
    _seed_plan_branch(host, ["src/app.py", "lib/extra.py"])
    before_rows = read_merged_rows_at_ref(str(host), f"origin/{PLAN_BRANCH}", "plans.jsonl")
    ctx = _replan_context(host, ["lib/extra.py"])

    assert ExecuteStage(ctx).admit_and_refresh_plan() is None
    after_rows = read_merged_rows_at_ref(str(host), f"origin/{PLAN_BRANCH}", "plans.jsonl")
    assert len(after_rows) == len(before_rows)


@pytest.mark.parametrize("list_name", ["out_of_scope", "reserved"])
def test_excluded_or_reserved_file_is_never_added(list_name: str, flow_repos: tuple[Path, Path], fake_gh: FakeGh):
    host, _origin = flow_repos
    _seed_plan_branch(host, ["src/app.py"])
    before_rows = read_merged_rows_at_ref(str(host), f"origin/{PLAN_BRANCH}", "plans.jsonl")
    ctx = _replan_context(host, ["lib/extra.py"], **{list_name: ["lib/"]})

    assert ExecuteStage(ctx).admit_and_refresh_plan() is None
    after_rows = read_merged_rows_at_ref(str(host), f"origin/{PLAN_BRANCH}", "plans.jsonl")
    assert len(after_rows) == len(before_rows)


def test_decomposed_plan_is_left_untouched(flow_repos: tuple[Path, Path], fake_gh: FakeGh):
    host, _origin = flow_repos
    _seed_plan_branch(host, ["src/app.py"], decision="decomposed")
    before_rows = read_merged_rows_at_ref(str(host), f"origin/{PLAN_BRANCH}", "plans.jsonl")
    ctx = _replan_context(host, ["lib/extra.py"])

    assert ExecuteStage(ctx).admit_and_refresh_plan() is None
    after_rows = read_merged_rows_at_ref(str(host), f"origin/{PLAN_BRANCH}", "plans.jsonl")
    assert len(after_rows) == len(before_rows)


def test_write_failure_stops_stage_3_naming_files_before_executor_starts(
    flow_repos: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, fake_gh: FakeGh
):
    host, _origin = flow_repos
    _seed_plan_branch(host, ["src/app.py"])
    dispatched: list[str] = []
    ctx = _replan_context(host, ["lib/extra.py", "lib/more.py"])
    ctx.dispatcher = lambda role, *_a, **_kw: dispatched.append(role) or 0
    monkeypatch.setattr(replanned_touch_set, "_append_ledger_row", lambda *_a, **_kw: "remote rejected push")

    result = ExecuteStage(ctx)._run_steps()

    assert result.stage == FlowStage.EXECUTE
    assert result.status == StageStatus.FAILED
    assert result.payload["dispatched"] is False
    assert "lib/extra.py" in str(result.error) and "lib/more.py" in str(result.error)
    assert dispatched == []
