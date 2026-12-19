from __future__ import annotations

import json

from scripts.check_module_budgets import DEFAULT_CONFIG, main, module_line_counts

SPLIT_MODULES = (
    "apps/sandbox-executor/src/sandbox_executor/agent_runner.py",
    "apps/sandbox-executor/src/sandbox_executor/review_report.py",
)
KEPT_OVERRIDE = "apps/sandbox-executor/src/sandbox_executor/review_ensemble.py"
REPOSITORY_ROOT = DEFAULT_CONFIG.parents[2]


def _live_config() -> dict:
    return json.loads(DEFAULT_CONFIG.read_text(encoding="utf-8"))


def test_split_modules_carry_no_stale_override() -> None:
    overrides = _live_config()["overrides"]

    assert [module for module in SPLIT_MODULES if module in overrides] == []
    assert KEPT_OVERRIDE in overrides


def test_split_modules_are_within_the_default_limit() -> None:
    default_max_lines = _live_config()["default_max_lines"]

    counts, errors = module_line_counts(REPOSITORY_ROOT, SPLIT_MODULES)

    assert errors == []
    assert set(counts) == set(SPLIT_MODULES)
    assert all(count <= default_max_lines for count in counts.values()), counts


def test_live_budget_check_passes_without_the_two_entries() -> None:
    assert main(["--base", "none"]) == 0
