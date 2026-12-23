from __future__ import annotations

import ast
import tempfile
from pathlib import Path

import pytest
from sandbox_executor.flow.shallow_wrapper_helpers import execution_id_of, lineage_root

from scripts import check_shallow_wrappers

REPO_ROOT = Path(__file__).resolve().parents[3]
FLOW_CORE = REPO_ROOT / "apps" / "sandbox-executor" / "src" / "sandbox_executor" / "flow"

REMOVED_WRAPPERS_BY_MODULE: dict[str, frozenset[str]] = {
    "admission_decision.py": frozenset({"_is_low_risk_path", "_all_low_risk"}),
    "base_files.py": frozenset({"base_branch_name"}),
    "admission_lock.py": frozenset({"_holder_of"}),
    "admission_state.py": frozenset({"utc_now"}),
    "calibrate_staleness.py": frozenset({"verdict"}),
    "git_refs.py": frozenset({"_fetch_branch_prefix_error", "_append_ledger_row_at", "_read_ledger_rows"}),
    "host_remote.py": frozenset({"push_branch"}),
    "checkpoint_guard.py": frozenset({"skipped_by_flag"}),
    "context.py": frozenset({"_checkpoint_dict_field"}),
    "in_flight.py": frozenset({"root_intent", "host_git"}),
    "limit_wait.py": frozenset({"_utc_now"}),
    "partial_head.py": frozenset({"_execution_id"}),
    "pipeline.py": frozenset({"_run_child_pipeline", "before_stage"}),
    "recut_guard.py": frozenset({"_is_shared"}),
    "run_lock.py": frozenset({"_read_holder"}),
    "run_lock_record.py": frozenset({"to_json"}),
    "stage_status.py": frozenset({"_context_plan_id"}),
    "stage_token_usage.py": frozenset({"_is_integer_count"}),
    "structured_log.py": frozenset({"_needs_quoting"}),
    "target_sync_branch.py": frozenset({"_can_sync_worktree"}),
    "target_sync_hooks.py": frozenset({"_run_boundary_sync", "at_flow_start"}),
    "telemetry.py": frozenset({"_is_token_count"}),
}

# why: neither is a one-statement body, so the checker cannot see them; these stay on purpose.
REMAINING_FORWARDERS_BY_MODULE: dict[str, dict[str, str]] = {
    "lazy_exports.py": {"__dir__": "PEP 562 module hook called by dir(), so it has no call site to inline into"},
    "target_sync_hooks.py": {
        "at_turn_boundary": "drops the turn index for flow/pipeline_replan.py and flow/stages/children.py"
    },
}


def defined_function_names(module_file: Path) -> set[str]:
    tree = ast.parse(module_file.read_text(encoding="utf-8"), filename=str(module_file))
    return {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)}


@pytest.mark.parametrize("module_name", sorted(REMOVED_WRAPPERS_BY_MODULE))
def test_inlined_wrapper_is_not_redefined(module_name: str) -> None:
    names = defined_function_names(FLOW_CORE / module_name)
    assert names.isdisjoint(REMOVED_WRAPPERS_BY_MODULE[module_name])


@pytest.mark.parametrize("module_name", sorted(REMAINING_FORWARDERS_BY_MODULE))
def test_remaining_forwarder_record_names_existing_functions(module_name: str) -> None:
    names = defined_function_names(FLOW_CORE / module_name)
    assert names.issuperset(REMAINING_FORWARDERS_BY_MODULE[module_name])


def test_flow_core_defines_no_shallow_wrapper() -> None:
    found = [
        (path.name, finding.name)
        for path in sorted(FLOW_CORE.glob("*.py"))
        if path.is_file()
        for finding in check_shallow_wrappers.scan_file(path, FLOW_CORE)[1]
    ]
    assert found == []


@pytest.mark.parametrize(
    "branch",
    [
        "I-1797816978-hac-zero/P-1/E-2/_",
        "I-1797816978-hac-zero--4-child/P-1/_",
        "I-1797816978-hac-zero--4-child--2-grandchild",
        "plain",
        "",
    ],
)
def test_branch_parsers_match_the_inlined_rules(branch: str) -> None:
    assert lineage_root(branch) == branch.split("/", 1)[0].split("--", 1)[0]
    assert execution_id_of(branch) == branch.removesuffix("/_").rsplit("/", 1)[-1]


def test_guard_detects_a_reintroduced_shallow_wrapper() -> None:
    with tempfile.TemporaryDirectory() as scratch:
        module = Path(scratch) / "reintroduced.py"
        module.write_text(
            "def forward(value):\n    return delegate(value)\n",
            encoding="utf-8",
        )
        _, findings = check_shallow_wrappers.scan_file(module, Path(scratch))
    assert [finding.name for finding in findings] == ["forward"]
