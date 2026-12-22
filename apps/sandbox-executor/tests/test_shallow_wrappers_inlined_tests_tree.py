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

PENDING_SLICES = frozenset({ROOT_PR_TO_Z})

JUSTIFIED_SEAMS_BY_MODULE: dict[str, dict[str, str]] = {
    "cli/test_flow_runner_image.py": {
        "without_skip_preflight_env": "autouse fixture that undoes the HOLON_SKIP_PREFLIGHT the root conftest sets",
    },
    "conftest.py": {
        "real_coherence_install_probe": "five call sites in four modules request it by name and need it after the stub",
    },
    "executor_fixtures.py": {
        "_agent_turns_use_run_cmd": "autouse fixture that ten modules opt into by importing its name",
    },
    "flow/conftest.py": {
        "_flow_repos_template": "session-scoped fixture that several modules request by name",
    },
    "flow/review/test_consolidated_tree_verification.py": {
        "no_ambient_pytest_addopts": "autouse fixture that isolates the tests from the runner's pytest options",
    },
    "flow/review/test_fixed_run_failures.py": {
        "context": "fixture that about 25 tests request by name",
    },
    "flow/review/test_resolver_touch_set.py": {
        "passing_verify": "patch fixture that five tests select with usefixtures",
    },
    "flow/review/test_skip_redundant_review_tests.py": {
        "no_failure_loop": "autouse fixture that stubs the host failure loop",
    },
    "flow/stages/conftest.py": {
        "no_origin_reconcile": "used through usefixtures, and test_fixture_discovery_subset.py checks that it is found",
    },
    "flow/stages/test_execute_steps.py": {
        "ctx": "fixture that 34 tests request by name",
    },
    "flow/test_admission.py": {
        "own_plan": "fixture that 37 tests request by name",
    },
    "flow/test_review_local_tests.py": {
        "no_failure_loop": "autouse fixture that stubs the host failure loop",
    },
    "flow/test_review_pre_existing_gate.py": {
        "real_review_workspace_head": "autouse fixture that restores the function after the root conftest stubs it",
    },
    "test_ci_merge_push_gate.py": {
        "_empty_checkout": "autouse fixture that runs each test in an empty directory",
    },
}

