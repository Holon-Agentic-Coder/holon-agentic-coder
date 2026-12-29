from __future__ import annotations

import ast
import copy
import io
from pathlib import Path

import pytest
from sandbox_executor import flow_run_log

from scripts import check_shallow_wrappers

REPO_ROOT = Path(__file__).resolve().parents[3]
SRC_PACKAGE = "apps/sandbox-executor/src/sandbox_executor"

SCOPED_ROOT_MODULES = (
    "agent_id.py",
    "agent_runner_base.py",
    "agent_runner_variants.py",
    "artefacts.py",
    "base_ci_capacity.py",
    "base_ci_gate.py",
    "budgets.py",
    "budgets_timer.py",
    "calibration_outcome.py",
    "claude_keychain.py",
    "claude_token_migration.py",
    "event_hub_error_match.py",
    "flow_completion_notice.py",
    "flow_observability.py",
    "flow_run_log.py",
    "flow_run_rows.py",
    "git.py",
    "git_flow.py",
    "harness_reference_patterns.py",
    "intent_prototype_moved.py",
    "intent_prototype_patch.py",
    "intent_prototype_reach.py",
    "intent_refresh.py",
    "local_llm.py",
    "local_llm_container.py",
    "plan_paths.py",
    "preflight_local_opt_in.py",
    "proportional_metric.py",
    "ref_names.py",
    "review_accounting.py",
    "review_ensemble.py",
    "review_ensemble_support.py",
    "review_finding_outcomes.py",
    "review_target_pr.py",
    "slot_job_worker.py",
    "test_slots.py",
    "touch_set_companions.py",
)

REMOVED_WRAPPERS_BY_MODULE: dict[str, frozenset[str]] = {
    f"{SRC_PACKAGE}/base_ci_capacity.py": frozenset({"_run_id_of"}),
    f"{SRC_PACKAGE}/budgets_timer.py": frozenset({"format_minutes", "now", "summary"}),
    f"{SRC_PACKAGE}/calibration_outcome.py": frozenset({"is_delivered_record"}),
    f"{SRC_PACKAGE}/flow_completion_notice.py": frozenset({"_ignore_topic_file"}),
    f"{SRC_PACKAGE}/flow_observability.py": frozenset({"utc_now_iso"}),
    f"{SRC_PACKAGE}/flow_run_log.py": frozenset({"fileno", "isatty"}),
    f"{SRC_PACKAGE}/flow_run_rows.py": frozenset({"utc_clock_stamp"}),
    f"{SRC_PACKAGE}/git.py": frozenset({"_run"}),
    f"{SRC_PACKAGE}/intent_prototype_moved.py": frozenset({"_is_dunder"}),
    f"{SRC_PACKAGE}/intent_prototype_reach.py": frozenset({"_names_referencing_file"}),
    f"{SRC_PACKAGE}/preflight_local_opt_in.py": frozenset({"_listed_in_env_models"}),
    f"{SRC_PACKAGE}/review_ensemble.py": frozenset({"_judged_report", "dispatch"}),
    f"{SRC_PACKAGE}/review_ensemble_support.py": frozenset({"_any_reviewer_objects"}),
    f"{SRC_PACKAGE}/slot_job_worker.py": frozenset({"_draft_goal", "_one_line"}),
    f"{SRC_PACKAGE}/touch_set_companions.py": frozenset({"_is_literal_path"}),
}


def defined_function_names(module_file: Path) -> set[str]:
    tree = ast.parse(module_file.read_text(encoding="utf-8"), filename=str(module_file))
    return {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)}


@pytest.mark.parametrize("module_path", sorted(REMOVED_WRAPPERS_BY_MODULE))
def test_inlined_wrapper_is_not_redefined(module_path: str) -> None:
    module_file = REPO_ROOT / module_path
    assert module_file.is_file()
    assert defined_function_names(module_file).isdisjoint(REMOVED_WRAPPERS_BY_MODULE[module_path])


@pytest.mark.parametrize("module_name", SCOPED_ROOT_MODULES)
def test_scoped_root_module_defines_no_shallow_wrapper(module_name: str) -> None:
    module_file = REPO_ROOT / SRC_PACKAGE / module_name
    assert module_file.is_file()
    _, findings = check_shallow_wrappers.scan_file(module_file, check_shallow_wrappers.DEFAULT_SCAN_ROOT)
    assert [finding.name for finding in findings] == []


def test_guard_covers_every_scoped_module_and_removed_wrapper() -> None:
    assert len(SCOPED_ROOT_MODULES) == 37
    assert len(REMOVED_WRAPPERS_BY_MODULE) == 15
    assert sum(len(names) for names in REMOVED_WRAPPERS_BY_MODULE.values()) == 20


def test_a_copied_tee_still_reads_attributes_of_the_original_stream() -> None:
    original = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    copied = copy.copy(flow_run_log._TeeStream(original, io.StringIO()))
    assert copied.encoding == "utf-8"
    with pytest.raises(AttributeError):
        copied.no_such_attribute  # noqa: B018
