from __future__ import annotations

import importlib
import json
import shutil
from pathlib import Path

import pytest
import sandbox_executor.flow as flow
import sandbox_executor.flow_export_map as export_map
from sandbox_executor.flow.lazy_exports import LAZY_EXPORTS
from sandbox_executor.flow_export_map import (
    ARTIFACT_NAME,
    FLOW_DIR,
    WRITE_COMMAND,
    ExportMapError,
    build_export_map,
    main,
)

TABLE_BEFORE_DERIVATION: dict[str, str] = {
    "sandbox_executor.entrypoint.planner": "parse_metrics",
    "sandbox_executor.flow.admission": (
        "admission_stage_failure check_admission format_blocker_provenance format_refusal record_admission"
    ),
    "sandbox_executor.flow.admission_decision": "AdmissionConflict AdmissionDecision decide_admission refusal",
    "sandbox_executor.flow.admission_lock": "AdmissionLockError admission_lock_path",
    "sandbox_executor.flow.admission_order": "blocker_is_clear older_ready_waiter older_waiter_flows waiter_key",
    "sandbox_executor.flow.admission_record": "override_already_recorded",
    "sandbox_executor.flow.admission_state": "AdmissionRecord BlockedBy admitted_record blocked_record utc_now",
    "sandbox_executor.flow.base_files": "base_branch_name list_base_files",
    "sandbox_executor.flow.calibrate_rebuild": (
        "holds_only_calibration_commits is_ancestor is_calibration_commit is_calibration_path "
        "rebuild_calibrated_branch stale_calibrated_refs"
    ),
    "sandbox_executor.flow.calibrate_rerun": (
        "RerunSeams post_stale_signal report_staleness rerun_calibration review_calibration_freshness"
    ),
    "sandbox_executor.flow.calibrate_retry": (
        "CalibrateFailure CalibrationRetriesExhausted RetryKind call_with_retries classify_calibrate_error "
        "redacted_cause"
    ),
    "sandbox_executor.flow.calibrate_stale_warning": (
        "StaleRange WarningSeams post_refreshed refreshed_body resolve_stale stale_body superseded_body warn_stale"
    ),
    "sandbox_executor.flow.calibrate_staleness": "HeadMoveCheck head_move_since_calibration",
    "sandbox_executor.flow.calibrate_sync": (
        "CalibrationSyncError discard_empty_calibrated_branch prepare_calibrated_branch publish_calibration "
        "record_starting_branch restore_starting_branch sync_execution_ref"
    ),
    "sandbox_executor.flow.calibrate_target_sync": "make_calibrate_retry_sync sync_before_calibration",
    "sandbox_executor.flow.checkpoint": (
        "CHECKPOINT_MIGRATION_REGISTRY CURRENT_CHECKPOINT_SCHEMA_VERSION FlowCheckpoint MigrationTransform "
        "_migrate_v0_to_v1 load_checkpoint migrate_checkpoint_data save_admission save_checkpoint"
    ),
    "sandbox_executor.flow.checkpoint_discovery": "get_default_checkpoint_path",
    "sandbox_executor.flow.checkpoint_store": "CheckpointStore FileCheckpointStore",
    "sandbox_executor.flow.child_progress": "_child_intent_branch _sub_intent_depth",
    "sandbox_executor.flow.conflict_classes": (
        "ConflictClass ConflictSides classify_merge_conflicts classify_path classify_sides read_sides unmerged_stages"
    ),
    "sandbox_executor.flow.conflict_classes_lists": "appended_list_union",
    "sandbox_executor.flow.conflict_classes_resolve": "MechanicalResolution resolve_mechanical resolve_path",
    "sandbox_executor.flow.conflict_classes_tokens": "python_lines unchanged_outside",
    "sandbox_executor.flow.conflict_resolver_attempt": (
        "AttemptCheck MergeSnapshot check_attempt discard_tampered reset_attempt save_attempt_diff snapshot_merge "
        "stage_resolution"
    ),
    "sandbox_executor.flow.conflict_resolver_role": "conflict_code_resolver",
    "sandbox_executor.flow.conflict_resolver_tiers": "next_tier tier_ladder",
    "sandbox_executor.flow.constants": "CI_REGISTRATION_POLL_SECONDS CURRENT_CONTEXT_SCHEMA_VERSION",
    "sandbox_executor.flow.context": (
        "FlowContext FlowStage StageResult StageStatus _SUMMARY_STATUS_WORDS _support_legacy_repo_dir"
    ),
    "sandbox_executor.flow.dispatch": (
        "_dispatch_role _get_dispatcher _stage_failure _test_evidence recorded_test_pass_rate"
    ),
    "sandbox_executor.flow.end_of_flow_sync": "EndOfFlowSeams EndOfFlowSyncResult finish_flow",
    "sandbox_executor.flow.execution_publish": (
        "held_execution_failure hold_unrecorded_executions publish_with_first_row unrecorded_executions"
    ),
    "sandbox_executor.flow.execution_recovery": (
        "RecoveredExecution keep_rejected_executions rejected_push_error rejected_push_failure rejected_push_recovery"
    ),
    "sandbox_executor.flow.git_refs": (
        "EXECUTOR_GIT_ENV _append_ledger_row _append_superseding_execution_row _discover_child_branch "
        "_execution_effective_diff _execution_parent_plan_branch _fetch_branch_prefix _fetch_branch_prefix_error "
        "_fetch_refspecs_error _git_show_text _has_origin_remote _latest_execution_summary _list_child_branches "
        "_origin_has_branch _read_ledger_rows _resolve_branch_ref _resolve_review_commit _snapshot_child_branches "
        "_sync_local_execution_refs _track_local_branch fast_forward_local_branch"
    ),
    "sandbox_executor.flow.github.adapter": "GitHubAdapter merge_argv parse_gh_json",
    "sandbox_executor.flow.github.adapter_runner": "GhResult gh_env spawn_gh",
    "sandbox_executor.flow.github.approval_invalidation": "CommentRecord gh_comment_editor gh_comment_records",
    "sandbox_executor.flow.github.ci": (
        "CI_REGISTRATION_TIMEOUT_ENV_VAR CI_REGISTRATION_TIMEOUT_SECONDS _wait_for_ci_registration probe_ci_checks "
        "resolve_ci_registration_timeout"
    ),
    "sandbox_executor.flow.github.ci_final_head": "format_final_head_ci",
    "sandbox_executor.flow.github.ci_head_checks": (
        "classify_head_checks gh_head_checks_probe is_cancelled is_failed is_pending latest_checks_for_head "
        "parse_check_runs parse_suite_statuses probe_head_checks suite_pending with_suite_status"
    ),
    "sandbox_executor.flow.github.ci_head_reruns": "CancelledReruns gh_run_rerunner",
    "sandbox_executor.flow.github.ci_policy": (
        "_ci_green _extract_failed_ci_check_names code_scanning_workflow_for core_ci_registered local_tests_ci_status "
        "summarise_ci_checks"
    ),
    "sandbox_executor.flow.github.ci_reverify": "rerun_note",
    "sandbox_executor.flow.github.ci_wait": (
        "CiWaitPolicy CiWaitResult is_pending_only next_poll_interval pending_check_names settle_pending_ci "
        "wait_for_pending_ci"
    ),
    "sandbox_executor.flow.github.forge": "GitForge",
    "sandbox_executor.flow.github.merge": "BranchMerge merge_branch_detailed",
    "sandbox_executor.flow.github.merge_method": "choose_merge_flag lookup_merge_flag",
    "sandbox_executor.flow.github.mergeability_policy": (
        "gh_view_verdict local_error_result merge_tree_verdict mergeability_result missing_ref_result "
        "not_a_repository_result"
    ),
    "sandbox_executor.flow.github.pr": (
        "_resolve_commit_ref check_pr_mergeability create_or_update_pr format_review_git_trailers"
    ),
    "sandbox_executor.flow.github.pr_head": "pr_head_sha",
    "sandbox_executor.flow.github.pr_metadata": "generate_semantic_pr_metadata",
    "sandbox_executor.flow.github.review_policy": (
        "CommentAttempt ReviewAttempt comment_failed_output comment_not_attempted_output comment_posted_output "
        "gh_unavailable_outcome is_self_approval_rejection posting_outcome review_failed_output review_flag "
        "review_submitted_output"
    ),
    "sandbox_executor.flow.github.review_post": "post_pr_review_consensus",
    "sandbox_executor.flow.github.stage5_test_failure": "check_log_text record_stage5_test_failure",
    "sandbox_executor.flow.github.token_scopes": (
        "TokenScopeReport doctor_lines fetch_scopes resolve_github_token scope_report token_type touches_workflows "
        "workflow_scope_error"
    ),
    "sandbox_executor.flow.host_remote": (
        "HostRemoteError fetch_base new_local_child_branches publish_new_child_branches push_branch push_commit "
        "remote_error"
    ),
    "sandbox_executor.flow.in_flight": (
        "AdmissionUnavailable BlockedWaiter InFlightFlow PullRequestRef command_failure discover_in_flight_flows "
        "host_git local_blocked_waiters local_in_flight_flows open_flow_pull_requests other_checkpoints "
        "pull_request_of_branch read_plan_touch_set root_intent"
    ),
    "sandbox_executor.flow.in_flight_liveness": (
        "BlockerProvenance RunnerEvidence fetch_origin flows_in_flight host_process_commands names_worktree "
        "remote_branches"
    ),
    "sandbox_executor.flow.intent_questions": (
        "IntentQuestions QuestionKind answered_by_id answered_by_text has_inline_answer is_marked_open "
        "validate_intent_questions"
    ),
    "sandbox_executor.flow.ledger_reconcile": (
        "ConflictResolutionError LEDGER_REL_PATHS PrefixSide _CONFLICT_MARKERS _SECTION_AFTER_MARKER "
        "_has_conflict_marker_lines _ledgers_with_conflict_markers _resolve_conflicting_ledger "
        "_resolve_ledger_under_lock _split_conflict_sides _write_resolved_ledger extract_valid_ledger_rows "
        "reconcile_jsonl_ledger_conflict reconcile_ledger_file resolve_append_only_conflict"
    ),
    "sandbox_executor.flow.ledger_warning": "_warn_ledger_failure",
    "sandbox_executor.flow.merge_git": "git_out has_conflict_markers",
    "sandbox_executor.flow.partial_head": "FAILED_EXECUTION_STATUSES failed_partial_head",
    "sandbox_executor.flow.partial_salvage": (
        "SalvageError SalvageResult leftover_paths salvage_for_resume salvage_leftovers"
    ),
    "sandbox_executor.flow.pipeline": "PipelineEngine run_flow_pipeline",
    "sandbox_executor.flow.plan_refresh": (
        "PLAN_REFRESH_KIND PlanRefresh plan_refresh_stage_failure record_plan_refresh refresh_already_recorded "
        "refresh_due refresh_payload refresh_plan_branch"
    ),
    "sandbox_executor.flow.process_reaper": "ReapSeams reap_flow_run reset_reaper start_reaper_run",
    "sandbox_executor.flow.resume_guard": "resume_merge_error",
    "sandbox_executor.flow.review.adjudication": "_augment_pr_text_with_rejected _filter_adjudicated_findings",
    "sandbox_executor.flow.review.approval_carry_over": (
        "CarryOver apply_carry_over carry_approval_over carry_over_message carry_over_record decide_carry_over "
        "merged_head_coverage record_stage5_carry_over"
    ),
    "sandbox_executor.flow.review.approval_coverage": "ApprovalCoverage approval_covers approved_fingerprint_of",
    "sandbox_executor.flow.review.approval_fingerprint": (
        "approval_fingerprint_of approval_record fingerprints_match is_bookkeeping_only_move is_bookkeeping_path "
        "is_current_version pr_change_fingerprint reviewable_pathspecs"
    ),
    "sandbox_executor.flow.review.approval_gates": (
        "DiffGate IterationGates PipelineGate approved diff_gate_holds diff_gate_of gates_summary mark_pipeline_red "
        "pipeline_gate_holds pipeline_gate_of pipeline_state_of record_diff_gate record_iteration_gates "
        "record_pipeline_gate"
    ),
    "sandbox_executor.flow.review.carried_findings": (
        "CarriedPass carried_blocker deserialize_carried merge_findings resolve_carried_first serialize_open undisposed"
    ),
    "sandbox_executor.flow.review.ci_failure_routing": (
        "FailedRun apply_last_classification baseline_block_of classify_ci_failure failed_runs_from_record note_rerun "
        "record_routing retire_baseline_block route_failure"
    ),
    "sandbox_executor.flow.review.ci_inspection": "CiInspection CiInspectionInputs inspect_ci",
    "sandbox_executor.flow.review.ci_noise_rerun": "defect_check_names rerun_noise_once",
    "sandbox_executor.flow.review.ci_outcome": "describe_ci_outcome gate_ci_flags",
    "sandbox_executor.flow.review.cli": "run_review_loop_cli",
    "sandbox_executor.flow.review.consensus_withdrawal": (
        "WithdrawalSeams failed_runs_of render_withdrawal withdraw_consensus withdrawal_marker withdrawn_consensus_of"
    ),
    "sandbox_executor.flow.review.delta_review": (
        "addressed_findings adopt_reviewed_head begin_review_pass current_decision decide_review_mode delta_state_of "
        "end_review_pass record_addressed_findings set_current set_forwarded"
    ),
    "sandbox_executor.flow.review.delta_review_forwarding": (
        "discard_forwarded_decision forward_scoped_decision load_forwarded_decision"
    ),
    "sandbox_executor.flow.review.delta_review_git": "DeltaRepo",
    "sandbox_executor.flow.review.delta_review_limits": (
        "resolve_scoped_review_context_bytes resolve_scoped_review_max_lines"
    ),
    "sandbox_executor.flow.review.delta_review_mode": "ReviewMode decision_from_dict",
    "sandbox_executor.flow.review.delta_review_request": "build_delta_request scoped_review_request",
    "sandbox_executor.flow.review.ensemble": (
        "_ENGINE_PASSES_PER_DISPATCH _dispatch_review_ensemble _ensemble_iteration _resolve_reviewed_target "
        "_review_base_ref _semantic_pr_text"
    ),
    "sandbox_executor.flow.review.fixed_run_failures": (
        "fixed_run_handover gh_failed_log_lookup mark_handed_over settle_fixed_run"
    ),
    "sandbox_executor.flow.review.git_identity": "REVIEW_GIT_ENV",
    "sandbox_executor.flow.review.head_test_evidence": "HeadEvidenceDecisionInput choose_evidence has_pass_marker",
    "sandbox_executor.flow.review.ids": "build_review_id",
    "sandbox_executor.flow.review.local_test_finding": "parked_record_from_ci_status",
    "sandbox_executor.flow.review.loop": (
        "_loop_status _review_window _reviewers_objected _run_engine_review_loop run_review_loop"
    ),
    "sandbox_executor.flow.review.main_baseline_guard": (
        "BaselineSeams BaselineVerdict baseline_sync_refusal gh_failing_paths_reader inherited_failure "
        "inspect_main_baseline is_guarded_check parse_failing_paths record_baseline_block"
    ),
    "sandbox_executor.flow.review.merged_head_gate": (
        "MergedHeadSeams format_merged_head_ci gate_merged_head_ci gate_record skipped_record stage4_ci_record"
    ),
    "sandbox_executor.flow.review.merged_head_resume": (
        "pending_scoped_restart resumed_restart withdraw_after_rejected_restart"
    ),
    "sandbox_executor.flow.review.merged_head_routing": "refuse_calibration route_merged_head_failure",
    "sandbox_executor.flow.review.posting": "is_terminal_verdict",
    "sandbox_executor.flow.review.proxy_env": "review_proxy_env",
    "sandbox_executor.flow.review.records": (
        "POSTING_ERROR_CONTEXT_MAX_CHARS _SEVERITY_RANK _attach_transported_detail _bounded_error_context "
        "_posting_failure_context _record_infrastructure_findings _record_reviewer_rows _refused_review_result "
        "_review_row _reviewer_finding_ids _reviewer_summary _worst_severity record_review_action "
        "render_reviewer_summary_line"
    ),
    "sandbox_executor.flow.review.resolver": (
        "DispositionRecorder ResolverInput ResolverOutcome _dispatch_review_resolver _invoke_resolver_pass "
        "_lookup_introducing_action_id"
    ),
    "sandbox_executor.flow.review.sync_points": (
        "finalize_resolver_turn is_ledger_only_sync sync_after_resolver_turn sync_before_review_iteration "
        "sync_iteration_mergeability sync_review_head"
    ),
    "sandbox_executor.flow.review.sync_scope": (
        "compute_rereview_scope format_conflict_block_reason is_mechanical_only record_rereview_scope"
    ),
    "sandbox_executor.flow.review.verdict": "review_loop_approved review_summary_lines",
    "sandbox_executor.flow.review.workspace": "HOST_REVIEW_REFUSAL reviewers_sandboxed",
    "sandbox_executor.flow.review_restart": (
        "approval_stands calibrate_with_review_restart is_review_restart stage5_merged_head_gate"
    ),
    "sandbox_executor.flow.run_lock": (
        "FlowRunLockHeld HeldRunLock acquire_flow_run_lock held_run_lock_paths hold_flow_run_lock "
        "release_flow_run_lock run_lock_path"
    ),
    "sandbox_executor.flow.run_lock_record": "RunLockHolder",
    "sandbox_executor.flow.stage5": "Stage5Outcome Stage5Steps run_stage5 standalone_context",
    "sandbox_executor.flow.stage5_ledger": "already_reconciled recorded_verdicts",
    "sandbox_executor.flow.stage5_verdict": "resolve_execution_verdict",
    "sandbox_executor.flow.stage_conflict_resolution": "ConflictKind classify_conflicts resolve_classified_conflicts",
    "sandbox_executor.flow.stage_conflicts": (
        "ConflictDetection check_and_resolve_stage_conflicts detect_stage_conflicts"
    ),
    "sandbox_executor.flow.stages.calibrate": (
        "_commit_stage5_promoted_artifacts _commit_stage5_reconciliation run_calibrate_stage stage5_steps"
    ),
    "sandbox_executor.flow.stages.children": "_PR_URL_RE _child_context _child_review_pr",
    "sandbox_executor.flow.stages.decomposition": "PlanDecomposition _run_decomposed_plan _sub_intent_depth_error",
    "sandbox_executor.flow.stages.decomposition_summary": "_decomposition_child_lines format_decomposition_summary",
    "sandbox_executor.flow.stages.empty_diff_outcome": "empty_diff_failure",
    "sandbox_executor.flow.stages.execute": "ExecuteStage ExecuteState _resumable_partial_branch run_execute_stage",
    "sandbox_executor.flow.stages.execute_veto": "execution_veto_error",
    "sandbox_executor.flow.stages.intent": "IntentStage _reused_intent_conflict run_intent_stage",
    "sandbox_executor.flow.stages.plan": "PlanStage _format_entropy run_plan_stage",
    "sandbox_executor.flow.stages.plan_decision": (
        "PlanBudget _backfill_plan_row _over_budget_failure _plan_budget_decision"
    ),
    "sandbox_executor.flow.stages.plan_resume": (
        "AMBIGUOUS_PLAN_BRANCHES_HINT PlanCandidate adopt_existing_plan plan_candidates publish_planned_branches "
        "record_plan_branch"
    ),
    "sandbox_executor.flow.stages.plan_support": (
        "dry_run_plan_result plan_id_of plan_metrics plan_stage_payload replan_feedback_env"
    ),
    "sandbox_executor.flow.stages.review": "TESTS_NOT_MEASURED_ERROR _checkout_execution_branch run_review_stage",
    "sandbox_executor.flow.stages.review_outcome": "ReviewOutcomeContext build_review_stage_outcome",
    "sandbox_executor.flow.stages.stage_support": "consult_knowledge intent_payload_file stage_success",
    "sandbox_executor.flow.stages.sync_conflict": "sync_conflict_result",
    "sandbox_executor.flow.stages.token_scope_guard": (
        "declared_paths push_url pushes_over_https_github token_scope_failure"
    ),
    "sandbox_executor.flow.stages.touch_set_guard": (
        "superseding_failure_row touch_set_replan_exhausted touch_set_replan_feedback touch_set_violation "
        "touch_set_violation_result"
    ),
    "sandbox_executor.flow.target_probe": (
        "TargetProbe TargetProbeError merge_tree_conflicts parse_merge_tree_paths probe_target"
    ),
    "sandbox_executor.flow.target_sync": "sync_with_target",
    "sandbox_executor.flow.target_sync_hooks": (
        "TurnBoundarySyncError active_flow_branch at_flow_start at_stage_boundary at_turn_boundary "
        "consume_target_merge_notice format_target_merge_notice make_turn_boundary_hook"
    ),
    "sandbox_executor.flow.target_sync_merge": (
        "abort_merge complete_merge merge_in_progress merge_target merge_verification_error unmerged_paths"
    ),
    "sandbox_executor.flow.target_sync_record": "append_sync_row superseded_sync_conflict sync_row",
    "sandbox_executor.flow.target_sync_result": (
        "CodeResolution CodeResolver SyncBoundary SyncRequest SyncResult fail_closed_code_resolver"
    ),
    "sandbox_executor.flow.target_sync_resume": "MergeAdoption adopt_merge_in_progress",
    "sandbox_executor.flow.worktree_checkpoints": "WorktreeCheckpoint read_worktree_checkpoint",
    "sandbox_executor.flow_guard": "SKIP_PUSH_DISPATCH_ERROR",
    "sandbox_executor.git": "run_git",
    "sandbox_executor.redaction": "redact_agent_secrets",
    "sandbox_executor.review_report": "build_pr_review_consensus_report",
}


