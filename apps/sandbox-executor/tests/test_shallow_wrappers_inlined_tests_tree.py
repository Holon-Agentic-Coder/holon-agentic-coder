from __future__ import annotations

from pathlib import Path, PurePosixPath

import pytest

from scripts import check_shallow_wrappers
from tests.test_shallow_wrappers_inlined_flow_review import defined_function_names

TESTS_ROOT = Path(__file__).resolve().parent
MINIMUM_SCANNED_FILES = 800

SUPPORT_MODULES = "support modules"
FLOW_REVIEW_AND_GITHUB = "flow/review and flow/github"
FLOW_CORE_AND_STAGES = "flow and flow/stages"
CLI_AND_ORCHESTRATION = "cli and orchestration"
ROOT_A_TO_E = "root test_a to test_e"
ROOT_F_TO_PL = "root test_f to test_pl"
ROOT_PR_TO_Z = "root test_pr to test_z"

SLICE_BY_PACKAGE_PREFIX = {
    ("flow", "review"): FLOW_REVIEW_AND_GITHUB,
    ("flow", "github"): FLOW_REVIEW_AND_GITHUB,
    ("flow",): FLOW_CORE_AND_STAGES,
    ("cli",): CLI_AND_ORCHESTRATION,
    ("orchestration",): CLI_AND_ORCHESTRATION,
}

PENDING_SLICES = frozenset(
    {
        FLOW_REVIEW_AND_GITHUB,
        FLOW_CORE_AND_STAGES,
        CLI_AND_ORCHESTRATION,
        ROOT_A_TO_E,
        ROOT_F_TO_PL,
        ROOT_PR_TO_Z,
    }
)

JUSTIFIED_SEAMS_BY_MODULE: dict[str, dict[str, str]] = {
    "conftest.py": {
        "real_coherence_install_probe": "five call sites in four modules request it by name and need it after the stub",
    },
    "executor_fixtures.py": {
        "_agent_turns_use_run_cmd": "autouse fixture that ten modules opt into by importing its name",
    },
    "flow/conftest.py": {
        "_flow_repos_template": "session-scoped fixture that several modules request by name",
    },
    "flow/stages/conftest.py": {
        "no_origin_reconcile": "used through usefixtures, and test_fixture_discovery_subset.py checks that it is found",
    },
}

