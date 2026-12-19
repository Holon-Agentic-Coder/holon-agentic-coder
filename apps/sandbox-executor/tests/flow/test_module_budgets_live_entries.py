from __future__ import annotations

import json

from scripts.check_module_budgets import (
    DEFAULT_CONFIG,
    main,
    module_line_counts,
    override_warnings,
    ratchet_notices,
    tracked_modules,
)
from scripts.module_budget_config import parse_config

SPLIT_MODULES = (
    "apps/sandbox-executor/src/sandbox_executor/agent_runner.py",
    "apps/sandbox-executor/src/sandbox_executor/review_report.py",
)
KEPT_OVERRIDE = "apps/sandbox-executor/src/sandbox_executor/preflight.py"
PRUNED_OVERRIDES = (
    "apps/sandbox-executor/src/sandbox_executor/agent_defaults.py",
    "apps/sandbox-executor/src/sandbox_executor/calibration.py",
    "apps/sandbox-executor/src/sandbox_executor/e2e_harness.py",
    "apps/sandbox-executor/src/sandbox_executor/entrypoint/executor/run.py",
    "apps/sandbox-executor/src/sandbox_executor/entrypoint/planner.py",
    "apps/sandbox-executor/src/sandbox_executor/entrypoint/review_loop.py",
    "apps/sandbox-executor/src/sandbox_executor/env_registry.py",
    "apps/sandbox-executor/src/sandbox_executor/flow/__init__.py",
    "apps/sandbox-executor/src/sandbox_executor/flow/pipeline.py",
    "apps/sandbox-executor/src/sandbox_executor/flow/review/loop.py",
    "apps/sandbox-executor/src/sandbox_executor/flow/stages/execute.py",
    "apps/sandbox-executor/src/sandbox_executor/git.py",
    "apps/sandbox-executor/src/sandbox_executor/git_flow.py",
    "apps/sandbox-executor/src/sandbox_executor/ledger/rows.py",
    "apps/sandbox-executor/src/sandbox_executor/local_llm.py",
    "apps/sandbox-executor/src/sandbox_executor/redaction.py",
    "apps/sandbox-executor/src/sandbox_executor/review_ensemble.py",
    "apps/sandbox-executor/src/sandbox_executor/scaffold.py",
    "apps/sandbox-executor/src/sandbox_executor/turns.py",
    "scripts/ci_timing_gate.py",
    "scripts/ci_timing_noise.py",
)
REPOSITORY_ROOT = DEFAULT_CONFIG.parents[2]


def _live_config() -> dict:
    return json.loads(DEFAULT_CONFIG.read_text(encoding="utf-8"))


def test_split_modules_carry_no_stale_override() -> None:
    overrides = _live_config()["overrides"]

    assert all(module not in overrides for module in SPLIT_MODULES)
    assert KEPT_OVERRIDE in overrides


def test_split_modules_are_within_the_default_limit() -> None:
    default_max_lines = _live_config()["default_max_lines"]

    counts, errors = module_line_counts(REPOSITORY_ROOT, SPLIT_MODULES)

    assert errors == []
    assert set(counts) == set(SPLIT_MODULES)
    assert all(count <= default_max_lines for count in counts.values())


def test_live_budget_check_passes_without_the_two_entries() -> None:
    assert main(["--base", "none"]) == 0


def test_pruned_overrides_are_absent_from_the_live_configuration() -> None:
    overrides = _live_config()["overrides"]

    assert [module for module in PRUNED_OVERRIDES if module in overrides] == []


def test_every_remaining_override_equals_its_module_line_count_above_the_default() -> None:
    live_config = _live_config()
    overrides = live_config["overrides"]

    counts, errors = module_line_counts(REPOSITORY_ROOT, overrides)

    assert errors == []
    assert counts == overrides
    assert all(limit > live_config["default_max_lines"] for limit in overrides.values())


def test_live_configuration_has_no_ratchet_notice_or_override_warning() -> None:
    config = parse_config(DEFAULT_CONFIG.read_text(encoding="utf-8"))
    discovered, _ = tracked_modules(REPOSITORY_ROOT)

    counts, errors = module_line_counts(REPOSITORY_ROOT, discovered)

    assert errors == []
    assert ratchet_notices(counts, config) == []
    assert override_warnings(counts, config, discovered) == []