REMOVED_WRAPPERS_BY_MODULE: dict[str, frozenset[str]] = {
    "calibrate_scenarios.py": frozenset({"comments", "seams"}),
    "ci_bookkeeping_fakes.py": frozenset(
        {"blob_id", "cancelled_job", "gate_skipped_job", "legacy_success_job", "push_run", "real_success_job"}
    ),
    "ci_timing_fixtures.py": frozenset({"record"}),
    "cli/conftest.py": frozenset({"stub_flow_terminal_gate", "stub_launch_admission", "stub_runner_image_refresh"}),
    "cli/test_admission_check_cli.py": frozenset({"_git", "_tree_snapshot"}),
    "cli/test_calibrate_follow_up_cli.py": frozenset({"parse"}),
    "cli/test_doctor.py": frozenset({"_strict_utf8_stream"}),
    "cli/test_event_hub_cli.py": frozenset({"_run_daemon", "set", "start", "stop"}),
    "cli/test_flow_amend_record.py": frozenset({"_git", "origin_branches"}),
    "cli/test_flow_amend_resume_state.py": frozenset({"_logs_budget_reset"}),
    "cli/test_flow_authorisation.py": frozenset({"_flow_args", "authorise_with"}),
    "cli/test_flow_cli.py": frozenset({"_urlparse_port_cast_error"}),
    "cli/test_flow_detach_cli.py": frozenset({"__init__"}),
    "cli/test_flow_issue_intent.py": frozenset({"_args"}),
    "cli/test_flow_issue_option.py": frozenset({"_no_proxy"}),
    "cli/test_flow_issue_resume.py": frozenset({"_flow_args", "_git"}),
    "cli/test_flow_lease_cli.py": frozenset({"_succeeded_plan"}),
    "cli/test_flow_resume_guard.py": frozenset({"_covered"}),
    "cli/test_flow_runs_cli.py": frozenset({"record"}),
    "cli/test_flow_terminal_card_move.py": frozenset({"_handle_pr_diff"}),
    "cli/test_flow_terminal_gate.py": frozenset({"_checks", "_evaluate", "_head_never_moved"}),
    "cli/test_flow_terminal_gate_calibration.py": frozenset({"gh_with_diff"}),
    "cli/test_flow_terminal_gate_cli.py": frozenset({"_context"}),
    "cli/test_flow_timing_cli.py": frozenset({"_namespace"}),
    "cli/test_intent_check_cli.py": frozenset({"_git"}),
    "cli/test_issue_only_launch_checks.py": frozenset({"_git", "_stub_issue"}),
    "cli/test_launch_check_gates.py": frozenset({"evaluate_with_fake_probes"}),
    "cli/test_ledger_query_sources_cli.py": frozenset({"json_rows"}),
    "cli/test_main.py": frozenset({"reset"}),
    "cli/test_patch_targets.py": frozenset({"_is_patch_call"}),
    "cli/test_slot_metrics_cli.py": frozenset({"_namespace"}),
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
    "flow/github/test_adapter.py": frozenset({"_adapter"}),
    "flow/github/test_adapter_boundary.py": frozenset({"_read"}),
    "flow/github/test_ci.py": frozenset({"_ledger_rows", "log"}),
    "flow/github/test_ci_final_head_registration.py": frozenset({"_codeql_only_status"}),
    "flow/github/test_ci_final_head_transient_poll.py": frozenset(
        {"_passed_status", "_pending_status", "_registered_status"}
    ),
    "flow/github/test_ci_head_checks.py": frozenset({"_completed", "_jsonl"}),
    "flow/github/test_ci_wait_timing.py": frozenset({"log"}),
    "flow/github/test_final_head_pr_own_paths.py": frozenset(
        {"_failed_run_id", "_git", "_head", "_main_tip", "_merge_main", "_own_paths"}
    ),
    "flow/github/test_flow_pr_draft_until_calibrated.py": frozenset({"_adapter", "made_ready_call"}),
    "flow/github/test_issues.py": frozenset({"_issues", "_view_result"}),
    "flow/github/test_merge.py": frozenset({"merge_repos_template"}),
    "flow/github/test_mergeability_policy.py": frozenset({"run_git"}),
    "flow/github/test_pr.py": frozenset({"_git_result", "_no_gh"}),
    "flow/github/test_pr_body_scope_files.py": frozenset({"_body"}),
    "flow/github/test_pr_events.py": frozenset({"_cp", "_resp"}),
    "flow/github/test_pr_halt_classify.py": frozenset({"_adapter"}),
    "flow/github/test_pr_hold_unverified_final_head.py": frozenset({"_adapter"}),
    "flow/github/test_pr_metadata.py": frozenset({"body_of", "octo_origin", "title_of"}),
    "flow/github/test_stage5_ci_wait_timing.py": frozenset({"_context", "_final_head_check", "policy"}),
    "flow/github/test_stage5_queued_allowance.py": frozenset({"_context", "_queued_macos", "_running_linux"}),
    "flow/github/test_stage5_test_failure_push_retry.py": frozenset(
        {"__getattr__", "_git", "_transient_lines", "sleep"}
    ),
    "flow/github/test_watch_merges.py": frozenset({"_adapter", "_parse_cli", "_watcher", "poll_once"}),
    "flow/helpers.py": frozenset({"_ledger_rows", "_prefix", "_read_rows"}),
    "flow/hermetic_repos.py": frozenset({"_git"}),
    "flow/lookup_patch.py": frozenset({"__enter__", "__exit__", "_is_exception"}),
    "flow/review/test_acceptance_gate.py": frozenset({"_facts"}),
    "flow/review/test_adjudication_turn.py": frozenset({"_logged"}),
    "flow/review/test_approval_gates.py": frozenset({"_ctx", "_facts"}),
    "flow/review/test_carried_finding_clean_tree.py": frozenset({"_origin_tip"}),
    "flow/review/test_carried_settlement.py": frozenset(
        {"_applied", "_drop_the_record", "_names_missing_outcome", "_raise_a_consensus_blocker"}
    ),
    "flow/review/test_ci_cancel_not_finding.py": frozenset({"_cancelled", "_failed", "_passed"}),
    "flow/review/test_ci_failure_routing.py": frozenset({"_run"}),
    "flow/review/test_ci_inspection.py": frozenset({"_ctx", "credit"}),
    "flow/review/test_ci_noise_cancel_routing.py": frozenset({"_cancelled", "_failed", "_passed", "_pending"}),
    "flow/review/test_ci_noise_dispatch_retry.py": frozenset({"_gh_adapter"}),
    "flow/review/test_ci_noise_rerun.py": frozenset(
        {"_by_name", "_cancelled", "_objected", "_off_slice_inputs", "_passed", "_still_running", "inputs"}
    ),
    "flow/review/test_ci_noise_run_wait.py": frozenset({"credit"}),
    "flow/review/test_ci_routing_loop.py": frozenset({"_sandboxed_clean_reviewers"}),
    "flow/review/test_ci_unchanged_halt.py": frozenset({"_two_failing_checks"}),
    "flow/review/test_ci_wait_step_timing.py": frozenset({"_ctx"}),
    "flow/review/test_conflict_gate.py": frozenset({"_stage5_context"}),
    "flow/review/test_consensus_integrity.py": frozenset({"_posted_verdict", "_rejected"}),
    "flow/review/test_consolidated_tree_verification.py": frozenset({"_verdict"}),
    "flow/review/test_convergence_pr_own_change.py": frozenset({"_publish_main"}),
    "flow/review/test_delta_review.py": frozenset({"_decide"}),
    "flow/review/test_failed_review_keeps_ledger_local.py": frozenset(
        {"_context", "_logged", "_origin_tip", "_result"}
    ),
    "flow/review/test_fixed_run_failures.py": frozenset({"_settle"}),
    "flow/review/test_iteration_attribution.py": frozenset({"_has_iteration_record"}),
    "flow/review/test_ledger_commit.py": frozenset({"_context", "_origin_tip"}),
    "flow/review/test_local_test_excerpt.py": frozenset({"_failing_measurement", "_scripted_outcome"}),
    "flow/review/test_loop.py": frozenset({"_cmd_result"}),
    "flow/review/test_loop_gates_and_ci.py": frozenset({"reviewers"}),
    "flow/review/test_loop_out_of_touch_set.py": frozenset(
        {"_commits_ahead_of_origin", "_plan_rows_on_origin", "_started_iterations"}
    ),
    "flow/review/test_loop_root_scope_widening.py": frozenset({"_request"}),
    "flow/review/test_loop_state.py": frozenset({"breach"}),
    "flow/review/test_main_baseline_guard.py": frozenset({"_probe", "_run"}),
    "flow/review/test_merged_head_routing.py": frozenset(
        {"test_an_inherited_defect_at_the_restart_cap_is_not_withdrawn"}
    ),
    "flow/review/test_off_slice_flake.py": frozenset({"_ctx"}),
    "flow/review/test_out_of_touch_set_widening.py": frozenset({"_redecisions"}),
    "flow/review/test_pr_closing_guard.py": frozenset({"_context"}),
    "flow/review/test_proxy_env.py": frozenset({"_ctx"}),
    "flow/review/test_quota_park_keeps_ledger_local.py": frozenset({"_context", "_logged_stay_local", "_origin_tip"}),
    "flow/review/test_quota_stopped_ensemble.py": frozenset({"_logged_quota_line"}),
    "flow/review/test_refused_resolver_head_rollback.py": frozenset({"_context", "_refused_outcome", "_target"}),
    "flow/review/test_resolver_historical_plans_guard.py": frozenset({"custom_resolver"}),
    "flow/review/test_resolver_partial_edits.py": frozenset({"_failed", "_status"}),
    "flow/review/test_resolver_step_down.py": frozenset({"_context"}),
    "flow/review/test_resolver_touch_set.py": frozenset({"_paths_of_head_commit"}),
    "flow/review/test_review_churn_and_verdict_logs.py": frozenset({"_merged_sync_result", "_review_target"}),
    "flow/review/test_selective_rereview.py": frozenset({"_scope"}),
    "flow/review/test_skip_redundant_review_tests.py": frozenset({"_ctx"}),
    "flow/review/test_stage4_iteration_sync.py": frozenset({"_target"}),
    "flow/review/test_stall_guard.py": frozenset({"_bare_context", "_recorded_stop", "_stalled_ensemble"}),
    "flow/review/test_streaming_resolvers.py": frozenset(
        {"_config", "_context", "_policy", "_target", "on_transition"}
    ),
    "flow/review/test_sync_points.py": frozenset({"_resolve_app", "clean_target_move"}),
    "flow/review/test_touch_set_rollback_and_escalation.py": frozenset({"_origin_head"}),
    "flow/review/test_unchanged_diff_recheck.py": frozenset(
        {"_decide", "_finding", "_head", "_ledger_commit", "_merge_base", "_ten_lines"}
    ),
    "flow/sleep_patch.py": frozenset({"__call__", "__getattr__"}),
    "flow/stages/test_calibrate.py": frozenset({"fake_reconcile", "git"}),
    "flow/stages/test_calibrate_end_time.py": frozenset({"_build_outcome"}),
    "flow/stages/test_calibrate_promoted_count.py": frozenset({"_git", "_logged", "fake_reconcile"}),
    "flow/stages/test_calibrate_quota_step_down.py": frozenset({"_context", "_quota_failure", "_retry_decision"}),
    "flow/stages/test_children_repairs_base.py": frozenset({"integrated"}),
    "flow/stages/test_children_root_scope.py": frozenset({"_parent", "_rebuild"}),
    "flow/stages/test_codemod_executor.py": frozenset({"_git", "_read", "head_branch"}),
    "flow/stages/test_codemod_move_symbol.py": frozenset({"_git", "_read", "head_branch"}),
    "flow/stages/test_decomposition.py": frozenset({"_refusal"}),
    "flow/stages/test_execute.py": frozenset({"_git"}),
    "flow/stages/test_execute_budget_guard.py": frozenset({"no_other_flows"}),
    "flow/stages/test_execute_resume_unrecorded_branch.py": frozenset({"_record_failure"}),
    "flow/stages/test_execute_steps.py": frozenset(
        {"_no_stage_conflicts", "fake_git", "isolated_cooldown_home", "last_rung_ctx"}
    ),
    "flow/stages/test_execute_token_scopes.py": frozenset({"_sentinel_token", "_touch_set"}),
    "flow/stages/test_intent_work_item.py": frozenset({"_issues", "_open_view"}),
    "flow/stages/test_plan_api_error.py": frozenset({"_untracked_plans"}),
    "flow/stages/test_plan_decision.py": frozenset({"_planned"}),
    "flow/stages/test_plan_quota_step_down.py": frozenset({"_failure"}),
    "flow/stages/test_review.py": frozenset({"_git_ok", "isolated_cooldown_home"}),
    "flow/stages/test_review_keeps_branch.py": frozenset({"_git"}),
    "flow/stages/test_stage_support.py": frozenset({"__init__"}),
    "flow/test_admission.py": frozenset(
        {"_bind_engine_checkpoint_path", "_logs_mention", "_use_real_check", "logged", "other_pr", "own_context"}
    ),
    "flow/test_admission_lock.py": frozenset({"_holder_record", "failing_git"}),
    "flow/test_admission_order.py": frozenset({"_reload"}),
    "flow/test_admission_remote_in_flight.py": frozenset({"no_pull_requests", "own_context"}),
    "flow/test_admission_scope_dry_run.py": frozenset({"_other_pr", "_scope"}),
    "flow/test_admission_whole_tree_ratchets.py": frozenset({"_other_pr"}),
    "flow/test_amended_subintent_resume.py": frozenset({"integrated"}),
    "flow/test_calibrate_nested_refs.py": frozenset({"emit", "layout", "layout_absent"}),
    "flow/test_calibrate_rebuild_push.py": frozenset({"git", "push_call"}),
    "flow/test_calibrate_sync_refs.py": frozenset({"git"}),
    "flow/test_child_progress.py": frozenset({"execute", "gh_down"}),
    "flow/test_conflict_classes.py": frozenset({"_kb"}),
    "flow/test_conflict_probe_timing.py": frozenset({"_git_proc", "_record"}),
    "flow/test_conflict_resolver_attempt.py": frozenset({"_resolve", "work"}),
    "flow/test_conflict_resolver_role.py": frozenset({"make", "work"}),
    "flow/test_detached_removal_in_progress.py": frozenset({"_completed", "inspect_count"}),
    "flow/test_dispatch.py": frozenset({"fake_reconcile", "git"}),
    "flow/test_dispatch_engine_ready.py": frozenset({"__getattr__", "forbidden_probe", "record_dispatch"}),
    "flow/test_dispatch_transient_retry.py": frozenset({"_context", "_dispatch_reviewer", "_git", "past_repo"}),
    "flow/test_dry_run_checkpoint.py": frozenset({"run"}),
    "flow/test_end_of_flow_sync.py": frozenset({"_failing_stage", "_failing_sync", "_merged_seams"}),
    "flow/test_engine_ledger_rows_before_sync.py": frozenset(
        {
            "_commit_paths",
            "_edit_other",
            "_engine_work",
            "_head",
            "_logged",
            "_origin_flow_head",
            "_origin_refs",
            "_record_routing_row",
        }
    ),
    "flow/test_execute_resume_own_staged_ledger.py": frozenset({"_commits_since"}),
    "flow/test_execute_resume_salvage_before_sync.py": frozenset(
        {"_commit_paths", "_head", "_logged", "_paths_committed_since"}
    ),
    "flow/test_execution_recovery.py": frozenset({"_reject_everything"}),
    "flow/test_first_push_survives_prune.py": frozenset(
        {"interrupt_executor_edit", "origin_tip", "partial_work_commit"}
    ),
    "flow/test_flow_structured_logging.py": frozenset({"_flow_modules", "fake_run"}),
    "flow/test_flow_worktree_run_lock.py": frozenset({"_lock_record"}),
    "flow/test_git_refs.py": frozenset({"_failing_gh", "_no_gh"}),
    "flow/test_git_revisions.py": frozenset({"git"}),
    "flow/test_host_push_retry_record_branch.py": frozenset({"__getattr__"}),
    "flow/test_host_push_transient_network.py": frozenset({"__getattr__"}),
    "flow/test_in_flight.py": frozenset({"_ok", "failing_git"}),
    "flow/test_intent_refresh_scope_expansion.py": frozenset({"_context"}),
    "flow/test_ledger_worktree_cleanup.py": frozenset(
        {"_ledger_temp_entries", "_lock_as_an_unfinished_add", "_registered_path", "_show", "origin_tip"}
    ),
    "flow/test_limit_wait.py": frozenset({"_park_record"}),
    "flow/test_module_budget_discovery.py": frozenset({"_no_authorisation"}),
    "flow/test_module_budgets.py": frozenset({"_no_authorisation"}),
    "flow/test_module_budgets_live_entries.py": frozenset({"_live_config"}),
    "flow/test_package_exports.py": frozenset({"binding_in_defining_module", "names_missing_from_all"}),
    "flow/test_pipeline.py": frozenset({"_git_result", "git"}),
    "flow/test_pipeline_base_ci_gate.py": frozenset({"_context"}),
    "flow/test_pipeline_stage_runner.py": frozenset({"_success_result"}),
    "flow/test_plan_fast_path.py": frozenset({"_stage_intent_data"}),
    "flow/test_plan_refresh.py": frozenset({"merge_overlapping_change_on_main", "saved_admission"}),
    "flow/test_process_reaper.py": frozenset({"_spawn_lock_holder"}),
    "flow/test_push_and_target_merge_timing.py": frozenset({"__getattr__"}),
    "flow/test_resume_allow_overlap_admission.py": frozenset({"decision_after_a_resume_of", "other_pull_request"}),
    "flow/test_resume_guard.py": frozenset({"_context", "_merging", "existing_checkpoint"}),
    "flow/test_review_pre_existing_gate.py": frozenset(
        {"_evidence_log", "_failing_measurement", "_git", "_touch_in_the_working_tree"}
    ),
    "flow/test_review_resume_salvage.py": frozenset(
        {
            "_commit_paths",
            "_edit_app",
            "_edit_other",
            "_head",
            "_moved_target_work",
            "_origin_flow_head",
            "_salvage_commits",
        }
    ),
    "flow/test_run_lock.py": frozenset({"_record"}),
    "flow/test_sleep_patch.py": frozenset({"fake_sleep"}),
    "flow/test_stage4_stage5_single_push.py": frozenset({"_mergeability", "local_tip", "origin_tip"}),
    "flow/test_stage5_calibration_fastpath.py": frozenset({"_calibrated_subjects", "_git", "_no_prettier"}),
    "flow/test_stage5_ci_wait_budget.py": frozenset({"log"}),
    "flow/test_stage5_fail_closed.py": frozenset({"_execute"}),
    "flow/test_stage5_no_approval_refusal.py": frozenset({"_execution_ctx", "_review", "repos"}),
    "flow/test_stage5_push_transient_network.py": frozenset({"__getattr__"}),
    "flow/test_stage5_target_sync_conflicts_only.py": frozenset({"_rev_parse"}),
    "flow/test_stage_conflicts.py": frozenset({"_git_proc", "fake_git"}),
    "flow/test_sync_boundaries.py": frozenset({"_resolve_app"}),
    "flow/test_target_sync.py": frozenset({"_origin_flow_sha", "make"}),
    "flow/test_target_sync_resume.py": frozenset({"_request", "work"}),
    "flow_repo_templates.py": frozenset({"_git"}),
    "hermetic_fixtures.py": frozenset({"remove_remote_volume", "uv_available"}),
    "orchestration/test_card_moves.py": frozenset({"_launch_request"}),
    "orchestration/test_event_hub.py": frozenset(
        {"get_check_runs", "get_pr", "get_pr_files", "get_pr_reviews", "push"}
    ),
    "orchestration/test_event_hub_callers.py": frozenset({"append", "log"}),
    "orchestration/test_flow_lease.py": frozenset({"_request"}),
    "orchestration/test_flow_supervision.py": frozenset({"send"}),
    "orchestration/test_slot_card_feed.py": frozenset({"_feed", "_items_gh"}),
    "orchestration/test_slot_card_launcher.py": frozenset({"_row"}),
    "orchestration/test_slot_card_parking.py": frozenset({"stage_rows"}),
    "orchestration/test_slot_gate.py": frozenset({"_row"}),
    "orchestration/test_slot_halt_settlement.py": frozenset({"move", "stage_rows", "wait"}),
    "orchestration/test_slot_job_queue.py": frozenset({"poll"}),
    "orchestration/test_slot_lifecycle.py": frozenset({"_card", "_lifecycle", "_row", "_state_at"}),
    "orchestration/test_slot_model_jobs.py": frozenset({"_row"}),
    "orchestration/test_slot_orchestrator_card_moves.py": frozenset({"_ledger", "to_budget"}),
    "orchestration/test_slot_orchestrator_gate.py": frozenset({"_card_move_rows", "move"}),
    "orchestration/test_slot_orchestrator_stage_budgets.py": frozenset({"_write_budgets"}),
    "orchestration/test_slot_orchestrator_stages.py": frozenset({"move", "stage_rows"}),
    "orchestration/test_slot_post_merge.py": frozenset({"_runner", "append"}),
    "orchestration/test_slot_readiness_check.py": frozenset({"_check"}),
    "orchestration/test_slot_redraft.py": frozenset({"_dispatcher"}),
    "orchestration/test_slot_stage_budgets.py": frozenset({"metrics_rows", "move", "write_budgets"}),
    "orchestration/test_slot_stage_runner.py": frozenset({"_runner"}),
    "orchestration/test_slot_superseded.py": frozenset({"ledger", "move", "mover"}),
    "orchestration/test_stage_budgets.py": frozenset({"_park_log"}),
    "orchestration/test_superseded_pr_gh.py": frozenset({"porcelain", "respond_json"}),
    "orchestration/test_watch_slots_builtin_worker.py": frozenset(
        {"_builtin_job_command", "_readiness_recorded", "_stage_index"}
    ),
    "orchestration/test_watch_slots_cards.py": frozenset({"_staged", "stub_run_gh"}),
    "orchestration/test_watch_slots_gate.py": frozenset({"_gate", "refuse"}),
    "orchestration/test_watch_slots_real_run.py": frozenset({"_post_merge_advanced"}),
    "orchestration/test_watch_slots_stages.py": frozenset({"_parse"}),
    "orchestration/test_work_queue.py": frozenset({"_pick_with"}),
    "review_fakes.py": frozenset({"failed_reviewer"}),
    "review_flow_repo.py": frozenset({"changed_paths"}),
    "review_loop_stubs.py": frozenset({"_green_github", "_ledger"}),
    "self_doc_scanner.py": frozenset({"_is_string_statement", "count_lines"}),
    "sidecar_fixtures.py": frozenset({"_completed", "_digit_head", "joined"}),
    "stress_selection.py": frozenset({"has_hazard_token"}),
    "stress_support.py": frozenset({"git_head"}),
    "test_agy_stream_output.py": frozenset({"_ndjson"}),
    "test_approval_fingerprint.py": frozenset({"_fingerprint", "_init_bare"}),
    "test_approval_invalidation.py": frozenset({"_verdict"}),
    "test_base_ci_capacity.py": frozenset(
        {
            "_cancelled",
            "_clear_pending_budget_env",
            "_context",
            "_queued",
            "_running",
            "_sibling_done",
            "_wrapped",
            "as_capacity_rerun",
        }
    ),
    "test_base_ci_gate.py": frozenset({"_clear_pending_budget_env", "_context", "_gh_jsonl", "guarded"}),
    "test_base_ci_settle.py": frozenset(
        {"_clear_pending_budget_env", "_context", "_push_running", "_queue_green", "_queued"}
    ),
    "test_broad_except_cause_logged.py": frozenset({"_flow_context", "_raising_review_post_call"}),
    "test_broad_except_cause_logged_b3.py": frozenset(
        {
            "_capture_helper_warnings",
            "_first_statement_after_imports",
            "_module_tree",
            "_reconcile",
            "_still_failing_rerun",
            "diff",
        }
    ),
    "test_broad_except_cause_logged_b4.py": frozenset(
        {"_capture_warnings", "_class_only_warning_count", "_first_statement", "_module_source", "_module_tree"}
    ),
    "test_broad_except_cause_logged_b5.py": frozenset(
        {"_capture_helper_warnings", "_first_statement", "_module_source", "_module_tree", "_resolver_input", "_target"}
    ),
    "test_calibrate_fetch_retry.py": frozenset({"make_context", "transient_error"}),
    "test_calibrate_final_head_ci.py": frozenset({"_ctx", "_rev_parse"}),
    "test_calibrate_full_stage5.py": frozenset({"git", "ledger_rows", "no_prettier"}),
    "test_calibrate_no_fallback.py": frozenset({"__getattr__", "_git"}),
    "test_calibrate_promotion_no_failure_modes.py": frozenset({"_git"}),
    "test_calibrate_rebuild.py": frozenset({"origin_sha"}),
    "test_calibrate_rerun.py": frozenset({"exec_ledger", "pr_context", "repos", "rerun", "stale_check"}),
    "test_calibrate_stale_warning.py": frozenset({"ctx"}),
    "test_calibration.py": frozenset({"_completed_process"}),
    "test_calibration_admission_canonical_pending_parity.py": frozenset({"ledgers"}),
    "test_calibration_commit.py": frozenset(
        {"_fence_format_without_a_process", "_merged_ledger_text", "_noop_report_format", "_ref_ledger_text", "git"}
    ),
    "test_calibration_decomposed_exit_code.py": frozenset({"_completed_process"}),
    "test_calibration_diff_property.py": frozenset({"_run_fast_import", "git"}),
    "test_calibration_dual_ev.py": frozenset({"_completed_process", "_matrix_drag"}),
    "test_calibration_ev.py": frozenset(
        {
            "_evaluate",
            "test_final_conflict_with_copied_zero_exit_scores_failed",
            "test_final_conflict_with_nonzero_exit_scores_failed",
        }
    ),
    "test_calibration_ev_fail_closed.py": frozenset({"mismatched_repo"}),
    "test_calibration_evaluated_sha.py": frozenset({"git"}),
    "test_calibration_evaluating_agent.py": frozenset({"planned_repo"}),
    "test_calibration_follow_up_ledger.py": frozenset({"blob", "git", "lines"}),
    "test_calibration_format.py": frozenset({"_stub_which"}),
    "test_calibration_metrics.py": frozenset({"_completed"}),
    "test_calibration_regression_merge_main.py": frozenset({"_jsonl"}),
    "test_calibration_report_self_explaining_counts.py": frozenset({"git", "report_with_counts"}),
    "test_calibration_self_check.py": frozenset({"git"}),
    "test_calibration_touch_set.py": frozenset({"git"}),
    "test_carried_ci_flake_replay.py": frozenset({"_no_diff_resolver"}),
    "test_carried_report_head_matches_branch.py": frozenset({"branch_head", "gate_with_production_seams"}),
    "test_check_commit_trailers.py": frozenset({"run_script"}),
    "test_check_module_budget_label_actor.py": frozenset(
        {"admin_labelled_github", "labeled", "run_check", "unlabeled"}
    ),
    "test_check_no_harness_references.py": frozenset({"_git"}),
    "test_check_self_explaining.py": frozenset(
        {"committed_files", "git", "git_stdout", "without_inherited_step_summary"}
    ),
    "test_ci_bookkeeping_chain.py": frozenset({"client_for", "macos_query"}),
    "test_ci_bookkeeping_gate.py": frozenset({"forbidden", "gate", "label_context", "pushed"}),
    "test_ci_bookkeeping_gate_macos.py": frozenset({"_no_step_summary", "step_output"}),
    "test_ci_bookkeeping_missing_run.py": frozenset({"bad_gateway", "missing"}),
    "test_ci_bookkeeping_wiring.py": frozenset({"gate_job_lines", "workflow_text"}),
    "test_ci_capacity_rerun.py": frozenset({"_rerun_workflow_text", "jobs_answer"}),
    "test_ci_durations.py": frozenset({"client", "started"}),
    "test_ci_main_push_gate.py": frozenset({"_forbidden", "_no_step_summary", "client", "judge"}),
    "test_ci_main_push_superseded.py": frozenset({"judge"}),
    "test_ci_merge_push_gate.py": frozenset({"gate", "http_error"}),
    "test_ci_timing_compare.py": frozenset({"named_tests", "no_step_summary"}),
    "test_ci_timing_gate.py": frozenset({"no_step_summary", "previous_runs"}),
    "test_ci_timing_record.py": frozenset({"no_step_summary"}),
    "test_claude_model_discovery.py": frozenset({"__exit__"}),
    "test_combined_base.py": frozenset({"_merge_base", "build_template", "unmounted"}),
    "test_complexity_gate.py": frozenset(
        {
            "function_nesting_depth",
            "scan_complexity_noqa",
            "test_complexity_identity_guard_passes_on_equal_multisets",
            "top_level_python_files",
        }
    ),
    "test_config_env.py": frozenset({"_git", "parse"}),
    "test_config_env_preflight_acyclic.py": frozenset({"_matches_prefix"}),
    "test_conflict_resolver_entrypoint.py": frozenset({"_git", "_resolve_markers", "failing_lint"}),
    "test_conflict_resolver_mechanical.py": frozenset({"_git", "_mechanical_request"}),
    "test_consensus_withdrawal.py": frozenset(
        {
            "seams",
            "test_a_block_recorded_for_another_head_does_not_keep_the_consensus",
            "test_a_blocked_head_whose_diff_gate_does_not_hold_is_withdrawn",
            "test_a_failure_routed_to_the_resolver_is_withdrawn_as_before",
        }
    ),
    "test_container_launch_characterisation.py": frozenset({"_argv"}),
    "test_container_oom_reason.py": frozenset({"_quick_waits"}),
    "test_dockerfile_base_digests.py": frozenset({"_stage_image"}),
    "test_doctor_prefill_cache_docs.py": frozenset({"_first_cell"}),
    "test_doctor_replay.py": frozenset({"_differs_in_more_than_repetition", "invalid_value_process"}),
    "test_doctor_token_scopes.py": frozenset({"_sentinel_token"}),
    "test_entrypoint_imports.py": frozenset({"_entrypoint_sources", "_owning_package"}),
    "test_environment_reference.py": frozenset({"_doc_text", "text_names"}),
    "test_execution_commit_excludes_scratch.py": frozenset({"git"}),
    "test_execution_notes_format.py": frozenset({"unchanged_fences"}),
    "test_execution_workspace_untracked_plans.py": frozenset({"_git", "_validate"}),
    "test_executor_agent_output.py": frozenset({"_completed_process"}),
    "test_executor_characterisation.py": frozenset({"_git"}),
    "test_executor_commands.py": frozenset({"test_check_forbidden_root_mac_var_folders_allowed"}),
    "test_executor_committed_notes_format.py": frozenset(
        {"__call__", "_notes_rel", "_prettier_leaves_notes_alone", "_ruff_available"}
    ),
    "test_executor_empty_diff.py": frozenset({"_agent_turns_use_run_cmd", "_workspace_is_mounted"}),
    "test_executor_error_context.py": frozenset({"addCleanup"}),
    "test_executor_identity_isolation.py": frozenset({"_worker_config_bytes"}),
    "test_executor_outcome.py": frozenset({"_classified_failure", "_completed_process", "_git"}),
    "test_executor_package.py": frozenset({"is_in_executor_package", "validate"}),
    "test_executor_package_ancestor_acyclic.py": frozenset({"_component_listing"}),
    "test_executor_pre_push.py": frozenset({"_git"}),
    "test_executor_repair.py": frozenset({"_completed_process", "_git_stdout", "build_cmd"}),
    "test_executor_run.py": frozenset({"_completed_process", "fake_converge", "record_sweep"}),
    "test_executor_run_salvage.py": frozenset({"_git", "files_in", "git", "host_push", "subject"}),
    "test_executor_test_measurement_seconds.py": frozenset({"monotonic"}),
    "test_executor_test_run.py": frozenset({"_first_run_lasting", "_git", "_repo"}),
    "test_failure_promotion_review_chatter.py": frozenset({"promote"}),
    "test_failure_signature_promotion.py": frozenset({"_failure_mode_files"}),
    "test_fast_plan_prettier_and_lock_retry.py": frozenset({"_commit", "_completed"}),
    "test_final_head_timing_rerun.py": frozenset({"_run", "_timing_failure"}),
    "test_flow_default_branch_worktree.py": frozenset({"_flow_siblings", "_git"}),
    "test_flow_e2e_harness.py": frozenset({"_failing_gh"}),
    "test_flow_log_queue_stats.py": frozenset({"utc"}),
    "test_flow_markdown_repair.py": frozenset({"git", "repair"}),
    "test_flow_observability_overhead.py": frozenset({"_namespace", "now"}),
    "test_flow_proxy_auto_spawn.py": frozenset({"_cli_built_context", "_default_context", "fail"}),
    "test_flow_proxy_opt_in.py": frozenset({"_closable", "_no_proxy_running", "_user_proxy_running", "fail"}),
    "test_flow_repo_templates.py": frozenset({"scenario"}),
    "test_flow_target_worktree.py": frozenset({"_flow_siblings", "_git"}),
    "test_flow_watchdog.py": frozenset({"spawner"}),
    "test_git_locks_run_start.py": frozenset({"completed_ps", "listing_that_must_not_be_read"}),
    "test_held_out_suite_tasks.py": frozenset({"fixed_clock", "is_benchmark_module", "package_of"}),
    "test_hermetic_npm_offline.py": frozenset({"_is_prettier_call"}),
    "test_holon_flow_concepts_doc.py": frozenset({"_command_names", "_concepts_doc_text"}),
    "test_host_worktree_sandbox.py": frozenset({"_git", "flow_worktree", "repo"}),
    "test_host_worktree_sandbox_exec.py": frozenset({"flow_worktree", "repo"}),
    "test_import_cycle.py": frozenset({"is_within"}),
    "test_import_cycle_ancestors.py": frozenset({"_ancestor_component_listing"}),
    "test_import_cycle_ratchet.py": frozenset({"_mutual_component", "owning_package_name"}),
    "test_intent_creator.py": frozenset({"fake_start"}),
    "test_intent_scope_check.py": frozenset({"_git", "_lines_text"}),
    "test_issue_assumptions.py": frozenset({"_fields"}),
    "test_issue_blockers.py": frozenset({"_issues"}),
    "test_issue_intent.py": frozenset({"_body"}),
    "test_kb_index_parity_and_merge.py": frozenset({"retired_index"}),
    "test_knowledge.py": frozenset({"cursor"}),
    "test_knowledge_sync_steps.py": frozenset({"_stat", "_write_ledger"}),
    "test_launcher_coherence.py": frozenset({"host_paths"}),
    "test_launcher_coherence_contract.py": frozenset({"_source"}),
    "test_launcher_proxy_readiness.py": frozenset({"_answer_502", "close"}),
    "test_launcher_sidecar.py": frozenset({"host_paths"}),
    "test_ledger_append_only.py": frozenset({"_digest"}),
    "test_ledger_commit_retry.py": frozenset({"_recording_backoff", "git"}),
    "test_ledger_fast_conflict.py": frozenset({"no_test_run", "repos"}),
    "test_ledger_knowledge_acyclic.py": frozenset({"_matches_prefix", "_package_parts_for_file"}),
    "test_ledger_merged_reader.py": frozenset({"_jsonl"}),
    "test_ledger_no_canonical_write.py": frozenset({"_action", "add", "commit", "run"}),
    "test_ledger_promote.py": frozenset({"_canonical", "_git", "_identities"}),
    "test_ledger_promote_cli.py": frozenset({"_fragments"}),
    "test_ledger_promote_late_fragment.py": frozenset({"_canonical_lines", "_line"}),
    "test_ledger_promote_normaliser_check.py": frozenset(
        {"_canonical_bytes", "_canonical_lines", "_check_promoted_ledger", "_row_line", "_seeded_row_bytes"}
    ),
    "test_ledger_promote_property.py": frozenset({"_identities", "_line"}),
    "test_ledger_query_parity.py": frozenset({"reference_results"}),
    "test_ledger_rows_append_only_diff.py": frozenset({"_git"}),
    "test_ledger_secret_classes.py": frozenset({"log"}),
    "test_ledger_sourced_rows.py": frozenset({"_all_sources", "jsonl_text", "ledger_path", "ledgers"}),
    "test_ledger_writer_z_stamps.py": frozenset({"fake_append_line"}),
    "test_library_sys_exit_guard.py": frozenset({"_sys_exit_lines"}),
    "test_local_hygiene_gate.py": frozenset({"_fail", "_ok"}),
    "test_local_llm.py": frozenset({"_no_host_pi_config", "_use_three_providers", "fake_rmtree"}),
    "test_local_llm_agent_dir_modes.py": frozenset({"prepare"}),
    "test_local_llm_config.py": frozenset({"_apply_envelope"}),
    "test_macos_relevance.py": frozenset({"_no_step_summary", "facts", "repo", "step_output"}),
    "test_macos_relevance_git.py": frozenset({"git", "repo", "run"}),
    "test_macos_relevance_wiring.py": frozenset({"relevance_step_script"}),
    "test_makefile.py": frozenset(
        {
            "_create_auth_gh",
            "_create_compatible_not_openssl",
            "_create_failing_gh",
            "_create_failing_openssl",
            "_create_libressl",
            "_create_noisy_gh",
            "_create_noisy_openssl",
            "_create_openssl",
            "_create_silent_gh",
            "_create_silent_openssl",
            "_create_silent_uv",
            "_create_stopped_daemon_docker",
            "_create_unauth_gh",
            "_create_uv",
            "_create_whitespace_gh",
            "_get_repo_root",
            "_healthy_env",
        }
    ),
    "test_malformed_config_never_crashes.py": frozenset({"_dump", "_model_with", "_strict_stream", "scrub"}),
    "test_merge_queue_head.py": frozenset(
        {"forbidden", "gate_output", "merge_group_facts", "queue_bytes", "queue_step_text"}
    ),
    "test_merged_head_ci_gate.py": frozenset({"_ctx", "_gate", "_seams", "_withdrawal_seams"}),
    "test_migrate_plan_layout.py": frozenset({"_run"}),
    "test_models_cli.py": frozenset({"reset_antigravity_discovery_cache"}),
    "test_network_guard.py": frozenset({"_init_repo"}),
    "test_no_init_logic.py": frozenset({"_is_allowed_init_statement"}),
    "test_out_of_touch_set_evidence.py": frozenset({"_request"}),
    "test_partial_salvage.py": frozenset({"prefix", "rows"}),
    "test_pass_at_1_benchmark.py": frozenset({"fixed_clock", "naive_clock", "tokyo_clock"}),
    "test_pinned_prettier_script.py": frozenset({"recorded_invocation", "was_started"}),
    "test_plan_artifact_format.py": frozenset({"fail_on_ruff_process", "failing_ruff", "python_fence_body"}),
    "test_plan_attempt.py": frozenset({"_failing_git", "_git", "_untracked_under_plans"}),
    "test_plan_ev_calibration.py": frozenset({"_fixture_lines"}),
    "test_plan_ev_sync.py": frozenset({"overall_ev"}),
    "test_plan_id_unique_across_flows.py": frozenset({"_git", "_mint"}),
    "test_planner.py": frozenset({"_agent_key", "build_cmd", "cleanup", "ledger_lines"}),
    "test_planner_helpers.py": frozenset({"_default_run_cmd"}),
    "test_planner_main.py": frozenset(
        {
            "_agent_key",
            "test_integer_intent_budget_is_shown_as_the_resolved_float",
            "test_invalid_intent_budget_shows_and_persists_the_shared_default",
            "test_missing_intent_budget_uses_the_shared_default",
            "test_plan_row_persists_the_budget_shown_to_the_agent",
        }
    ),
    "test_planner_plan_fence_format.py": frozenset({"committed_plan", "normalize", "plan_row"}),
    "test_planner_quota.py": frozenset({"_failure_detail"}),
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
