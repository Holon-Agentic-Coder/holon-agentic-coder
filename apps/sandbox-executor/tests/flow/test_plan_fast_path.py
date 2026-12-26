from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.artefacts import PLAN_SPEC, parse_metrics, validate_artefact
from sandbox_executor.flow import FlowContext, StageStatus, run_plan_stage
from sandbox_executor.flow.stages import plan_fast_path
from sandbox_executor.flow.stages.plan_scope_guard import (
    _malformed_touch_set_bullets,
    _missing_touch_set_reason,
    _out_of_scope_touch_set_paths,
)
from sandbox_executor.flow.stages.plan_support import _synthesize_fast_path_metrics
from sandbox_executor.flow.trusted_widenings import _read_plan_record
from sandbox_executor.git import run_git
from sandbox_executor.intent_assumption_rules import default_assumptions_fields
from sandbox_executor.ledger import read_merged_rows, validate_ledger_file_unique_ids
from sandbox_executor.plan_paths import is_row_of_plan, recorded_plan_file, split_plan_branch

from tests.flow.helpers import FakeRoleAgents, _dispatch_context, _git

DEFAULT_EV = 0.9 * 40.0 + 0.5 * 10.0 - 0.3 * 1.0 - 2.0
FAST_PATH_STAGE2_BOUND_SECONDS = 5.0


def _intent_data(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        **default_assumptions_fields(),
        "slug": "fast-path-test",
        "goal": "Wire the fast path into the executor sample",
        "scope": ["apps/example/a.py", "new: apps/example/b.py"],
        "acceptance_criteria": ["The sample builds", "Tests cover the fast path"],
        "fast_plan": True,
    }
    data.update(overrides)
    return data


def _pin_ev_config(repo_dir: Path) -> None:
    # why: DEFAULT_EV assumes mu=0.5/lambda=0.3; a pinned config keeps EV assertions off the live repo file.
    config = repo_dir / "holon-config" / "metrics" / "ev_config.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps({"mu": 0.5, "lambda": 0.3}), encoding="utf-8")


def _draft(repo_dir: str = ".", **overrides: Any) -> plan_fast_path._FastPathPlanDraft:
    metrics = _synthesize_fast_path_metrics(repo_dir, plan_fast_path._FAST_PATH_METRIC_INPUTS)
    draft = plan_fast_path._FastPathPlanDraft(
        plan_id="P-1797213751-TICK-MODEL",
        plan_branch="I-fast/P-1797213751-TICK-MODEL/_",
        plan_file="plans/I-fast/P-1797213751-TICK-MODEL.md",
        intent_branch="I-fast/_",
        agent="claude-agent",
        model="claude-opus-5-5",
        goal="Wire the fast path into the executor sample",
        acceptance_criteria=("The sample builds", "Tests cover the fast path"),
        scope_paths=("apps/example/a.py", "apps/example/b.py"),
        metrics=metrics,
        entropy_budget=15.0,
    )
    return plan_fast_path._FastPathPlanDraft(**{**draft.__dict__, **overrides})


def _host_on_intent_branch(host: Path, intent_branch: str) -> None:
    _git(host, "checkout", "-q", "-B", intent_branch, "main")
    _git(host, "push", "-q", "origin", intent_branch)


def _context(host: Path, origin: Path, tmp_path: Path, intent_data: dict[str, Any], intent_branch: str) -> Any:
    agents = FakeRoleAgents(tmp_path, origin)
    return _dispatch_context(host, agents, intent_branch=intent_branch, intent_data=intent_data)


class TestEligibility:
    def test_fast_plan_with_concrete_files_is_eligible(self):
        eligibility = plan_fast_path._fast_path_eligibility(_intent_data(), False)
        assert eligibility.eligible

    def test_new_and_plain_markers_normalize_to_concrete_files(self):
        data = _intent_data(scope=["new: apps/x.py", "apps/y.py (new)"])
        assert plan_fast_path._concrete_scope_paths(data) == ("apps/x.py", "apps/y.py")

    def test_mapping_scope_entries_are_parsed(self):
        data = _intent_data(scope=[{"path": "apps/x.py"}, "apps/y.py"])
        assert plan_fast_path._concrete_scope_paths(data) == ("apps/x.py", "apps/y.py")

    def test_fast_plan_false_without_decomposition_decline_is_ineligible(self):
        eligibility = plan_fast_path._fast_path_eligibility(_intent_data(fast_plan=False), False)
        assert not eligibility.eligible
        assert "opt into the fast path" in eligibility.reason

    def test_explicit_decomposition_false_is_eligible(self):
        data = _intent_data(fast_plan=False, decomposition=False)
        assert plan_fast_path._fast_path_eligibility(data, False).eligible

    def test_decomposable_intent_without_opt_in_is_ineligible(self):
        assert not plan_fast_path._fast_path_eligibility(_intent_data(fast_plan=None), False).eligible

    def test_directory_scope_entry_is_ineligible(self):
        data = _intent_data(scope=["apps/example/"])
        eligibility = plan_fast_path._fast_path_eligibility(data, False)
        assert not eligibility.eligible
        assert "directory or glob" in eligibility.reason

    def test_glob_scope_entry_is_ineligible(self):
        data = _intent_data(scope=["apps/example/*.py"])
        assert not plan_fast_path._fast_path_eligibility(data, False).eligible

    def test_replan_feedback_is_ineligible(self):
        data = _intent_data(replan_feedback="fix the touch set")
        eligibility = plan_fast_path._fast_path_eligibility(data, False)
        assert not eligibility.eligible
        assert "re-plan" in eligibility.reason

    def test_existing_plan_branch_is_ineligible(self):
        eligibility = plan_fast_path._fast_path_eligibility(_intent_data(), True)
        assert not eligibility.eligible
        assert "adopted" in eligibility.reason

    def test_empty_scope_is_ineligible(self):
        eligibility = plan_fast_path._fast_path_eligibility(_intent_data(scope=[]), False)
        assert not eligibility.eligible
        assert "empty" in eligibility.reason


