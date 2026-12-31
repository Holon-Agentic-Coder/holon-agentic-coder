from __future__ import annotations

import functools
import json
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import (
    FlowContext,
    PipelineEngine,
    StageStatus,
    admission,
    run_execute_stage,
    run_intent_stage,
    run_plan_stage,
)
from sandbox_executor.flow.admission import check_admission as REAL_CHECK
from sandbox_executor.flow.admission_decision import decide_admission
from sandbox_executor.flow.stages import touch_set_widening
from sandbox_executor.flow.stages.plan_scope_guard import PLAN_SCOPE_VIOLATION
from sandbox_executor.flow.stages.touch_set_guard import touch_set_replan_feedback
from sandbox_executor.intent_assumption_rules import default_assumptions_fields
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.touch_set import TouchSet, TouchSetEntry

from tests.flow.admission_scenarios import (
    BOTH_QUOTAS_EXHAUSTED,
    FakeGitHubCli,
    SleepHookClock,
    admission_lock_can_be_taken,
    own_context,
    rate_limited_gh,
)
from tests.flow.helpers import (
    FakeGh,
    FakeRoleAgents,
    _dispatch_context,
    _git,
    no_worktrees,
    stage4_halts_at_consensus,
)
from tests.test_github_rate_limit_wait import EXPECTED_WAIT_SECONDS

CHANGED_FILE = "lib/extra.py"
FURTHER_FILE = "docs/guide.md"
FIRST_TOUCH_SET = ["src/app.py"]
NO_LISTS: dict[str, Any] = {}
EMPTY_LISTS: dict[str, Any] = {"out_of_scope": [], "reserved": []}


class WideningRoleAgents(FakeRoleAgents):
    def __init__(self, root: Path, origin: Path, touch_sets: list[list[str]], extra_files: tuple[str, ...] = ()):
        super().__init__(root, origin)
        self.touch_sets = touch_sets
        self.extra_files = extra_files
        self.planner_calls = 0
        self.exec_branches: list[str] = []

    def _plan(self, work: Path, args: list[str], kwargs: dict[str, Any]) -> int:
        self.clock_offset += 1
        exit_code = super()._plan(work, args, kwargs)
        self.planner_calls += 1
        return exit_code

    def _recorded(self, work: Path, row: dict[str, Any], plan_content: str) -> dict[str, Any]:
        paths = self.touch_sets[min(self.planner_calls, len(self.touch_sets) - 1)]
        return {**super()._recorded(work, row, plan_content), "touch_set": [{"path": path} for path in paths]}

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


def _intent(slug: str, scope: list[str], **lists: Any) -> dict[str, Any]:
    return {
        **default_assumptions_fields(),
        "slug": slug,
        "goal": "Change the application",
        "scope": scope,
        "labels": ["flow"],
        **lists,
    }


def _failed_rows(host: Path, exec_branch: str) -> list[dict[str, Any]]:
    rows = read_merged_rows_at_ref(str(host), f"origin/{exec_branch}", "executions.jsonl")
    return [row for row in rows if row.get("status") == "failed"]


def _execute_entry(exec_branch: str, path: str = CHANGED_FILE) -> dict[str, str]:
    reason = f"execution {exec_branch} changed the file outside the plan touch set"
    return {"path": path, "reason": reason, "stage": "execute"}


@pytest.mark.parametrize("excluded_lists", [NO_LISTS, EMPTY_LISTS], ids=["no-lists", "empty-lists"])
def test_a_violation_records_scope_widening_and_the_re_plan_is_accepted_for_further_paths(
    excluded_lists: dict[str, Any], flow_repos, tmp_path, fake_gh
) -> None:
    host, origin = flow_repos
    replanned_touch_set = [*FIRST_TOUCH_SET, CHANGED_FILE, FURTHER_FILE]
    agents = WideningRoleAgents(tmp_path, origin, [FIRST_TOUCH_SET, replanned_touch_set], (CHANGED_FILE,))
    ctx = _dispatch_context(host, agents, intent_data=_intent("widen-record", FIRST_TOUCH_SET, **excluded_lists))
    assert run_intent_stage(ctx).status == StageStatus.SUCCESS
    first_plan = run_plan_stage(ctx)
    assert first_plan.status == StageStatus.SUCCESS and "scope_widening" not in first_plan.payload

    violation = run_execute_stage(ctx)

    recorded = [_execute_entry(agents.exec_branches[0])]
    assert violation.status == StageStatus.FAILED
    assert violation.payload["touch_set_violation"] == [CHANGED_FILE] and violation.payload["replan_requested"] is True
    assert violation.payload["scope_widening"] == recorded
    superseding = _failed_rows(host, agents.exec_branches[0])
    assert [row["scope_widening"] for row in superseding] == [recorded]
    assert superseding[0]["failure_reason"] == "touch_set_violation" and superseding[0]["ledger_revision"] == 2
    assert ctx.intent_data["scope_expansion"] == recorded and ctx.intent_data["scope"] == FIRST_TOUCH_SET

    resumed = FlowContext.from_dict(json.loads(json.dumps(ctx.to_dict())))
    assert resumed.intent_data["scope_expansion"] == recorded

    ctx.intent_data["replan_feedback"] = touch_set_replan_feedback(str(ctx.plan_branch), [CHANGED_FILE], 1)
    ctx.plan_branch = None
    replan = run_plan_stage(ctx)
    del ctx.intent_data["replan_feedback"]

    planned = {
        "path": FURTHER_FILE,
        "reason": f"plan {ctx.plan_branch} lists the file on the re-plan after a touch-set violation",
        "stage": "plan",
    }
    assert replan.status == StageStatus.SUCCESS, replan.error
    assert replan.payload["scope_widening"] == [planned]
    assert ctx.intent_data["scope_expansion"] == [*recorded, planned]
    assert ctx.intent_data["scope"] == FIRST_TOUCH_SET


