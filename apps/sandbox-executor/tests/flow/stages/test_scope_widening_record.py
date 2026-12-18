from __future__ import annotations

import functools
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import PipelineEngine, StageStatus, admission, run_intent_stage
from sandbox_executor.flow.admission import check_admission as REAL_CHECK
from sandbox_executor.flow.stages.touch_set_guard import _TOUCH_SET_WIDENING_EXCLUDED
from sandbox_executor.intent_assumption_rules import default_assumptions_fields

from tests.flow.helpers import (
    FakeGh,
    FakeRoleAgents,
    _dispatch_context,
    _git,
    _ledger_rows,
    no_worktrees,
    stage4_halts_at_consensus,
)


class WideningRoleAgents(FakeRoleAgents):
    def __init__(
        self,
        root: Path,
        origin: Path,
        touch_sets: list[list[str]],
        extra_files: tuple[str, ...] = (),
        expansions: tuple[str, ...] = (),
    ):
        super().__init__(root, origin)
        self.touch_sets = touch_sets
        self.extra_files = extra_files
        self.expansions = expansions
        self.planner_calls = 0
        self.exec_branches: list[str] = []

    def _plan(self, work: Path, args: list[str], kwargs: dict[str, Any]) -> int:
        self.clock_offset += 1
        exit_code = super()._plan(work, args, kwargs)
        self.planner_calls += 1
        return exit_code

    def _recorded(self, work: Path, row: dict[str, Any], plan_content: str) -> dict[str, Any]:
        paths = self.touch_sets[min(self.planner_calls, len(self.touch_sets) - 1)]
        updated = {**super()._recorded(work, row, plan_content), "touch_set": [{"path": path} for path in paths]}
        if self.planner_calls >= 1 and self.expansions:
            updated["scope_expansion"] = [
                {"path": path, "reason": f"the execution proved {path} needed"} for path in self.expansions
            ]
        return updated

    def _execute(self, work: Path, args: list[str], kwargs: dict[str, Any]) -> int:
        for rel in self.extra_files:
            (work / rel).parent.mkdir(parents=True, exist_ok=True)
            (work / rel).write_text("extra\n", encoding="utf-8")
        exit_code = super()._execute(work, args, kwargs)
        self.exec_branches.append(_git(work, "rev-parse", "--abbrev-ref", "HEAD"))
        return exit_code


@pytest.fixture
def fake_gh(monkeypatch: pytest.MonkeyPatch):
    gh = FakeGh([], {})
    monkeypatch.setattr(admission, "check_admission", functools.partial(REAL_CHECK, run_gh=gh, run_git=no_worktrees))
    return gh


def _superseding_rows(host: Path, agents: WideningRoleAgents) -> list[dict[str, Any]]:
    return _ledger_rows(host, f"origin/{agents.exec_branches[0]}", "executions.jsonl")


def test_a_widened_file_inside_the_intent_scope_records_scope_widening_and_widens_the_replan(
    flow_repos, tmp_path, fake_gh
) -> None:
    host, origin = flow_repos
    agents = WideningRoleAgents(
        tmp_path,
        origin,
        [["src/app.py"], ["src/app.py", "lib/extra.py"]],
        extra_files=("lib/extra.py",),
    )
    ctx = _dispatch_context(
        host,
        agents,
        intent_data={
            **default_assumptions_fields(),
            "slug": "widen-in-scope",
            "goal": "Change the application",
            "scope": ["src/app.py", "lib/extra.py"],
            "labels": ["flow"],
        },
    )
    with stage4_halts_at_consensus():
        results = PipelineEngine(ctx).run()

    assert results["execute"].status == StageStatus.SUCCESS, results["execute"].error
    assert ctx.replan_attempts == 1
    superseding = [row for row in _superseding_rows(host, agents) if row.get("status") == "failed"]
    assert len(superseding) == 1
    assert superseding[0]["scope_widening"] == [
        {"path": "lib/extra.py", "reason": "the execution changed lib/extra.py outside the plan's touch set"}
    ]
    assert len(_ledger_rows(host, f"origin/{ctx.intent_branch}", "intents.jsonl")) == 1