class TestSynthesis:
    def test_markdown_carries_goal_touch_set_ac_and_metrics(self):
        content = plan_fast_path._synthesize_plan_markdown(_draft())
        assert "Wire the fast path into the executor sample" in content
        assert "## Touch Set" in content
        assert "- `apps/example/a.py`" in content
        assert "- `apps/example/b.py`" in content
        assert "- The sample builds" in content
        for key in ("p_success_pred", "entropy_pred", "impact_pred", "cost_pred", "learning_value_pred", "ev_pred"):
            assert f"| {key} |" in content

    def test_markdown_passes_scope_guard_checks(self):
        draft = _draft()
        content = plan_fast_path._synthesize_plan_markdown(draft)
        row = plan_fast_path._build_fast_path_row(draft)
        assert _missing_touch_set_reason(content, row) is None
        assert _malformed_touch_set_bullets(content) == []
        assert _out_of_scope_touch_set_paths(_intent_data(), content, row) == []

    def test_markdown_reads_back_the_six_metric_keys(self, tmp_path):
        _pin_ev_config(tmp_path)
        metrics = parse_metrics(plan_fast_path._synthesize_plan_markdown(_draft(str(tmp_path))))
        assert metrics == pytest.approx(
            {
                "p_success": 0.9,
                "entropy": 1.0,
                "impact": 40.0,
                "cost": 2.0,
                "learning_value": 10.0,
                "ev": DEFAULT_EV,
            }
        )

    def test_markdown_satisfies_the_plan_artefact_spec(self, tmp_path):
        plan_file = tmp_path / "plan.md"
        plan_file.write_text(plan_fast_path._synthesize_plan_markdown(_draft()), encoding="utf-8")
        assert validate_artefact(str(plan_file), PLAN_SPEC).complete

    def test_metrics_helper_applies_the_repo_ev_config(self, flow_repos):
        host, _origin = flow_repos
        config = host / "holon-config" / "metrics" / "ev_config.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"mu": 1.0, "lambda": 0.5}), encoding="utf-8")
        metrics = _synthesize_fast_path_metrics(
            str(host),
            {"p_success": 0.5, "impact": 10.0, "learning_value": 4.0, "entropy": 2.0, "cost": 1.0},
        )
        assert metrics["ev"] == pytest.approx(0.5 * 10.0 + 1.0 * 4.0 - 0.5 * 2.0 - 1.0)


