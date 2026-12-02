import pathlib
import unittest
from unittest.mock import patch

from sandbox_executor.budgets import BudgetBreach
from sandbox_executor.plan_attempt import PLAN_FAILURE_DETAIL_REL
from sandbox_executor.quota_park import read_quota_stop
from sandbox_executor.turns import TurnResult

from tests.test_planner import API_ERROR_LINE, VALID_PLAN, _PlannerHarness, stdout_only, write_file

ANTIGRAVITY_QUOTA = "error: Individual quota reached\nAGY_ERROR: RESOURCE_EXHAUSTED (code 429)\nResets in 1h45m23s."
CLAUDE_SPEND_LIMIT = "You've hit your monthly spend limit"


def stderr_only(stderr, returncode):
    return lambda cmd, watch_path: TurnResult(returncode=returncode, stderr=stderr)


@patch.dict("os.environ", {"HOLON_AGENT_KEY": "dummy"})
class TestPlannerQuotaClassification(unittest.TestCase):
    def harness(self, turns, **kwargs):
        h = _PlannerHarness(self, turns, **kwargs).run()
        self.addCleanup(h.cleanup)
        return h

    def failure_detail(self, h):
        return (pathlib.Path(h.repo_dir) / PLAN_FAILURE_DETAIL_REL).read_text()

    def test_antigravity_resource_exhausted_names_the_quota_reset(self):
        h = self.harness([stderr_only(ANTIGRAVITY_QUOTA, returncode=3)])
        self.assertEqual(h.exit_code, 1)
        detail = self.failure_detail(h)
        self.assertRegex(detail, r"^the planner agent exited with code 3 \(quota \(resets \S+Z\)\)$")
        stop = read_quota_stop(f"Plan stage failed: {detail} (planner agent exited with code 1)")
        self.assertIsNotNone(stop)
        self.assertIsNotNone(stop.reset_at)
        self.assertNotIn("empty or invalid plan", h.stderr)
        self.assertEqual(list((pathlib.Path(h.repo_dir) / "plans").rglob("P-*.md")), [])
        self.assertEqual(h.ledger_lines("plans.jsonl"), [])
        self.assertFalse(h.committed())

    def test_claude_monthly_spend_limit_reports_bare_quota(self):
        h = self.harness([stderr_only(CLAUDE_SPEND_LIMIT, returncode=1)])
        self.assertEqual(h.exit_code, 1)
        detail = self.failure_detail(h)
        self.assertEqual(detail.strip(), "the planner agent exited with code 1 (quota)")
        stop = read_quota_stop(detail)
        self.assertIsNotNone(stop)
        self.assertIsNone(stop.reset_at)

    def test_api_error_still_reports_the_api_failure(self):
        h = self.harness([stdout_only(API_ERROR_LINE, returncode=1)])
        self.assertEqual(h.exit_code, 1)
        self.assertIn("API call failed", h.stderr)
        self.assertIsNone(read_quota_stop(self.failure_detail(h)))

    def test_budget_breach_keeps_its_budget_message(self):
        stage_breach = BudgetBreach("plan", "stage", 2100, 2100)
        h = self.harness(
            [write_file(None, returncode=-15, breach=stage_breach, stdout=ANTIGRAVITY_QUOTA)],
            env={"HOLON_STAGE_BUDGET_SECONDS": "0.000001"},
        )
        self.assertEqual(h.exit_code, 1)
        self.assertIn("the plan is not usable", h.stderr)
        self.assertEqual(len(h.ledger_lines("executions.jsonl")), 1)

    def test_usable_plan_with_a_quota_exit_still_succeeds(self):
        h = self.harness([write_file(VALID_PLAN, returncode=3, stdout=ANTIGRAVITY_QUOTA)])
        self.assertEqual(h.exit_code, 0, h.stderr)
        self.assertEqual(len(h.ledger_lines("plans.jsonl")), 1)
        self.assertTrue(h.committed())
