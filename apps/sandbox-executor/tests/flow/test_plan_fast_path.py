from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.artefacts import parse_metrics
from sandbox_executor.flow import FlowContext, StageStatus, run_intent_stage, run_plan_stage
from sandbox_executor.flow.git_refs import _git_show_text
from sandbox_executor.flow.stages import plan as plan_stage_module
from sandbox_executor.flow.stages import plan_scope_guard
from sandbox_executor.flow.stages.plan_fast_path import (
    _build_fast_path_plan_markdown,
    _build_fast_path_plan_row,
    _fast_path_is_eligible,
)
from sandbox_executor.intent_assumption_rules import default_assumptions_fields
from sandbox_executor.plan_paths import is_row_of_plan, recorded_plan_file

from tests.flow.helpers import FakeRoleAgents, _dispatch_context, _git, _ledger_rows

FAST_INTENT_DATA = {
    **default_assumptions_fields(),
    "slug": "fast-path-demo",
    "title": "Fast path demo",
    "goal": "Update src/app.py so the smoke test passes",
    "scope": ["src/app.py"],
    "acceptance_criteria": ["The smoke test passes"],
    "labels": ["flow"],
    "fast_plan": True,
}
PLAN_ID = "P-1700000000-CLA-CO5.5"
INTENT_PREFIX = "I-1700000000-fast-path-demo"


def _row_context() -> FlowContext:
    return FlowContext(
        intent_data=json.loads(json.dumps(FAST_INTENT_DATA)),
        intent_branch=f"{INTENT_PREFIX}/_",
        agent="claude-agent",
        model="claude-opus-5-5",
    )


@pytest.fixture
def dispatch_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    real_dispatch = plan_stage_module._dispatch_role

    def counting_dispatch(context: Any, role: str, *args: Any, **kwargs: Any) -> int:
        calls.append(role)
        return real_dispatch(context, role, *args, **kwargs)

    monkeypatch.setattr(plan_stage_module, "_dispatch_role", counting_dispatch)
    return calls


def _start_stage1(host: Path, agents: FakeRoleAgents, intent_data: dict[str, Any]) -> Any:
    ctx = _dispatch_context(host, agents, intent_data=intent_data)
    result = run_intent_stage(ctx)
    assert result.status == StageStatus.SUCCESS, result.error
    agents.calls.clear()
    return ctx


class TestFastPathEligibility:
    def test_fast_plan_with_concrete_file_scope_is_eligible(self):
        assert _fast_path_is_eligible({"scope": ["src/app.py"], "fast_plan": True}) is True

    def test_explicit_false_decomposition_with_file_scope_is_eligible(self):
        assert _fast_path_is_eligible({"scope": ["src/app.py"], "decomposition": False}) is True

    @pytest.mark.parametrize("decomposition", [None, 0, ""])
    def test_falsy_non_false_decomposition_is_not_an_opt_in(self, decomposition):
        intent = {"scope": ["src/app.py"], "fast_plan": False, "decomposition": decomposition}
        assert _fast_path_is_eligible(intent) is False

    def test_existing_directory_scope_is_ineligible_when_worktree_is_known(self, tmp_path):
        (tmp_path / "src").mkdir()
        assert _fast_path_is_eligible({"scope": ["src"], "fast_plan": True}, str(tmp_path)) is False

    def test_directory_scope_is_ineligible(self):
        assert _fast_path_is_eligible({"scope": ["src/"], "fast_plan": True}) is False

    @pytest.mark.parametrize("scope", [["src/*.py"], ["src/**"], ["src/?.py"], ["src/[ab].py"], ["src/{a,b}.py"]])
    def test_glob_scope_is_ineligible(self, scope):
        assert _fast_path_is_eligible({"scope": scope, "fast_plan": True}) is False

    @pytest.mark.parametrize("scope", [[], None, "src/app.py", [""], [None]])
    def test_empty_or_malformed_scope_is_ineligible(self, scope):
        assert _fast_path_is_eligible({"scope": scope, "fast_plan": True}) is False

    def test_missing_scope_is_ineligible(self):
        assert _fast_path_is_eligible({"fast_plan": True}) is False

    def test_fast_plan_false_without_decomposition_is_ineligible(self):
        assert _fast_path_is_eligible({"scope": ["src/app.py"], "fast_plan": False}) is False

    def test_replan_feedback_is_ineligible(self):
        intent = {"scope": ["src/app.py"], "fast_plan": True, "replan_feedback": "  shrink the plan  "}
        assert _fast_path_is_eligible(intent) is False

    @pytest.mark.parametrize(
        "intent",
        [
            {"scope": ["src/app.py"], "fast_plan": True, "decomposition": True},
            {"scope": ["src/app.py"], "fast_plan": True, "sub_intents": [{"slug": "child"}]},
            {"scope": ["src/app.py"], "decomposition": False, "sub_intents": [{"slug": "child"}]},
        ],
    )
    def test_decomposable_intent_is_ineligible(self, intent):
        assert _fast_path_is_eligible(intent) is False


