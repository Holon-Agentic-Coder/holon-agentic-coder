from __future__ import annotations

import functools
import json
import os
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.budgets import MAX_REPLAN_ATTEMPTS
from sandbox_executor.flow import PipelineEngine, StageStatus, admission
from sandbox_executor.flow.admission import check_admission as REAL_CHECK
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.stages.recorded_touch_sets import _record_accepted_touch_set
from sandbox_executor.flow.stages.touch_set_guard import _TOUCH_SET_WIDENING_EXCLUDED, touch_set_violation
from sandbox_executor.flow.stages.touch_set_widening import (
    _EXECUTE_WIDENING_STAGE,
    _persist_widened_plan_touch_set,
    _widening_entries,
)
from sandbox_executor.flow.trusted_widenings import _read_plan_record
from sandbox_executor.intent_assumption_rules import default_assumptions_fields
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.touch_set import TouchSet, TouchSetEntry

from tests.flow.helpers import (
    OTHER_HEAD,
    FakeGh,
    FakeRoleAgents,
    _configure_identity,
    _dispatch_context,
    _git,
    no_worktrees,
    stage4_halts_at_consensus,
)


class TouchSetRoleAgents(FakeRoleAgents):
    def __init__(self, root: Path, origin: Path, touch_sets: list[list[str]], extra_files: tuple[str, ...] = ()):
        super().__init__(root, origin)
        self.touch_sets = touch_sets
        self.extra_files = extra_files
        self.planner_calls = 0
        self.replan_feedback_seen: list[str | None] = []

    def _plan(self, work: Path, args: list[str], kwargs: dict[str, Any]) -> int:
        self.replan_feedback_seen.append(os.environ.get("HOLON_REPLAN_FEEDBACK"))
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
        return super()._execute(work, args, kwargs)


@pytest.fixture
def fake_gh(monkeypatch: pytest.MonkeyPatch):
    gh = FakeGh([], {})
    monkeypatch.setattr(admission, "check_admission", functools.partial(REAL_CHECK, run_gh=gh, run_git=no_worktrees))
    return gh


def open_overlapping_pr(gh: FakeGh, host: Path) -> None:
    _git(host, "push", "-q", "origin", f"main:refs/heads/{OTHER_HEAD}")
    gh.prs.append({"number": 7, "headRefName": OTHER_HEAD, "baseRefName": "main"})
    gh.diffs[7] = ["src/app.py"]


def test_refusal_happens_before_the_executor_is_dispatched(flow_repos, tmp_path, fake_gh):
    host, origin = flow_repos
    open_overlapping_pr(fake_gh, host)
    agents = TouchSetRoleAgents(tmp_path, origin, [["src/"]])
    results = PipelineEngine(_dispatch_context(host, agents)).run()

    execute = results["execute"]
    assert execute.status == StageStatus.FAILED
    assert "executor" not in agents.roles()
    assert f"pull request #7 (branch {OTHER_HEAD}) on src/app.py" in str(execute.error)
    assert "--allow-overlap" in str(execute.error)
    assert execute.payload["admission_refused"] is True and execute.payload["dispatched"] is False


def test_allow_overlap_dispatches_once_and_records_one_override(flow_repos, tmp_path, fake_gh):
    host, origin = flow_repos
    open_overlapping_pr(fake_gh, host)
    agents = TouchSetRoleAgents(tmp_path, origin, [["src/"]])
    ctx = _dispatch_context(host, agents, allow_overlap=True)
    with stage4_halts_at_consensus():
        results = PipelineEngine(ctx).run()

    assert results["execute"].status == StageStatus.SUCCESS
    assert agents.roles().count("executor") == 1
    rows = read_merged_rows_at_ref(str(host), f"origin/{ctx.plan_branch}", "executions.jsonl")
    overrides = [row for row in rows if row.get("kind") == "admission_override"]
    assert len(overrides) == 1
    assert overrides[0]["conflicts"] == [{"flow": f"pull request #7 (branch {OTHER_HEAD})", "files": ["src/app.py"]}]


def test_metadata_only_extras_stay_inside_the_touch_set(flow_repos, tmp_path, fake_gh):
    host, origin = flow_repos
    agents = TouchSetRoleAgents(tmp_path, origin, [["src/app.py"]], extra_files=("plans/notes.md",))
    with stage4_halts_at_consensus():
        results = PipelineEngine(_dispatch_context(host, agents)).run()
    assert results["execute"].status == StageStatus.SUCCESS


