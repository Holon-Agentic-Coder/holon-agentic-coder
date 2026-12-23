from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from sandbox_executor.cli.commands._flow_amend_record import amendment_row, record_amendment_row
from sandbox_executor.entrypoint.planner_run import load_intent_data
from sandbox_executor.flow import FlowContext, StageStatus, run_intent_stage, run_plan_stage
from sandbox_executor.flow.stages.plan_resume import _intent_scope_mismatch, _recorded_intent_row
from sandbox_executor.flow.stages.plan_scope_guard import _PLAN_SCOPE_MISMATCH
from sandbox_executor.intent_assumption_rules import default_assumptions_fields
from sandbox_executor.ledger import read_merged_rows_at_ref

from tests.flow.helpers import FakeRoleAgents, _dispatch_context, _git

_ORIGINAL_SCOPE = ["src/app.py"]
_AMENDED_SCOPE = ["src/app.py", "src/extra.py"]


def _user_fields(scope: list[str]) -> dict[str, Any]:
    return {
        **default_assumptions_fields(),
        "slug": "amended-scope-resume",
        "goal": "Update app and extra",
        "scope": scope,
        "labels": ["flow"],
    }


def _after_recorded_amendment(host: Path, origin: Path, tmp_path: Path) -> tuple[FlowContext, str]:
    ctx = _dispatch_context(host, FakeRoleAgents(tmp_path, origin), intent_data=_user_fields(_ORIGINAL_SCOPE))
    assert run_intent_stage(ctx).status == StageStatus.SUCCESS
    row = amendment_row(ctx.intent_branch, ctx.intent_data, _user_fields(_AMENDED_SCOPE), "2026-12-18T00:00:00Z")
    record_amendment_row(ctx, row)
    ctx.intent_data["scope"] = list(_AMENDED_SCOPE)
    return ctx, ctx.intent_branch.removesuffix("/_")


def test_plan_stage_lookup_returns_the_amendment_row(flow_repos, tmp_path):
    host, origin = flow_repos
    ctx, intent_prefix = _after_recorded_amendment(host, origin, tmp_path)

    recorded = _recorded_intent_row(str(host), ctx.intent_branch, intent_prefix)

    assert recorded is not None
    assert recorded["status"] == "amended"
    assert recorded["scope"] == _AMENDED_SCOPE
    assert recorded["scope_widening"] == [
        {"path": "src/extra.py", "reason": "the amendment adds the path to the intent scope", "stage": "amendment"}
    ]


def test_planner_intent_lookup_returns_the_amended_scope(flow_repos, tmp_path):
    host, origin = flow_repos
    ctx, intent_prefix = _after_recorded_amendment(host, origin, tmp_path)
    planner_checkout = tmp_path / "planner-checkout"
    subprocess.run(["git", "clone", "-q", str(origin), str(planner_checkout)], check=True, capture_output=True)
    _git(planner_checkout, "checkout", "-q", ctx.intent_branch)

    intent_row = load_intent_data(str(planner_checkout), intent_prefix)

    assert intent_row["status"] == "amended"
    assert intent_row["scope"] == _AMENDED_SCOPE
    assert intent_row["branch"] == intent_prefix


def test_amended_scope_passes_the_divergence_check_and_plans(flow_repos, tmp_path):
    host, origin = flow_repos
    ctx, intent_prefix = _after_recorded_amendment(host, origin, tmp_path)

    assert _intent_scope_mismatch(ctx, intent_prefix) is None
    assert run_plan_stage(ctx).status == StageStatus.SUCCESS


def test_amendment_creates_no_branch_and_keeps_the_original_row(flow_repos, tmp_path):
    host, origin = flow_repos
    ctx, intent_prefix = _after_recorded_amendment(host, origin, tmp_path)

    branches = _git(origin, "for-each-ref", "--format=%(refname:short)", "refs/heads/").splitlines()
    origin_rows = read_merged_rows_at_ref(str(origin), f"refs/heads/{ctx.intent_branch}", "intents.jsonl")
    rows = [row for row in origin_rows if row.get("branch") == intent_prefix]

    assert sorted(branches) == sorted(["main", ctx.intent_branch])
    assert [row["status"] for row in rows] == ["proposed", "amended"]
    assert rows[0]["scope"] == _ORIGINAL_SCOPE


def test_still_different_scope_names_amend_intent_without_fresh_intent_advice(flow_repos, tmp_path):
    host, origin = flow_repos
    ctx, intent_prefix = _after_recorded_amendment(host, origin, tmp_path)
    ctx.intent_data["scope"] = ["src/app.py", "src/other.py"]

    mismatch = _intent_scope_mismatch(ctx, intent_prefix)

    assert mismatch is not None
    message, payload = mismatch
    assert payload["failure_reason"] == _PLAN_SCOPE_MISMATCH
    assert payload["recorded_intent_scope"] == _AMENDED_SCOPE
    assert "--amend-intent" in message
    assert "--checkpoint" in message
    assert "src/other.py" in message
    assert "fresh Stage 1" not in message
    assert "Stage 1" not in message
