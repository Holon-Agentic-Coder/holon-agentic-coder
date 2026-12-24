from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import check_shallow_wrappers

SANDBOX_EXECUTOR_SRC = "apps/sandbox-executor/src/sandbox_executor"

REMOVED_WRAPPERS: dict[str, frozenset[str]] = {
    f"{SANDBOX_EXECUTOR_SRC}/calibration_self_check.py": frozenset({"_has_unresolved_execution_failure"}),
    f"{SANDBOX_EXECUTOR_SRC}/cli/commands/execute.py": frozenset({"_intent_slug"}),
    f"{SANDBOX_EXECUTOR_SRC}/decomposition_rule.py": frozenset({"_normalise_heading"}),
    f"{SANDBOX_EXECUTOR_SRC}/entrypoint/test_failure_record.py": frozenset({"_summary_line"}),
    f"{SANDBOX_EXECUTOR_SRC}/execution_notes_format.py": frozenset({"_is_safe_segment"}),
    f"{SANDBOX_EXECUTOR_SRC}/flow/admission_decision.py": frozenset({"_provenance_of"}),
    f"{SANDBOX_EXECUTOR_SRC}/flow/calibrate_staleness.py": frozenset({"_is_bookkeeping_commit"}),
    f"{SANDBOX_EXECUTOR_SRC}/flow/github/ci_failure_detail.py": frozenset({"_is_timing_gate_step"}),
    f"{SANDBOX_EXECUTOR_SRC}/flow/in_flight.py": frozenset({"_pull_request_ref"}),
    f"{SANDBOX_EXECUTOR_SRC}/flow/process_reaper.py": frozenset({"_alive"}),
    f"{SANDBOX_EXECUTOR_SRC}/flow/review/ci_failure_routing.py": frozenset({"_infra_step"}),
    f"{SANDBOX_EXECUTOR_SRC}/flow/review/fixed_run_failures.py": frozenset({"_detail_lookup", "_log_lookup"}),
    f"{SANDBOX_EXECUTOR_SRC}/flow/review/main_baseline_guard.py": frozenset({"_path_token"}),
    f"{SANDBOX_EXECUTOR_SRC}/flow/unrecorded_branch_adoption.py": frozenset({"_commit_sha"}),
    f"{SANDBOX_EXECUTOR_SRC}/ledger/lock.py": frozenset({"_supports_posix_flock"}),
    f"{SANDBOX_EXECUTOR_SRC}/review_report.py": frozenset({"_ci_word"}),
    f"{SANDBOX_EXECUTOR_SRC}/review_target.py": frozenset({"_base_ref"}),
    "scripts/check_commit_trailers.py": frozenset({"is_comment_line"}),
    "scripts/check_ledger_rows_append_only.py": frozenset({"_has_other_raw_row"}),
    "scripts/check_self_explaining.py": frozenset({"is_docstring", "spans_any_line", "to_dict", "touches_added_line"}),
    "scripts/check_stage3_unmeasured_streak.py": frozenset({"rows_oldest_first"}),
    "scripts/ci_capacity_rerun.py": frozenset({"_job_names"}),
    "scripts/ci_durations_collect.py": frozenset({"seconds_between"}),
    "scripts/ci_merge_push_gate.py": frozenset({"changed_paths"}),
    "scripts/ci_timing_gate.py": frozenset({"github_fetcher"}),
    "scripts/ci_timing_noise.py": frozenset({"with_reason"}),
    "scripts/flow_log_queue_stats.py": frozenset({"warn_unlistable", "warn_unreadable"}),
    "scripts/macos_relevance_judgement.py": frozenset({"printable"}),
    "scripts/measure_deleted_why_comments.py": frozenset({"is_why_comment"}),
    "scripts/module_budget_config.py": frozenset({"is_excluded", "limit_for"}),
    "scripts/self_explaining_comments.py": frozenset({"comment_body", "is_checked_markdown"}),
}
SCRIPTS_ROOT = check_shallow_wrappers.REPO_ROOT / "scripts"
SCRIPT_FILE_ENTRY_POINTS = (
    "check_module_budgets",
    "check_self_explaining",
    "check_stage3_unmeasured_streak",
    "ci_timing_gate",
    "flow_log_queue_stats",
    "measure_ci_head_durations",
    "measure_deleted_why_comments",
)
MODULE_ENTRY_POINTS = (
    *SCRIPT_FILE_ENTRY_POINTS,
    "check_ledger_rows_append_only",
    "ci_bookkeeping_gate",
    "ci_capacity_rerun",
    "ci_durations",
    "macos_relevance",
)


def defined_function_names(source: str) -> set[str]:
    return {
        node.name for node in ast.walk(ast.parse(source)) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    }


@pytest.mark.parametrize(
    ("relative_path", "removed_names"), sorted(REMOVED_WRAPPERS.items()), ids=sorted(REMOVED_WRAPPERS)
)
def test_inlined_wrapper_is_not_defined_again(relative_path: str, removed_names: frozenset[str]) -> None:
    module_path = check_shallow_wrappers.REPO_ROOT / relative_path
    assert module_path.is_file()
    reintroduced = removed_names & defined_function_names(module_path.read_text(encoding="utf-8"))
    assert reintroduced == set()


def test_guard_covers_every_inlined_wrapper() -> None:
    assert len(REMOVED_WRAPPERS) == 31
    assert sum(len(names) for names in REMOVED_WRAPPERS.values()) == 38


def test_guard_detects_a_reintroduced_wrapper() -> None:
    source = "class LedgerLock:\n    @staticmethod\n    def _supports_posix_flock() -> bool:\n        return True\n"
    assert REMOVED_WRAPPERS[f"{SANDBOX_EXECUTOR_SRC}/ledger/lock.py"] <= defined_function_names(source)


def test_scripts_hold_no_shallow_wrapper() -> None:
    files_scanned, _, findings = check_shallow_wrappers.scan_directory(SCRIPTS_ROOT)

    assert [f"{finding.path}:{finding.lineno} {finding.name}" for finding in findings] == []
    assert files_scanned >= 50


@pytest.mark.parametrize(
    ("name", "as_module"),
    [*((name, False) for name in SCRIPT_FILE_ENTRY_POINTS), *((name, True) for name in MODULE_ENTRY_POINTS)],
)
def test_script_entry_point_starts(name: str, as_module: bool, tmp_path: Path) -> None:
    target = ["-m", f"scripts.{name}"] if as_module else [str(SCRIPTS_ROOT / f"{name}.py")]
    working_directory = check_shallow_wrappers.REPO_ROOT if as_module else tmp_path
    # why: a child must not read an event, use a token or write to a CI output file of the job that runs the tests
    environ = {key: value for key, value in os.environ.items() if key != "PYTHONPATH" and not key.startswith("GITHUB_")}

    child = subprocess.run(
        [sys.executable, *target, "--help"],
        cwd=working_directory,
        env=environ,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert child.returncode == 0, child.stderr