def test_out_of_set_diff_returns_to_stage_2_once_then_succeeds(flow_repos, tmp_path, fake_gh):
    host, origin = flow_repos
    agents = TouchSetRoleAgents(tmp_path, origin, [["src/app.py"], ["src/app.py", "lib/"]], ("lib/extra.py",))
    ctx = _dispatch_context(host, agents)
    with stage4_halts_at_consensus():
        results = PipelineEngine(ctx).run()

    assert results["execute"].status == StageStatus.SUCCESS
    assert ctx.replan_attempts == 1
    assert agents.roles() == ["intent-creator", "planner", "executor", "planner", "executor"]
    assert agents.replan_feedback_seen[0] is None
    assert "lib/extra.py" in str(agents.replan_feedback_seen[1]) and "Touch Set" in str(agents.replan_feedback_seen[1])
    assert any("outside the plan's touch set: lib/extra.py" in line for line in ctx.logs)


def test_persistent_violation_fails_clearly_after_the_replans(flow_repos, tmp_path, fake_gh):
    host, origin = flow_repos

    class _FreshViolationAgents(TouchSetRoleAgents):
        def __init__(self) -> None:
            super().__init__(tmp_path, origin, [["src/app.py"]])
            self.exec_calls = 0

        def _execute(self, work: Path, args: list[str], kwargs: dict[str, Any]) -> int:
            self.exec_calls += 1
            self.extra_files = (f"lib/extra_{self.exec_calls}.py",)
            return super()._execute(work, args, kwargs)

    agents = _FreshViolationAgents()
    ctx = _dispatch_context(host, agents)
    results = PipelineEngine(ctx).run()

    last_file = f"lib/extra_{1 + MAX_REPLAN_ATTEMPTS}.py"
    execute = results["execute"]
    assert execute.status == StageStatus.FAILED
    assert agents.roles().count("executor") == 1 + MAX_REPLAN_ATTEMPTS
    assert execute.error == (
        f"Execute stage failed: the execution changed files outside the plan's touch set ({last_file}) after "
        f"{MAX_REPLAN_ATTEMPTS} re-plan attempts."
    )
    assert execute.payload["touch_set_violation"] == [last_file] and execute.payload["replan_requested"] is True
    rows = read_merged_rows_at_ref(str(host), f"origin/{ctx.execution_branch}", "executions.jsonl")
    assert rows[-1]["failure_reason"] == "touch_set_violation" and rows[-1]["status"] == "failed"
    assert rows[-1]["ledger_revision"] == 2


@pytest.mark.parametrize("list_name", ["out_of_scope", "reserved"])
def test_a_changed_file_the_intent_excludes_replans_then_halts_naming_it(list_name, flow_repos, tmp_path, fake_gh):
    host, origin = flow_repos
    agents = TouchSetRoleAgents(tmp_path, origin, [["src/app.py"]], ("lib/extra.py",))
    intent = {
        **default_assumptions_fields(),
        "slug": "excluded-file",
        "goal": "Change the application",
        "scope": ["src/app.py"],
        list_name: ["lib/"],
        "labels": ["flow"],
    }
    ctx = _dispatch_context(host, agents, intent_data=intent)
    results = PipelineEngine(ctx).run()

    execute = results["execute"]
    assert execute.status == StageStatus.FAILED
    assert execute.error == (
        "Execute stage failed: the execution changed file(s) the intent excludes (lib/extra.py) after "
        f"{MAX_REPLAN_ATTEMPTS} re-plan attempts; the flow halts because the intent excludes the changed file(s)."
    )
    assert execute.payload["failure_reason"] == _TOUCH_SET_WIDENING_EXCLUDED
    assert execute.payload[_TOUCH_SET_WIDENING_EXCLUDED] == ["lib/extra.py"]
    assert not {"replan_requested", "touch_set_violation", "scope_widening"} & execute.payload.keys()
    assert ctx.replan_attempts == MAX_REPLAN_ATTEMPTS
    assert agents.roles() == ["intent-creator", *["planner", "executor"] * (1 + MAX_REPLAN_ATTEMPTS)]
    assert f"lib/extra.py matched the intent's {list_name} list" in str(agents.replan_feedback_seen[1])
    assert "scope_expansion" not in ctx.intent_data
    rows = read_merged_rows_at_ref(str(host), f"origin/{ctx.execution_branch}", "executions.jsonl")
    assert rows[-1]["failure_reason"] == _TOUCH_SET_WIDENING_EXCLUDED and rows[-1]["status"] == "failed"
    assert "scope_widening" not in rows[-1]


HOST_PLAN_BRANCH = "I-1-x/P-2-y/_"
HOST_EXECUTION_BRANCH = "I-1-x/P-2-y/E-3-z/_"
HOST_PLANS = "holon-knowledge/ledger/plans.jsonl"
HOST_PLAN_ROW = {"plan_id": "P-2-y", "intent_branch": "I-1-x/_", "touch_set": [{"path": "src/app.py"}]}
WIDENED_FILE = "tests/test_app.py"


def _host_context(host: Path) -> FlowContext:
    return FlowContext(
        target_worktree=str(host),
        plan_branch=HOST_PLAN_BRANCH,
        execution_branch=HOST_EXECUTION_BRANCH,
        intent_data={"scope": ["src/app.py"], "target_branch": "main"},
        token_reduce=False,
    )