def _write_fake_package(root: Path) -> Path:
    package = root / "fakepkg"
    (package / "sub").mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "sub" / "__init__.py").write_text("", encoding="utf-8")
    (package / "sub" / "leaf.py").write_text("def leaf_step():\n    pass\n", encoding="utf-8")
    (package / "engine.py").write_text(
        "from os import getcwd\n\nLIMIT = 3\n\n\ndef run():\n    pass\n\n\nclass Engine:\n    pass\n\n\n"
        "def _private():\n    pass\n\n\ndef sub():\n    pass\n",
        encoding="utf-8",
    )
    return package


def test_the_committed_map_matches_the_flow_sources():
    committed = (FLOW_DIR / ARTIFACT_NAME).read_bytes().decode("utf-8")
    assert build_export_map() == committed, f"flow/{ARTIFACT_NAME} is stale; run: {WRITE_COMMAND}"


def test_a_function_added_without_regenerating_is_drift(tmp_path):
    package = _write_fake_package(tmp_path)
    artifact = tmp_path / ARTIFACT_NAME
    artifact.write_text(build_export_map(package, "fakepkg", extras={}), encoding="utf-8")
    assert build_export_map(package, "fakepkg", extras={}) == artifact.read_text(encoding="utf-8")
    assert json.loads(artifact.read_text(encoding="utf-8")) == {
        "fakepkg.engine": ["Engine", "LIMIT", "run"],
        "fakepkg.sub.leaf": ["leaf_step"],
    }

    engine = package / "engine.py"
    engine.write_text(engine.read_text(encoding="utf-8") + "\n\ndef added():\n    pass\n", encoding="utf-8")
    regenerated = build_export_map(package, "fakepkg", extras={})
    assert regenerated != artifact.read_text(encoding="utf-8")
    assert '"added"' in regenerated