REMOVED_WRAPPERS_BY_MODULE: dict[str, frozenset[str]] = {
    "calibrate_scenarios.py": frozenset({"comments", "seams"}),
    "ci_bookkeeping_fakes.py": frozenset(
        {"blob_id", "cancelled_job", "gate_skipped_job", "legacy_success_job", "push_run", "real_success_job"}
    ),
    "ci_timing_fixtures.py": frozenset({"record"}),
    "cli/conftest.py": frozenset({"stub_flow_terminal_gate", "stub_launch_admission", "stub_runner_image_refresh"}),
    "cli/test_admission_check_cli.py": frozenset({"_git"}),
    "cli/test_flow_amend_record.py": frozenset({"_git"}),
    "cli/test_flow_issue_resume.py": frozenset({"_git"}),
    "cli/test_intent_check_cli.py": frozenset({"_git"}),
    "cli/test_issue_only_launch_checks.py": frozenset({"_git"}),
    "conftest.py": frozenset(
        {
            "legacy_token_file_path",
            "no_coherence_installed_on_host",
            "offline_npm",
            "pytest_collection_modifyitems",
            "stub_executor_test_measurement",
            "stub_stage3_admission",
        }
    ),
    "doctor_replay.py": frozenset({"_environment"}),
    "executor_fixtures.py": frozenset({"_salvage_add", "_unscoped_add_all", "summary"}),
    "fake_docker.py": frozenset({"fake_tracked_runs"}),
    "fast_tmp_dirs.py": frozenset({"new_private_test_dir"}),
    "flow/conftest.py": frozenset({"_sandboxed_clean_reviewers"}),
    "flow/fake_gh.py": frozenset({"sha"}),
    "flow/github/fake_github.py": frozenset({"spawn_failure"}),
    "flow/github/test_final_head_pr_own_paths.py": frozenset({"_git"}),
    "flow/github/test_stage5_test_failure_push_retry.py": frozenset({"_git"}),
    "flow/helpers.py": frozenset({"_ledger_rows", "_prefix", "_read_rows"}),
    "flow/hermetic_repos.py": frozenset({"_git"}),
    "flow/lookup_patch.py": frozenset({"__enter__", "__exit__", "_is_exception"}),
    "flow/sleep_patch.py": frozenset({"__call__", "__getattr__"}),
    "flow/stages/test_calibrate.py": frozenset({"git"}),
    "flow/stages/test_calibrate_promoted_count.py": frozenset({"_git"}),
    "flow/stages/test_execute.py": frozenset({"_git"}),
    "flow/stages/test_review_keeps_branch.py": frozenset({"_git"}),
    "flow/test_calibrate_rebuild_push.py": frozenset({"git"}),
    "flow/test_calibrate_sync_refs.py": frozenset({"git"}),
    "flow/test_dispatch.py": frozenset({"git"}),
    "flow/test_dispatch_transient_retry.py": frozenset({"_git"}),
    "flow/test_git_revisions.py": frozenset({"git"}),
    "flow/test_ledger_worktree_cleanup.py": frozenset({"_show"}),
    "flow/test_pipeline.py": frozenset({"git"}),
    "flow/test_review_pre_existing_gate.py": frozenset({"_git"}),
    "flow/test_stage5_calibration_fastpath.py": frozenset({"_git"}),
    "flow/test_stage5_target_sync_conflicts_only.py": frozenset({"_rev_parse"}),
    "flow_repo_templates.py": frozenset({"_git"}),
    "hermetic_fixtures.py": frozenset({"remove_remote_volume", "uv_available"}),
    "review_fakes.py": frozenset({"failed_reviewer"}),
    "review_flow_repo.py": frozenset({"changed_paths"}),
    "review_loop_stubs.py": frozenset({"_green_github", "_ledger"}),
    "self_doc_scanner.py": frozenset({"_is_string_statement", "count_lines"}),
    "sidecar_fixtures.py": frozenset({"_completed", "_digit_head", "joined"}),
    "stress_selection.py": frozenset({"has_hazard_token"}),
    "stress_support.py": frozenset({"git_head"}),
    "test_calibrate_final_head_ci.py": frozenset({"_rev_parse"}),
    "test_calibrate_full_stage5.py": frozenset({"git"}),
    "test_calibrate_no_fallback.py": frozenset({"_git"}),
    "test_calibrate_promotion_no_failure_modes.py": frozenset({"_git"}),
    "test_calibration_commit.py": frozenset({"git"}),
    "test_calibration_diff_property.py": frozenset({"_run_fast_import", "git"}),
    "test_calibration_evaluated_sha.py": frozenset({"git"}),
    "test_calibration_follow_up_ledger.py": frozenset({"blob", "git"}),
    "test_calibration_report_self_explaining_counts.py": frozenset({"git"}),
    "test_calibration_self_check.py": frozenset({"git"}),
    "test_calibration_touch_set.py": frozenset({"git"}),
    "test_check_no_harness_references.py": frozenset({"_git"}),
    "test_check_self_explaining.py": frozenset({"git", "git_stdout"}),
    "test_config_env.py": frozenset({"_git"}),
    "test_conflict_resolver_entrypoint.py": frozenset({"_git"}),
    "test_conflict_resolver_mechanical.py": frozenset({"_git"}),
    "test_execution_commit_excludes_scratch.py": frozenset({"git"}),
    "test_execution_workspace_untracked_plans.py": frozenset({"_git"}),
    "test_executor_characterisation.py": frozenset({"_git"}),
    "test_executor_outcome.py": frozenset({"_git"}),
    "test_executor_pre_push.py": frozenset({"_git"}),
    "test_executor_repair.py": frozenset({"_git_stdout"}),
    "test_executor_run_salvage.py": frozenset({"_git"}),
    "test_executor_test_run.py": frozenset({"_git"}),
    "test_flow_default_branch_worktree.py": frozenset({"_git"}),
    "test_flow_markdown_repair.py": frozenset({"git"}),
    "test_flow_target_worktree.py": frozenset({"_git"}),
    "test_host_worktree_sandbox.py": frozenset({"_git"}),
    "test_intent_scope_check.py": frozenset({"_git"}),
    "test_ledger_commit_retry.py": frozenset({"git"}),
    "test_ledger_promote.py": frozenset({"_git"}),
    "test_ledger_rows_append_only_diff.py": frozenset({"_git"}),
    "test_macos_relevance_git.py": frozenset({"run"}),
    "test_network_guard.py": frozenset({"_init_repo"}),
    "test_plan_attempt.py": frozenset({"_git"}),
    "test_plan_id_unique_across_flows.py": frozenset({"_git"}),
    "test_pre_push_attribution.py": frozenset({"git"}),
    "test_pre_push_self_explaining.py": frozenset({"git"}),
    "test_pre_push_sync_conflict.py": frozenset({"git"}),
    "test_preflight_flow_and_image.py": frozenset({"_git"}),
    "test_promote_ledger_workflow.py": frozenset({"_git"}),
    "test_resolver_pre_existing.py": frozenset({"_git"}),
    "test_review_ci_wait.py": frozenset({"_missing_ref_repo"}),
    "test_review_loop_empty_diff.py": frozenset({"_git", "git"}),
    "test_review_loop_ensemble.py": frozenset({"git"}),
    "test_review_markdown_gate.py": frozenset({"_git"}),
    "test_review_stacked_pr.py": frozenset({"_git"}),
    "test_review_target.py": frozenset({"_git"}),
    "test_self_explaining_markdown_coverage.py": frozenset({"git"}),
    "test_self_explaining_whole_tree.py": frozenset({"git", "git_stdout"}),
    "test_stage5_test_failure_record.py": frozenset({"_git"}),
    "test_taken_ids.py": frozenset({"_git"}),
    "test_test_failure_classify.py": frozenset({"_git"}),
    "test_test_failure_loop.py": frozenset({"_git"}),
    "test_worktree_head.py": frozenset({"_git"}),
    "url_redaction_matrix.py": frozenset({"doctor_args"}),
    "worktree_repo_templates.py": frozenset({"_git"}),
}


