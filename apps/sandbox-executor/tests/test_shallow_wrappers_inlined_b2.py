from __future__ import annotations

import ast
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SRC_PACKAGE = "apps/sandbox-executor/src/sandbox_executor"

REMOVED_WRAPPERS_BY_MODULE = {
    f"{SRC_PACKAGE}/cli/commands/discovery.py": "_is_command_module",
    f"{SRC_PACKAGE}/entrypoint/review_verification.py": "_combine_stderr_before_stdout",
    f"{SRC_PACKAGE}/flow/calibrate_rerun.py": "_found_current_report",
    f"{SRC_PACKAGE}/flow/git_refs.py": "_best_effort_sync_local_refs",
    f"{SRC_PACKAGE}/flow/github/token_scopes.py": "_parse_oauth_scopes_header",
    f"{SRC_PACKAGE}/flow/review/ledger_commit.py": "_is_ledger_commit_suppressed",
    f"{SRC_PACKAGE}/flow/review/sync_scope.py": "_approval_recorded",
    f"{SRC_PACKAGE}/flow/stage_conflicts.py": "_upstream_conflicting",
    f"{SRC_PACKAGE}/flow/stages/decomposition_summary.py": "_child_location",
    f"{SRC_PACKAGE}/knowledge/wisdom.py": "_executions_ledger_of",
    "scripts/ci_timing_noise.py": "printable_test_id",
}
REMOVED_WRAPPER_NAMES = frozenset(REMOVED_WRAPPERS_BY_MODULE.values())


def defined_function_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return {node.name for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}


@pytest.mark.parametrize("module_path", sorted(REMOVED_WRAPPERS_BY_MODULE))
def test_inlined_wrapper_is_not_redefined(module_path: str) -> None:
    module_file = REPO_ROOT / module_path
    assert module_file.is_file()
    assert defined_function_names(module_file).isdisjoint(REMOVED_WRAPPER_NAMES)


def test_guard_covers_eleven_distinct_wrappers() -> None:
    assert len(REMOVED_WRAPPERS_BY_MODULE) == 11
    assert len(REMOVED_WRAPPER_NAMES) == 11
