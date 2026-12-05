from __future__ import annotations

import ast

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
    "scripts/check_self_explaining.py": frozenset({"touches_added_line"}),
    "scripts/measure_deleted_why_comments.py": frozenset({"is_why_comment"}),
    "scripts/self_explaining_comments.py": frozenset({"is_checked_markdown"}),
}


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
    assert len(REMOVED_WRAPPERS) == 21
    assert sum(len(names) for names in REMOVED_WRAPPERS.values()) == 22


def test_guard_detects_a_reintroduced_wrapper() -> None:
    source = "class LedgerLock:\n    @staticmethod\n    def _supports_posix_flock() -> bool:\n        return True\n"
    assert REMOVED_WRAPPERS[f"{SANDBOX_EXECUTOR_SRC}/ledger/lock.py"] <= defined_function_names(source)
