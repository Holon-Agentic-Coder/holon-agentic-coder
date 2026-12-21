from __future__ import annotations

import ast
from pathlib import Path

import pytest

from scripts import check_shallow_wrappers

REPO_ROOT = Path(__file__).resolve().parents[3]
ENTRYPOINT_PACKAGE = "apps/sandbox-executor/src/sandbox_executor/entrypoint"
ENTRYPOINT_ROOT = REPO_ROOT / ENTRYPOINT_PACKAGE

REMOVED_WRAPPERS_BY_MODULE: dict[str, frozenset[str]] = {
    f"{ENTRYPOINT_PACKAGE}/conflict_resolver_mechanical.py": frozenset(
        {"_has_marker_lines", "_marker_lines_are_unambiguous", "_is_markdown_path"}
    ),
    f"{ENTRYPOINT_PACKAGE}/execution_args.py": frozenset({"warn"}),
    f"{ENTRYPOINT_PACKAGE}/executor/commands.py": frozenset({"_get_repo"}),
    f"{ENTRYPOINT_PACKAGE}/executor_impacted_tests.py": frozenset({"_is_test_path", "_is_direct_test_hit"}),
    f"{ENTRYPOINT_PACKAGE}/local_hygiene_gate.py": frozenset({"_combined_output"}),
    f"{ENTRYPOINT_PACKAGE}/planner_run.py": frozenset({"warn"}),
    f"{ENTRYPOINT_PACKAGE}/planner_touch_set_guard.py": frozenset({"_clean_scope_entry"}),
    f"{ENTRYPOINT_PACKAGE}/resolver_turn_failure.py": frozenset({"_returncode_of"}),
    f"{ENTRYPOINT_PACKAGE}/review_loop.py": frozenset({"_run_git_cmd"}),
    f"{ENTRYPOINT_PACKAGE}/review_loop_args.py": frozenset({"_first_non_blank"}),
    f"{ENTRYPOINT_PACKAGE}/review_loop_resolver.py": frozenset({"log"}),
}

RENAMED_HELPERS_BY_MODULE: dict[str, tuple[str, str]] = {
    f"{ENTRYPOINT_PACKAGE}/test_failure_record.py": ("failing_ids_from_output", "recorded_failure_ids"),
}

DELETED_FORWARDER_MODULES: dict[str, frozenset[str]] = {
    f"{ENTRYPOINT_PACKAGE}/executor/branch_refs.py": frozenset(
        {"plan_branch_prefix", "execution_branch_ref", "fallback_intent_branch"}
    ),
    f"{ENTRYPOINT_PACKAGE}/executor/swallowed_failure.py": frozenset(),
    f"{ENTRYPOINT_PACKAGE}/swallowed_failure.py": frozenset({"log_swallowed_failure"}),
}


def defined_function_names(module_file: Path) -> set[str]:
    tree = ast.parse(module_file.read_text(encoding="utf-8"), filename=str(module_file))
    return {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)}


@pytest.mark.parametrize("module_path", sorted(REMOVED_WRAPPERS_BY_MODULE))
def test_inlined_wrapper_is_not_redefined(module_path: str) -> None:
    module_file = REPO_ROOT / module_path
    assert module_file.is_file()
    assert defined_function_names(module_file).isdisjoint(REMOVED_WRAPPERS_BY_MODULE[module_path])


@pytest.mark.parametrize("module_path", sorted(RENAMED_HELPERS_BY_MODULE))
def test_renamed_helper_is_kept_under_new_name(module_path: str) -> None:
    old_name, new_name = RENAMED_HELPERS_BY_MODULE[module_path]
    names = defined_function_names(REPO_ROOT / module_path)
    assert old_name not in names
    assert new_name in names


@pytest.mark.parametrize("module_path", sorted(DELETED_FORWARDER_MODULES))
def test_deleted_forwarder_module_stays_deleted(module_path: str) -> None:
    assert not (REPO_ROOT / module_path).exists()


def test_entrypoint_package_defines_no_shallow_wrapper() -> None:
    files_scanned, total_functions, findings = check_shallow_wrappers.scan_directory(ENTRYPOINT_ROOT)
    assert files_scanned >= 55
    assert total_functions > 0
    assert findings == ()


def test_guard_covers_every_removed_wrapper() -> None:
    # why: execution_args's two nested `warn` definitions were two checker findings but count once here
    assert sum(len(names) for names in REMOVED_WRAPPERS_BY_MODULE.values()) == 14
    assert len(RENAMED_HELPERS_BY_MODULE) == 1
    assert sum(len(names) for names in DELETED_FORWARDER_MODULES.values()) == 4