def test_a_widened_file_outside_the_intent_scope_widens_through_a_recorded_expansion(
    flow_repos, tmp_path, fake_gh
) -> None:
    host, origin = flow_repos
    agents = WideningRoleAgents(
        tmp_path,
        origin,
        [["src/app.py"], ["src/app.py", "lib/extra.py"]],
        extra_files=("lib/extra.py",),
        expansions=("lib/extra.py",),
    )
    ctx = _dispatch_context(
        host,
        agents,
        intent_data={
            **default_assumptions_fields(),
            "slug": "widen-out-of-scope",
            "goal": "Change the application",
            "scope": ["src/app.py"],
            "labels": ["flow"],
        },
    )
    with stage4_halts_at_consensus():
        results = PipelineEngine(ctx).run()

    assert results["execute"].status == StageStatus.SUCCESS, results["execute"].error
    superseding = [row for row in _superseding_rows(host, agents) if row.get("status") == "failed"]
    assert superseding[0]["scope_widening"][0]["path"] == "lib/extra.py"
    replan_rows = _ledger_rows(host, f"origin/{agents.exec_branches[1]}", "plans.jsonl")
    assert any(item.get("path") == "lib/extra.py" for row in replan_rows for item in row.get("scope_expansion", []))


@pytest.mark.parametrize("list_name", ["out_of_scope", "reserved"])
def test_a_changed_file_matched_by_an_excluded_entry_halts_the_widening_with_a_named_reason(
    list_name: str, flow_repos, tmp_path, fake_gh
) -> None:
    host, origin = flow_repos
    agents = WideningRoleAgents(tmp_path, origin, [["src/app.py"]], extra_files=("lib/extra.py",))
    ctx = _dispatch_context(
        host,
        agents,
        intent_data={
            **default_assumptions_fields(),
            "slug": "widen-excluded",
            "goal": "Change the application",
            "scope": ["src/app.py"],
            list_name: ["lib/"],
            "labels": ["flow"],
        },
    )
    with stage4_halts_at_consensus():
        results = PipelineEngine(ctx).run()

    execute = results["execute"]
    assert execute.status == StageStatus.FAILED
    assert "lib/extra.py" in str(execute.error)
    assert list_name in str(execute.error) and "excluded by the intent" in str(execute.error)
    assert execute.payload.get("replan_requested") is not True
    assert agents.roles() == ["intent-creator", "planner", "executor"]
    superseding = [row for row in _superseding_rows(host, agents) if row.get("status") == "failed"]
    assert superseding[0]["failure_reason"] == _TOUCH_SET_WIDENING_EXCLUDED
    assert len(_ledger_rows(host, f"origin/{ctx.intent_branch}", "intents.jsonl")) == 1


def test_a_resume_of_a_halted_flow_keeps_the_intent_id_and_creates_no_new_intent_row(
    flow_repos, tmp_path, fake_gh
) -> None:
    host, origin = flow_repos
    agents = WideningRoleAgents(tmp_path, origin, [["src/app.py"]], extra_files=("lib/extra.py",))
    ctx = _dispatch_context(
        host,
        agents,
        intent_data={
            **default_assumptions_fields(),
            "slug": "widen-resume",
            "goal": "Change the application",
            "scope": ["src/app.py"],
            "out_of_scope": ["lib/"],
            "labels": ["flow"],
        },
    )
    with stage4_halts_at_consensus():
        results = PipelineEngine(ctx).run()
    assert results["execute"].status == StageStatus.FAILED

    halted_branch = ctx.intent_branch
    halted_rows = len(_ledger_rows(host, f"origin/{halted_branch}", "intents.jsonl"))
    resumed = run_intent_stage(ctx)

    assert resumed.status == StageStatus.SUCCESS, resumed.error
    assert ctx.intent_branch == halted_branch
    assert agents.roles().count("intent-creator") == 1
    assert len(_ledger_rows(host, f"origin/{ctx.intent_branch}", "intents.jsonl")) == halted_rows