class TestPendingRow:
    def test_published_row_satisfies_plan_paths_and_stage3_reads(self, flow_repos, tmp_path):
        host, origin = flow_repos
        _host_on_intent_branch(host, "I-fast/_")
        context = _context(host, origin, tmp_path, _intent_data(), "I-fast/_")
        plan, error = plan_fast_path._publish_fast_path_plan(context, "I-fast", context.agent, context.model)
        assert error is None
        assert plan is not None

        rows = read_merged_rows(str(host / "holon-knowledge" / "ledger" / "plans.jsonl"))
        row = rows[-1]
        assert is_row_of_plan(row, plan.plan_branch)
        assert recorded_plan_file(row["plan_file"], plan.plan_branch) == plan.plan_file
        assert row["touch_set"] == [{"path": "apps/example/a.py"}, {"path": "apps/example/b.py"}]
        assert row["decomposition_decision"] == "execute"
        assert row["entropy_budget"] == 15.0
        assert row["ev"] == pytest.approx(DEFAULT_EV)
        for key in ("plan_id", "intent_branch", "agent", "model", "plan_file", "status", "created_at"):
            assert row[key]

    def test_published_branch_carries_the_plan_file_on_origin(self, flow_repos, tmp_path):
        host, origin = flow_repos
        _host_on_intent_branch(host, "I-fast/_")
        context = _context(host, origin, tmp_path, _intent_data(), "I-fast/_")
        plan, error = plan_fast_path._publish_fast_path_plan(context, "I-fast", context.agent, context.model)
        assert error is None
        assert plan is not None

        shown = run_git(["show", f"refs/remotes/origin/{plan.plan_branch}:{plan.plan_file}"], cwd=str(host)).stdout
        assert shown == plan.plan_content

    def test_plans_ledger_keeps_unique_ids_after_publish(self, flow_repos, tmp_path):
        host, origin = flow_repos
        _host_on_intent_branch(host, "I-fast/_")
        context = _context(host, origin, tmp_path, _intent_data(), "I-fast/_")
        plan, error = plan_fast_path._publish_fast_path_plan(context, "I-fast", context.agent, context.model)
        assert error is None
        assert plan is not None
        validate_ledger_file_unique_ids(
            str(host / "holon-knowledge" / "ledger" / "plans.jsonl"), id_key="plan_id", parent_key="intent_branch"
        )


class TestPlanStageIntegration:
    def _planning_flow(
        self, flow_repos: tuple[Path, Path], tmp_path: Path, intent_branch: str = "I-fast/_", **overrides: Any
    ) -> tuple[FlowContext, FakeRoleAgents]:
        host, origin = flow_repos
        agents = FakeRoleAgents(tmp_path, origin)
        # why: the fake planner's plan always touches src/app.py, so the LLM-path scope check needs that entry.
        intent_data = _intent_data(scope=["src/app.py"], **overrides)
        context = _dispatch_context(host, agents, intent_branch=intent_branch, intent_data=intent_data)
        _host_on_intent_branch(host, intent_branch)
        return context, agents

    def test_eligible_intent_completes_stage2_without_planner_dispatch(self, flow_repos, tmp_path):
        context, agents = self._planning_flow(flow_repos, tmp_path)
        result = run_plan_stage(context)
        assert result.status is StageStatus.SUCCESS
        assert agents.roles() == []
        assert context.plan_branch
        assert result.payload["plan_branch"] == context.plan_branch
        assert result.payload["metrics"]["ev"] == pytest.approx(DEFAULT_EV)

    def test_eligible_intent_completes_stage2_under_the_timing_bound(self, flow_repos, tmp_path):
        context, agents = self._planning_flow(flow_repos, tmp_path)
        started = time.monotonic()
        result = run_plan_stage(context)
        elapsed = time.monotonic() - started
        assert result.status is StageStatus.SUCCESS
        assert agents.roles() == []
        assert elapsed < FAST_PATH_STAGE2_BOUND_SECONDS, (
            f"Stage 2 fast path took {elapsed:.3f}s, bound is {FAST_PATH_STAGE2_BOUND_SECONDS}s"
        )

    def test_ineligible_intent_dispatches_the_planner(self, flow_repos, tmp_path):
        context, agents = self._planning_flow(flow_repos, tmp_path, "I-slow/_", fast_plan=False)
        result = run_plan_stage(context)
        assert result.status is StageStatus.SUCCESS
        assert agents.roles().count("planner") == 1

    def test_fast_path_failure_falls_back_to_the_planner(self, flow_repos, tmp_path, monkeypatch):
        context, agents = self._planning_flow(flow_repos, tmp_path)
        # why: a forced publication failure proves the fallback seam without simulating a real git outage.
        monkeypatch.setattr(plan_fast_path, "_publish_fast_path_plan", lambda *args, **kwargs: (None, "forced failure"))
        result = run_plan_stage(context)
        assert result.status is StageStatus.SUCCESS
        assert agents.roles().count("planner") == 1

    def test_the_accepted_fast_path_plan_records_its_touch_set_on_the_host(self, flow_repos, tmp_path):
        context, _agents = self._planning_flow(flow_repos, tmp_path)
        result = run_plan_stage(context)
        assert result.status is StageStatus.SUCCESS
        record = _read_plan_record(context.target_worktree, split_plan_branch(str(context.plan_branch))[1])
        assert record is not None and record.accepted
        assert record.widened == ()

    def test_a_refused_planner_plan_records_no_touch_set(self, flow_repos, tmp_path):
        context, _agents = self._planning_flow(flow_repos, tmp_path, "I-slow/_", fast_plan=False)
        context.intent_data["scope"] = ["docs/x.md"]
        result = run_plan_stage(context)
        assert result.status is StageStatus.FAILED
        trust_dir = Path(os.environ["HOME"]) / ".holon" / "flow-trust"
        assert not trust_dir.exists() or [name for name in os.listdir(trust_dir) if name.endswith(".json")] == []
