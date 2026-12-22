from __future__ import annotations

import ast
import tempfile
from pathlib import Path

import pytest

from scripts import check_shallow_wrappers

REPO_ROOT = Path(__file__).resolve().parents[3]
FLOW_STAGES = REPO_ROOT / "apps" / "sandbox-executor" / "src" / "sandbox_executor" / "flow" / "stages"

REMOVED_WRAPPERS_BY_MODULE: dict[str, frozenset[str]] = {
    "codemod_executor.py": frozenset({"_apply_move_symbol"}),
    "codemod_ops_ast.py": frozenset({"_is_import", "_apply_uv_lock", "_subprocess_runner"}),
    "decomposition.py": frozenset({"_sub_intent_depth_error"}),
    "execute.py": frozenset({"_fail", "check_token_scopes", "run"}),
    "execute_outcome.py": frozenset({"_fail"}),
    "intent.py": frozenset({"fail"}),
    "plan.py": frozenset({"fail"}),
    "intent_outcome_guard.py": frozenset({"_extract_inline_value", "_format_missing_details"}),
    "plan_scope_exclusion.py": frozenset({"_matches_any"}),
    "touch_set_widening.py": frozenset(
        {"_follows_touch_set_violation", "_widened_execution_label", "_widened_touch_set_and_execution_label"}
    ),
}

DELETED_MODULES = ("swallowed_stage_failure.py",)


def flow_stages_module_files() -> list[Path]:
    return sorted(path for path in FLOW_STAGES.glob("*.py") if path.is_file())


def defined_function_names(module_file: Path) -> set[str]:
    tree = ast.parse(module_file.read_text(encoding="utf-8"), filename=str(module_file))
    return {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)}


@pytest.mark.parametrize("module_name", sorted(REMOVED_WRAPPERS_BY_MODULE))
def test_inlined_wrapper_is_not_redefined(module_name: str) -> None:
    names = defined_function_names(FLOW_STAGES / module_name)
    assert names.isdisjoint(REMOVED_WRAPPERS_BY_MODULE[module_name])


@pytest.mark.parametrize("module_name", DELETED_MODULES)
def test_deleted_wrapper_module_stays_deleted(module_name: str) -> None:
    assert not (FLOW_STAGES / module_name).exists()


def test_flow_stages_has_no_shallow_wrappers() -> None:
    found = [
        (path.name, finding.name)
        for path in flow_stages_module_files()
        for finding in check_shallow_wrappers.scan_file(path, FLOW_STAGES)[1]
    ]
    assert found == []


def test_guard_detects_a_reintroduced_shallow_wrapper() -> None:
    with tempfile.TemporaryDirectory() as scratch:
        module = Path(scratch) / "reintroduced.py"
        module.write_text(
            "def fail(self, message):\n    return _stage_failure(self.context, message)\n",
            encoding="utf-8",
        )
        _, findings = check_shallow_wrappers.scan_file(module, Path(scratch))
    assert [finding.name for finding in findings] == ["fail"]