def test_check_passes_on_the_committed_map():
    assert main(["--check"]) == 0


def test_check_reports_a_stale_map_with_the_write_command(tmp_path, monkeypatch, capsys):
    stale_flow = tmp_path / "flow"
    shutil.copytree(FLOW_DIR, stale_flow, ignore=shutil.ignore_patterns("__pycache__"))
    (stale_flow / ARTIFACT_NAME).write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(export_map, "FLOW_DIR", stale_flow)
    assert main(["--check"]) == 1
    assert WRITE_COMMAND in capsys.readouterr().err


def test_check_reports_a_missing_map(tmp_path, monkeypatch):
    missing_flow = tmp_path / "flow"
    shutil.copytree(FLOW_DIR, missing_flow, ignore=shutil.ignore_patterns("__pycache__", ARTIFACT_NAME))
    monkeypatch.setattr(export_map, "FLOW_DIR", missing_flow)
    assert main(["--check"]) == 1


def test_a_name_defined_in_two_modules_fails_unless_pinned(tmp_path):
    package = _write_fake_package(tmp_path)
    (package / "other.py").write_text("def run():\n    pass\n", encoding="utf-8")
    with pytest.raises(ExportMapError, match=r"run is defined in fakepkg\.engine and fakepkg\.other"):
        build_export_map(package, "fakepkg", extras={})

    pinned = json.loads(build_export_map(package, "fakepkg", extras={"fakepkg.other": "run"}))
    assert pinned["fakepkg.other"] == ["run"]
    assert "run" not in pinned["fakepkg.engine"]


def test_rendering_is_deterministic(tmp_path):
    package = _write_fake_package(tmp_path)
    first = build_export_map(package, "fakepkg", extras={"fakepkg.engine": "_private"})
    assert first == build_export_map(package, "fakepkg", extras={"fakepkg.engine": "_private"})
    assert first.endswith("}\n") and not first.endswith("\n\n")
    assert first.splitlines()[1] == '  "fakepkg.engine": ['
    mapping = json.loads(first)
    assert list(mapping) == sorted(mapping)
    assert all(names == sorted(names) for names in mapping.values())


@pytest.mark.parametrize("owner", sorted(TABLE_BEFORE_DERIVATION))
def test_every_name_of_the_old_table_resolves_to_the_same_owner(owner):
    owner_module = importlib.import_module(owner)
    for name in TABLE_BEFORE_DERIVATION[owner].split():
        assert name in LAZY_EXPORTS[owner]
        assert getattr(flow, name) is getattr(owner_module, name)


def test_the_package_exports_a_superset_of_the_old_table():
    old_names = {name for names in TABLE_BEFORE_DERIVATION.values() for name in names.split()}
    assert set(flow.__all__) >= old_names | {"admission_lock", "worktree_checkpoints"}
