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
    "admission_lock.py": frozenset({"_holder_of"}),
    "admission_state.py": frozenset({"utc_now"}),
    "calibrate_staleness.py": frozenset({"verdict"}),
    "checkpoint_guard.py": frozenset({"skipped_by_flag"}),
    "in_flight.py": frozenset({"root_intent"}),
    "limit_wait.py": frozenset({"_utc_now"}),
    "partial_head.py": frozenset({"_execution_id"}),
    "pipeline.py": frozenset({"before_stage"}),
    "recut_guard.py": frozenset({"_is_shared"}),
    "run_lock.py": frozenset({"_read_holder"}),
    "stage_status.py": frozenset({"_context_plan_id"}),
    "stage_token_usage.py": frozenset({"_is_integer_count"}),
    "structured_log.py": frozenset({"_needs_quoting"}),
    "telemetry.py": frozenset({"_is_token_count"}),
}

JUSTIFIED_FORWARDERS_BY_MODULE: dict[str, dict[str, str]] = {
    "base_files.py": {"base_branch_name": "called by tests/flow/test_admission_base_files.py"},
    "checkpoint.py": {"load_checkpoint": "public seam used by cli, flow_watchdog and 20 test modules"},
    "context.py": {"_checkpoint_dict_field": "inlining it breaks the FlowContext.from_dict complexity ratchet"},
    "dispatch.py": {"dispatch": "closure handed to the engine-ready and transient-retry callbacks"},
    "git_refs.py": {
        "_fetch_branch_prefix_error": "imported by stages/execute_outcome.py, cli/commands/_flow_amend_record.py",
        "_read_ledger_rows": "imported by stages/, cli/commands/execute.py and patched by stage tests",
        "_append_ledger_row": "imported by stages/touch_set_widening.py, cli/commands/_flow_amend_record.py",
    },
    "host_remote.py": {"push_branch": "imported by stages/plan_resume.py, stages/plan_fast_path.py"},
    "in_flight.py": {"host_git": "imported by flow/in_flight_liveness.py"},
    "lazy_exports.py": {"__dir__": "module protocol hook, cannot be inlined at call sites"},
    "pipeline.py": {"_run_child_pipeline": "patched by tests/flow/test_pipeline_base_ci_gate.py"},
    "run_lock_record.py": {"to_json": "public method used by tests/test_flow_watchdog.py"},
    "target_sync_branch.py": {"_can_sync_worktree": "imported by flow/review/sync_points.py"},
    "target_sync_hooks.py": {
        "at_flow_start": "patched by 7 out-of-scope flow test modules",
        "at_stage_boundary": "patched by 23 out-of-scope test modules",
    },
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


def test_flow_core_shallow_wrappers_are_exactly_the_justified_forwarders() -> None:
    found = {
        (path.name, finding.name)
        for path in flow_core_module_files()
        for finding in check_shallow_wrappers.scan_file(path, FLOW_CORE)[1]
    }
    justified = {(module, name) for module, names in JUSTIFIED_FORWARDERS_BY_MODULE.items() for name in names}
    assert found == justified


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
