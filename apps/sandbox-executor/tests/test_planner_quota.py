import pathlib
import re

import pytest
from sandbox_executor.budgets import BudgetBreach
from sandbox_executor.plan_attempt import PLAN_FAILURE_DETAIL_REL
from sandbox_executor.quota_park import read_quota_stop
from sandbox_executor.turns import TurnResult

from tests.test_planner import API_ERROR_LINE, VALID_PLAN, _PlannerHarness, stdout_only, write_file

ANTIGRAVITY_QUOTA = "error: Individual quota reached\nAGY_ERROR: RESOURCE_EXHAUSTED (code 429)\nResets in 1h45m23s."
CLAUDE_SPEND_LIMIT = "You've hit your monthly spend limit"


def stderr_only(stderr, returncode):
    return lambda cmd, watch_path: TurnResult(returncode=returncode, stderr=stderr)


class _AssertAdapter:
    def assertTrue(self, expr: object, msg: str = "") -> None:
        assert expr, msg


@pytest.fixture
def run_planner_harness(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HOLON_AGENT_KEY", "dummy")
    created: list[_PlannerHarness] = []

    def harness(turns, **kwargs):
        h = _PlannerHarness(_AssertAdapter(), turns, **kwargs).run()
        created.append(h)
        return h

    try:
        yield harness
    finally:
        for h in reversed(created):
            h.cleanup()


def _failure_detail(h) -> str:
    return (pathlib.Path(h.repo_dir) / PLAN_FAILURE_DETAIL_REL).read_text()


def test_antigravity_resource_exhausted_names_the_quota_reset(run_planner_harness) -> None:
    h = run_planner_harness([stderr_only(ANTIGRAVITY_QUOTA, returncode=3)])
    assert h.exit_code == 1
    detail = _failure_detail(h)
    assert re.search(r"^the planner agent exited with code 3 \(quota \(resets \S+Z\): account-wide\)$", detail)
    stop = read_quota_stop(f"Plan stage failed: {detail} (planner agent exited with code 1)")
    assert stop is not None
    assert stop.reset_at is not None
    assert stop.account_wide
    assert "empty or invalid plan" not in h.stderr
    assert list((pathlib.Path(h.repo_dir) / "plans").rglob("P-*.md")) == []
    assert h.ledger_lines("plans.jsonl") == []
    assert not h.committed()


def test_claude_monthly_spend_limit_reports_bare_quota(run_planner_harness) -> None:
    h = run_planner_harness([stderr_only(CLAUDE_SPEND_LIMIT, returncode=1)])
    assert h.exit_code == 1
    detail = _failure_detail(h)
    assert detail.strip() == "the planner agent exited with code 1 (quota)"
    stop = read_quota_stop(detail)
    assert stop is not None
    assert stop.reset_at is None


def test_api_error_still_reports_the_api_failure(run_planner_harness) -> None:
    h = run_planner_harness([stdout_only(API_ERROR_LINE, returncode=1)])
    assert h.exit_code == 1
    assert "API call failed" in h.stderr
    assert read_quota_stop(_failure_detail(h)) is None


def test_budget_breach_keeps_its_budget_message(run_planner_harness) -> None:
    stage_breach = BudgetBreach("plan", "stage", 2100, 2100)
    h = run_planner_harness(
        [write_file(None, returncode=-15, breach=stage_breach, stdout=ANTIGRAVITY_QUOTA)],
        env={"HOLON_STAGE_BUDGET_SECONDS": "0.000001"},
    )
    assert h.exit_code == 1
    assert "the plan is not usable" in h.stderr
    assert len(h.ledger_lines("executions.jsonl")) == 1


def test_usable_plan_with_a_quota_exit_still_succeeds(run_planner_harness) -> None:
    h = run_planner_harness([write_file(VALID_PLAN, returncode=3, stdout=ANTIGRAVITY_QUOTA)])
    assert h.exit_code == 0, h.stderr
    assert len(h.ledger_lines("plans.jsonl")) == 1
    assert h.committed()