class TestFastPathPlanMarkdown:
    def test_two_calls_are_byte_identical(self):
        first = _build_fast_path_plan_markdown(FAST_INTENT_DATA, PLAN_ID)
        assert _build_fast_path_plan_markdown(FAST_INTENT_DATA, PLAN_ID) == first

    def test_markdown_carries_goal_criteria_touch_set_and_metrics(self):
        markdown = _build_fast_path_plan_markdown(FAST_INTENT_DATA, PLAN_ID)
        assert f"# Plan for {FAST_INTENT_DATA['title']}" in markdown
        assert f"- **Plan ID:** {PLAN_ID}" in markdown
        assert FAST_INTENT_DATA["goal"] in markdown
        assert "- The smoke test passes" in markdown
        assert "## Touch Set" in markdown
        assert "- `src/app.py`" in markdown
        metrics = parse_metrics(markdown)
        assert {"p_success", "entropy", "impact", "cost", "learning_value", "ev"} <= set(metrics)

    def test_markdown_is_accepted_by_the_plan_scope_guard(self):
        markdown = _build_fast_path_plan_markdown(FAST_INTENT_DATA, PLAN_ID)
        row = _build_fast_path_plan_row(_row_context(), INTENT_PREFIX, PLAN_ID)
        assert plan_scope_guard._missing_touch_set_reason(markdown, row) is None
        assert plan_scope_guard._malformed_touch_set_bullets(markdown) == []
        assert plan_scope_guard._out_of_scope_touch_set_paths(FAST_INTENT_DATA, markdown, row) == []


class TestFastPathPlanRow:
    def test_row_matches_the_plan_branch_and_file_contract(self):
        row = _build_fast_path_plan_row(_row_context(), INTENT_PREFIX, PLAN_ID)
        plan_branch = f"{INTENT_PREFIX}/{PLAN_ID}/_"
        assert is_row_of_plan(row, plan_branch) is True
        assert row["intent_branch"] == f"{INTENT_PREFIX}/_"
        assert row["plan_file"] == f"plans/{INTENT_PREFIX}/{PLAN_ID}.md"
        assert recorded_plan_file(row["plan_file"], plan_branch) == row["plan_file"]
        assert row["touch_set"] == [{"path": "src/app.py"}]
        assert row["status"] == "proposed"
        assert row["created_at"].endswith("Z")
        assert {"p_success", "entropy", "impact", "cost", "learning_value", "ev"} <= set(row)

    def test_row_is_not_a_row_of_another_plan_branch(self):
        row = _build_fast_path_plan_row(_row_context(), INTENT_PREFIX, PLAN_ID)
        assert is_row_of_plan(row, f"{INTENT_PREFIX}/P-1700000001-CLA-CO5.5/_") is False


class TestPlanStageFastPathIntegration:
    def test_eligible_intent_completes_stage2_with_zero_planner_dispatches(self, flow_repos, dispatch_calls):
        host, origin = flow_repos
        agents = FakeRoleAgents(host, origin)
        ctx = _start_stage1(host, agents, FAST_INTENT_DATA)

        result = run_plan_stage(ctx)

        assert result.status == StageStatus.SUCCESS, result.error
        assert dispatch_calls == []
        assert agents.roles() == []
        plan_branch = ctx.plan_branch
        intent_prefix = str(ctx.intent_branch).removesuffix("/_")
        assert plan_branch is not None and plan_branch.startswith(f"{intent_prefix}/P-")
        plan_ref = f"refs/remotes/origin/{plan_branch}"
        rows = [r for r in _ledger_rows(host, plan_ref, "plans.jsonl") if is_row_of_plan(r, plan_branch)]
        assert len(rows) == 1
        row = rows[-1]
        assert row["plan_file"] == recorded_plan_file(row["plan_file"], plan_branch)
        assert row["touch_set"] == [{"path": "src/app.py"}]
        assert row["ev"] == pytest.approx(36.2)
        pending = _git(host, "ls-tree", "-r", "--name-only", plan_ref, "--", "holon-knowledge/ledger/pending/plans/")
        assert pending.startswith("holon-knowledge/ledger/pending/plans/")
        canonical = _git_show_text(str(host), plan_ref, "holon-knowledge/ledger/plans.jsonl")
        assert canonical == ""
        assert "## Touch Set" in (_git_show_text(str(host), plan_ref, row["plan_file"]) or "")

    def test_ineligible_intent_still_dispatches_the_planner(self, flow_repos, dispatch_calls):
        host, origin = flow_repos
        agents = FakeRoleAgents(host, origin)
        ctx = _start_stage1(host, agents, json.loads(json.dumps(FAST_INTENT_DATA)) | {"fast_plan": False})

        result = run_plan_stage(ctx)

        assert result.status == StageStatus.SUCCESS, result.error
        assert dispatch_calls == ["planner"]
        assert agents.roles() == ["planner"]
        assert ctx.plan_branch is not None and ctx.plan_branch != ""

    def test_synthesis_failure_fails_the_stage_without_dispatch(self, flow_repos, monkeypatch, dispatch_calls):
        host, origin = flow_repos
        agents = FakeRoleAgents(host, origin)
        ctx = _start_stage1(host, agents, FAST_INTENT_DATA)
        monkeypatch.setattr(
            plan_stage_module, "_synthesize_fast_path_plan", lambda *_a, **_kw: ("", "simulated synthesis failure")
        )

        result = run_plan_stage(ctx)

        assert result.status == StageStatus.FAILED
        assert "Plan fast path failed" in (result.error or "")
        assert "simulated synthesis failure" in (result.error or "")
        assert dispatch_calls == []
        assert agents.roles() == []
