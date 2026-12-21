from __future__ import annotations

import ast
import tempfile
from pathlib import Path

import pytest

from scripts import check_shallow_wrappers

REPO_ROOT = Path(__file__).resolve().parents[3]
FLOW_CORE = REPO_ROOT / "apps" / "sandbox-executor" / "src" / "sandbox_executor" / "flow"

REMOVED_WRAPPERS_BY_MODULE: dict[str, frozenset[str]] = {
    "admission_decision.py": frozenset({"_is_low_risk_path", "_all_low_risk"}),
    "admission_lock.py": frozenset({"_holder_of"}),
    "admission_state.py": frozenset({"utc_now"}),
    "checkpoint_guard.py": frozenset({"skipped_by_flag"}),
    "in_flight.py": frozenset({"root_intent"}),
    "limit_wait.py": frozenset({"_utc_now"}),
    "partial_head.py": frozenset({"_execution_id"}),
    "pipeline.py": frozenset({"before_stage"}),
    "run_lock.py": frozenset({"_read_holder"}),
    "stage_status.py": frozenset({"_context_plan_id"}),
    "stage_token_usage.py": frozenset({"_is_integer_count"}),
    "structured_log.py": frozenset({"_needs_quoting"}),
    "telemetry.py": frozenset({"_is_token_count"}),
}

KEEP_DE_SHALLOWED_WRAPPERS_BY_MODULE: dict[str, frozenset[str]] = {
    "base_files.py": frozenset({"base_branch_name"}),
    "calibrate_staleness.py": frozenset({"verdict"}),
    "checkpoint.py": frozenset({"load_checkpoint"}),
    "context.py": frozenset({"_checkpoint_dict_field"}),
    "dispatch.py": frozenset({"dispatch"}),
    "git_refs.py": frozenset({"_fetch_branch_prefix_error", "_read_ledger_rows", "_append_ledger_row"}),
    "host_remote.py": frozenset({"push_branch"}),
    "in_flight.py": frozenset({"host_git"}),
    "lazy_exports.py": frozenset({"__dir__"}),
    "pipeline.py": frozenset({"_run_child_pipeline"}),
    "recut_guard.py": frozenset({"_is_shared"}),
    "run_lock_record.py": frozenset({"to_json"}),
    "target_sync_hooks.py": frozenset({"at_flow_start", "at_stage_boundary"}),
    "target_sync_branch.py": frozenset({"_can_sync_worktree"}),
}


def flow_core_module_files() -> list[Path]:
    return sorted(path for path in FLOW_CORE.glob("*.py") if path.is_file())


def defined_function_names(module_file: Path) -> set[str]:
    tree = ast.parse(module_file.read_text(encoding="utf-8"), filename=str(module_file))
    return {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)}


@pytest.mark.parametrize("module_name", sorted(REMOVED_WRAPPERS_BY_MODULE))
def test_inlined_wrapper_is_not_redefined(module_name: str) -> None:
    names = defined_function_names(FLOW_CORE / module_name)
    assert names.isdisjoint(REMOVED_WRAPPERS_BY_MODULE[module_name])


@pytest.mark.parametrize("module_name", sorted(KEEP_DE_SHALLOWED_WRAPPERS_BY_MODULE))
def test_kept_wrapper_still_exists_under_its_name(module_name: str) -> None:
    names = defined_function_names(FLOW_CORE / module_name)
    assert KEEP_DE_SHALLOWED_WRAPPERS_BY_MODULE[module_name] <= names


def test_flow_core_defines_no_shallow_wrapper() -> None:
    findings = [
        finding for path in flow_core_module_files() for finding in check_shallow_wrappers.scan_file(path, FLOW_CORE)[1]
    ]
    assert findings == []


def test_guard_detects_a_reintroduced_shallow_wrapper() -> None:
    with tempfile.TemporaryDirectory() as scratch:
        module = Path(scratch) / "reintroduced.py"
        module.write_text(
            "def forward(value):\n    return delegate(value)\n",
            encoding="utf-8",
        )
        _, findings = check_shallow_wrappers.scan_file(module, Path(scratch))
    assert [finding.name for finding in findings] == ["forward"]


def test_guard_covers_every_flow_core_wrapper_change() -> None:
    assert sum(len(names) for names in REMOVED_WRAPPERS_BY_MODULE.values()) == 14
    assert sum(len(names) for names in KEEP_DE_SHALLOWED_WRAPPERS_BY_MODULE.values()) == 17