def test_a_first_plan_with_an_outside_path_and_no_expansion_is_still_refused(flow_repos, tmp_path, fake_gh) -> None:
    host, origin = flow_repos
    agents = WideningRoleAgents(tmp_path, origin, [[*FIRST_TOUCH_SET, FURTHER_FILE]])
    ctx = _dispatch_context(host, agents, intent_data=_intent("first-plan-refused", FIRST_TOUCH_SET))
    assert run_intent_stage(ctx).status == StageStatus.SUCCESS

    refused = run_plan_stage(ctx)

    assert refused.status == StageStatus.FAILED
    assert refused.payload["failure_reason"] == PLAN_SCOPE_VIOLATION
    assert refused.payload["out_of_scope_touch_set"] == [FURTHER_FILE]
    assert "without a recorded scope expansion" in str(refused.error)
    assert "scope_expansion" not in ctx.intent_data


def test_a_changed_file_inside_the_intent_scope_is_recorded_the_same_way_and_the_flow_continues(
    flow_repos, tmp_path, fake_gh
) -> None:
    host, origin = flow_repos
    agents = WideningRoleAgents(tmp_path, origin, [FIRST_TOUCH_SET, [*FIRST_TOUCH_SET, CHANGED_FILE]], (CHANGED_FILE,))
    ctx = _dispatch_context(host, agents, intent_data=_intent("widen-in-scope", [*FIRST_TOUCH_SET, CHANGED_FILE]))
    with stage4_halts_at_consensus():
        results = PipelineEngine(ctx).run()

    assert results["execute"].status == StageStatus.SUCCESS, results["execute"].error
    assert ctx.replan_attempts == 1
    assert agents.roles() == ["intent-creator", "planner", "executor", "planner", "executor"]
    recorded = [_execute_entry(agents.exec_branches[0])]
    assert [row["scope_widening"] for row in _failed_rows(host, agents.exec_branches[0])] == [recorded]
    assert ctx.intent_data["scope_expansion"] == recorded
    assert "scope_widening" not in results["plan"].payload
    assert len(read_merged_rows_at_ref(str(host), f"origin/{ctx.intent_branch}", "intents.jsonl")) == 1


def test_a_resume_of_a_halted_flow_keeps_the_intent_id_and_creates_no_new_intent_row(
    flow_repos, tmp_path, fake_gh
) -> None:
    host, origin = flow_repos
    agents = WideningRoleAgents(tmp_path, origin, [FIRST_TOUCH_SET], (CHANGED_FILE,))
    ctx = _dispatch_context(host, agents, intent_data=_intent("widen-resume", FIRST_TOUCH_SET, out_of_scope=["lib/"]))
    results = PipelineEngine(ctx).run()
    assert results["execute"].status == StageStatus.FAILED

    halted_branch = ctx.intent_branch
    halted_rows = len(read_merged_rows_at_ref(str(host), f"origin/{halted_branch}", "intents.jsonl"))
    resumed = run_intent_stage(ctx)

    assert resumed.status == StageStatus.SUCCESS, resumed.error
    assert ctx.intent_branch == halted_branch
    assert agents.roles().count("intent-creator") == 1
    assert len(read_merged_rows_at_ref(str(host), f"origin/{ctx.intent_branch}", "intents.jsonl")) == halted_rows


def test_a_readmission_of_a_widened_touch_set_waits_with_the_lock_released_and_decides_again(
    flow_repos, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, _origin = flow_repos
    clock = SleepHookClock()
    cli = FakeGitHubCli(clock.now, exhausted_until=dict(BOTH_QUOTAS_EXHAUSTED))
    lock_could_be_taken: list[bool] = []
    clock.during_sleep.append(lambda: lock_could_be_taken.append(admission_lock_can_be_taken(host)))
    decide_with_fake_cli = functools.partial(decide_admission, run_gh=rate_limited_gh(cli, clock), run_git=no_worktrees)
    monkeypatch.setattr(
        touch_set_widening,
        "decide_admission",
        lambda context, _run_gh, _run_git, _process_commands, own: decide_with_fake_cli(context, own=own),
    )
    context = own_context(target_worktree=str(host))

    decision = touch_set_widening.readmit_widened_touch_set(context, TouchSet((TouchSetEntry(CHANGED_FILE),)))

    assert decision.admitted and not decision.overridden
    assert lock_could_be_taken == [True]
    assert clock.slept == [EXPECTED_WAIT_SECONDS] and cli.decisions == 2
    assert context.admission == {"state": "admitted"}