def slice_of(module: str) -> str | None:
    path = PurePosixPath(module)
    if not path.name.startswith("test_"):
        return SUPPORT_MODULES
    package = path.parent.parts
    if package:
        return next(
            (name for prefix, name in SLICE_BY_PACKAGE_PREFIX.items() if package[: len(prefix)] == prefix),
            None,
        )
    subject = path.name.removeprefix("test_")
    if subject < "f":
        return ROOT_A_TO_E
    return ROOT_F_TO_PL if subject < "pm" else ROOT_PR_TO_Z


@pytest.fixture(scope="module")
def wrappers_by_module() -> dict[str, set[str]]:
    return {
        path.relative_to(TESTS_ROOT).as_posix(): {
            finding.name for finding in check_shallow_wrappers.scan_file(path, TESTS_ROOT)[1]
        }
        for path in sorted(TESTS_ROOT.rglob("*.py"))
    }


@pytest.mark.parametrize(
    ("module", "expected"),
    [
        ("conftest.py", SUPPORT_MODULES),
        ("flow/review/conftest.py", SUPPORT_MODULES),
        ("flow/review/test_loop.py", FLOW_REVIEW_AND_GITHUB),
        ("flow/github/test_checks.py", FLOW_REVIEW_AND_GITHUB),
        ("flow/test_pipeline.py", FLOW_CORE_AND_STAGES),
        ("flow/stages/test_calibrate.py", FLOW_CORE_AND_STAGES),
        ("cli/test_doctor.py", CLI_AND_ORCHESTRATION),
        ("orchestration/test_event_hub.py", CLI_AND_ORCHESTRATION),
        ("test_agent_runner.py", ROOT_A_TO_E),
        ("test_exit_errors.py", ROOT_A_TO_E),
        ("test_failure_promotion.py", ROOT_F_TO_PL),
        ("test_planner.py", ROOT_F_TO_PL),
        ("test_posting_transient_retry.py", ROOT_PR_TO_Z),
        ("test_pr_patch_paths.py", ROOT_PR_TO_Z),
        ("test_worktree_head.py", ROOT_PR_TO_Z),
        ("e2e/test_harness.py", None),
    ],
)
def test_each_module_falls_in_its_slice(module: str, expected: str | None) -> None:
    assert slice_of(module) == expected


def test_scan_covers_the_whole_test_tree(wrappers_by_module: dict[str, set[str]]) -> None:
    assert len(wrappers_by_module) > MINIMUM_SCANNED_FILES


def test_wrappers_outside_pending_slices_are_exactly_the_justified_seams(
    wrappers_by_module: dict[str, set[str]],
) -> None:
    found = {
        (module, name)
        for module, names in wrappers_by_module.items()
        if slice_of(module) not in PENDING_SLICES
        for name in names
    }
    justified = {(module, name) for module, names in JUSTIFIED_SEAMS_BY_MODULE.items() for name in names}
    assert found == justified


def test_each_pending_slice_matches_a_module(wrappers_by_module: dict[str, set[str]]) -> None:
    assert {slice_of(module) for module in wrappers_by_module} >= PENDING_SLICES


@pytest.mark.parametrize("module", sorted(REMOVED_WRAPPERS_BY_MODULE))
def test_removed_wrapper_is_not_redefined(module: str) -> None:
    names = defined_function_names(TESTS_ROOT / module)
    assert names.isdisjoint(REMOVED_WRAPPERS_BY_MODULE[module])


def test_scan_detects_a_reintroduced_git_wrapper(tmp_path: Path) -> None:
    module = tmp_path / "test_reintroduced.py"
    module.write_text(
        "def _git(cwd, *args):\n    return subprocess.run(['git', *args], cwd=cwd).stdout.strip()\n",
        encoding="utf-8",
    )
    _, findings = check_shallow_wrappers.scan_file(module, tmp_path)
    assert [finding.name for finding in findings] == ["_git"]