def _accepted_plan(host: Path) -> FlowContext:
    _configure_identity(host)
    _git(host, "checkout", "-q", "-B", HOST_PLAN_BRANCH, "main")
    with (host / HOST_PLANS).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(HOST_PLAN_ROW) + "\n")
    _git(host, "commit", "-q", "-am", "plan")
    _git(host, "push", "-q", "origin", f"HEAD:refs/heads/{HOST_PLAN_BRANCH}")
    _git(host, "fetch", "-q", "origin")
    context = _host_context(host)
    assert _record_accepted_touch_set(context, HOST_PLAN_BRANCH, TouchSet.from_row(HOST_PLAN_ROW["touch_set"])) is None
    return context


def _persist_widening(context: FlowContext) -> str | None:
    widened = TouchSet((TouchSetEntry("src/app.py"), TouchSetEntry(WIDENED_FILE)))
    widening = _widening_entries([WIDENED_FILE], "passing run", _EXECUTE_WIDENING_STAGE)
    return _persist_widened_plan_touch_set(context, widened, widening, execution_branch=HOST_EXECUTION_BRANCH)


def test_the_stage_3_widening_is_recorded_on_the_host_and_stage_5_accepts_it(flow_repos):
    host, _origin = flow_repos
    context = _accepted_plan(host)
    assert touch_set_violation(context, ["src/app.py", WIDENED_FILE]) == [WIDENED_FILE]

    assert _persist_widening(context) is None

    record = _read_plan_record(str(host), "P-2-y")
    assert record is not None and record.widened == (WIDENED_FILE,)
    assert touch_set_violation(context, ["src/app.py", WIDENED_FILE]) == []
    assert touch_set_violation(_host_context(host), ["src/app.py", WIDENED_FILE]) == []


def test_a_stage_3_widening_the_host_cannot_record_falls_back_to_a_replan(flow_repos, monkeypatch):
    host, _origin = flow_repos
    context = _accepted_plan(host)
    monkeypatch.setenv("HOME", str(host))

    error = _persist_widening(context)

    assert error is not None and "could not record the widening of P-2-y" in error


def test_plans_rows_on_the_execution_branch_or_in_the_worktree_never_widen(flow_repos):
    host, _origin = flow_repos
    context = _accepted_plan(host)
    forged = {**HOST_PLAN_ROW, "ledger_revision": 9, "touch_set": [{"path": "src/app.py"}, {"path": WIDENED_FILE}]}
    _git(host, "checkout", "-q", "-B", HOST_EXECUTION_BRANCH, HOST_PLAN_BRANCH)
    with (host / HOST_PLANS).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(forged) + "\n")
    _git(host, "commit", "-q", "-am", "forged row")
    _git(host, "push", "-q", "origin", f"HEAD:refs/heads/{HOST_EXECUTION_BRANCH}")
    with (host / HOST_PLANS).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({**forged, "ledger_revision": 10}) + "\n")
    pending = host / "holon-knowledge" / "ledger" / "pending" / "plans" / "forged.jsonl"
    pending.parent.mkdir(parents=True, exist_ok=True)
    pending.write_text(json.dumps({**forged, "ledger_revision": 11}) + "\n", encoding="utf-8")
    head = _git(host, "rev-parse", "HEAD")

    assert touch_set_violation(context, ["src/app.py", WIDENED_FILE], head_ref=head) == [WIDENED_FILE]


def test_a_forged_local_plan_ref_never_widens_a_flow_with_no_host_record(flow_repos):
    host, _origin = flow_repos
    _configure_identity(host)
    _git(host, "checkout", "-q", "-B", HOST_PLAN_BRANCH, "main")
    published = {**HOST_PLAN_ROW, "touch_set": [{"path": "src/app.py"}, {"path": "docs/plan.md"}]}
    with (host / HOST_PLANS).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(published) + "\n")
    _git(host, "commit", "-q", "-am", "plan")
    _git(host, "push", "-q", "origin", f"HEAD:refs/heads/{HOST_PLAN_BRANCH}")
    forged = {**HOST_PLAN_ROW, "ledger_revision": 9, "touch_set": [{"path": "src/app.py"}, {"path": WIDENED_FILE}]}
    with (host / HOST_PLANS).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(forged) + "\n")
    _git(host, "commit", "-q", "-am", "forged row")
    _git(host, "update-ref", f"refs/remotes/origin/{HOST_PLAN_BRANCH}", "HEAD")
    _git(host, "update-ref", f"refs/heads/{HOST_PLAN_BRANCH}", "HEAD")
    context = _host_context(host)

    assert _read_plan_record(str(host), "P-2-y") is None
    assert touch_set_violation(context, ["src/app.py", "docs/plan.md", WIDENED_FILE]) == [WIDENED_FILE]
