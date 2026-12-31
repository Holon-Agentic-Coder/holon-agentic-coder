from __future__ import annotations

import dataclasses
import logging
from datetime import UTC, datetime
from functools import partial
from typing import Any

from sandbox_executor.calibration.run import calibration_commit_env, record_calibration_action, run_calibrate
from sandbox_executor.calibration_evaluated_sha import LEDGER_EXECUTIONS_REL
from sandbox_executor.calibration_format import CalibrationFormatError
from sandbox_executor.calibration_self_check import CalibrationSelfCheckError
from sandbox_executor.flow.calibrate_promotion import _commit_stage5_promoted_artifacts
from sandbox_executor.flow.calibrate_retry import CalibrationRetriesExhausted, call_with_retries, redacted_cause
from sandbox_executor.flow.calibrate_stale_warning import resolve_stale
from sandbox_executor.flow.calibrate_sync import (
    _MERGED_FOLLOW_UP_ATTR,
    CalibrationSyncError,
    _calibration_report_rel,
    discard_empty_calibrated_branch,
    prepare_calibrated_branch,
    publish_calibration,
    restore_starting_branch,
    sync_execution_ref,
)
from sandbox_executor.flow.calibrate_target_sync import (
    _CalibrateRestartRequired,
    _leave_calibrated_branch,
    _retry_safe,
    make_calibrate_retry_sync,
    sync_before_calibration,
)
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.dispatch import _stage_failure
from sandbox_executor.flow.github.ci_final_head import check_final_head_ci, final_head_record, format_final_head_ci
from sandbox_executor.flow.github.ci_reverify import RED, blocked_error, reverify_and_report
from sandbox_executor.flow.ledger_warning import _warn_ledger_failure
from sandbox_executor.flow.review.conflict_gate import _stage5_conflict_gate
from sandbox_executor.flow.review.ledger_commit import _push_deferred_ledger_commits
from sandbox_executor.flow.review.merged_head_routing import _judge_red_timing_gate
from sandbox_executor.flow.review.records import _bounded_error_context
from sandbox_executor.flow.review_restart import _settle_deferred_head, stage5_merged_head_gate
from sandbox_executor.flow.stage5 import Stage5Steps, run_stage5
from sandbox_executor.flow.stage5_ci_budget import _EXCLUDED_TOTAL_KEY, _outside_stage_budget
from sandbox_executor.flow.stages import calibrate_limit_wait, stage5_waiting_ledger
from sandbox_executor.flow.stages.branch_checkout import _checkout_execution_branch
from sandbox_executor.flow.stages.calibrate_fastpath import _fastpath_stage_payload, _log_calibration_complete
from sandbox_executor.flow.stages.calibrate_step_down import _step_down_calibration_model, _step_down_payload
from sandbox_executor.git import run_git
from sandbox_executor.knowledge import promote_pending_candidates, reconcile_records
from sandbox_executor.ledger import LedgerRewriteError
from sandbox_executor.ledger.fragments import ledger_commit_paths
from sandbox_executor.plan_paths import split_plan_branch
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.ref_names import calibration_branch
from sandbox_executor.submodule_gitfile import repair_submodule_gitfiles

logger = logging.getLogger(__name__)
_DEFAULT_CHECKOUT_EXECUTION_BRANCH = _checkout_execution_branch


def _commit_stage5_reconciliation(context: FlowContext, repo_dir: str) -> None:
    branch = context.calibrated_branch
    if not branch:
        return
    try:
        head = run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_dir, check=False)
        if head.returncode != 0 or head.stdout.strip() != branch:
            context.log(
                f"Stage 5 reconciliation rows left uncommitted in {LEDGER_EXECUTIONS_REL}: "
                f"HEAD is not the calibrated branch '{branch}'."
            )
            return
        ledger_paths = ledger_commit_paths(repo_dir, "executions.jsonl")
        # why: an empty pathspec would make ``git commit --`` commit the whole index
        if not ledger_paths:
            return
        run_git(["add", *ledger_paths], cwd=repo_dir, check=False)
        commit_res = run_git(
            ["commit", "-m", "chore(calibration): record stage 5 reconciliation", "--", *ledger_paths],
            cwd=repo_dir,
            env=calibration_commit_env(),
            check=False,
        )
        if commit_res.returncode != 0:
            combined_output = (commit_res.stdout + " " + commit_res.stderr).lower()
            if "nothing to commit" not in combined_output:
                detail = redact_agent_secrets(commit_res.stderr.strip())
                msg = f"Warning: committing Stage 5 reconciliation rows failed: {detail}"
                logger.warning(msg)
                context.log(msg)
    except Exception as e:
        msg = f"Warning: committing Stage 5 reconciliation rows failed: {redact_agent_secrets(str(e))}"
        logger.warning(msg)
        context.log(msg)


# why: the steps are read from this module's globals at call time so test patches here take effect
def stage5_steps() -> Stage5Steps:
    return Stage5Steps(
        calibrate=run_calibrate,
        reconcile=reconcile_records,
        promote=promote_pending_candidates,
        commit_reconciliation=_commit_stage5_reconciliation,
        commit_promoted=_commit_stage5_promoted_artifacts,
        warn_ledger_failure=_warn_ledger_failure,
    )


def run_calibrate_stage(context: FlowContext) -> StageResult:
    result: StageResult | None = None
    try:
        if (result := _stage5_conflict_gate(context)) is not None:
            return result
        gated = stage5_merged_head_gate(context, defer_ci_wait=True, starts_stage_run=True)
        judge = partial(_judge_red_timing_gate, context, gated)
        stopped, merged_head_ci = _outside_stage_budget(context, "merged head", judge, starts_total=True)
        return (result := stopped or _calibrate_execution_branch(context, merged_head_ci))
    finally:
        if stage5_waiting_ledger._waiting_ledger_goes_out(context, result):
            _push_deferred_ledger_commits(context)
        restore_starting_branch(context, commit_ledger_rows=False)


def _fail_calibration(context: FlowContext, start_time: str, calibrated_created: bool, exc: Exception) -> StageResult:
    execution_branch, repo_dir = str(context.execution_branch), context.target_worktree
    calibrated = calibration_branch(execution_branch)
    _leave_calibrated_branch(context)
    discard_empty_calibrated_branch(context, calibrated_created)
    exists = run_git(["rev-parse", "--verify", "--quiet", f"refs/heads/{calibrated}"], cwd=repo_dir, check=False)
    context.calibrated_branch = None
    attempts, causes = 1, [redacted_cause(exc)]
    if isinstance(exc, CalibrationRetriesExhausted):
        attempts, causes = exc.attempts, exc.causes
    if not context.dry_run:
        record_calibration_action(
            {
                "plan_id": split_plan_branch(execution_branch)[1] or "P-unknown",
                "calibrated_branch": calibrated if exists.returncode == 0 else None,
                "execution_branch": execution_branch,
                "plan_branch": context.plan_branch,
            },
            repo_dir,
            _calibration_report_rel(execution_branch),
            outcome="failure",
            error_context=_bounded_error_context(f"Calibration run failed: {causes[-1]}"),
            log_fn=context.log,
        )
    return _stage_failure(
        context,
        FlowStage.CALIBRATE,
        start_time,
        f"Calibrate stage failed after {attempts} attempt(s): {causes[-1]}; nothing was committed or pushed.",
        calibration_attempts=causes,
    )


def _prepare_execution_branch(context: FlowContext, start_time: str) -> tuple[StageResult | None, str | None, bool]:
    if context.dry_run:
        return None, None, False
    repair = repair_submodule_gitfiles(context.target_worktree, run=run_git)
    if repair.error is not None:
        failure = f"Calibrate stage failed: {redact_agent_secrets(repair.error)}"
        return _stage_failure(context, FlowStage.CALIBRATE, start_time, failure), None, False
    if repair.repaired:
        context.log(f"Repaired submodule gitfile(s) before calibration checkout: {', '.join(repair.repaired)}")
    # why: passes calibrate.run_git when unpatched so tests patching calibrate.run_git still intercept checkout.
    checkout_err = (
        _checkout_execution_branch(context, run=run_git)
        if _checkout_execution_branch is _DEFAULT_CHECKOUT_EXECUTION_BRANCH
        else _checkout_execution_branch(context)
    )
    if checkout_err:
        failure = (
            f"Calibrate stage failed: could not check out execution branch '{context.execution_branch}' "
            f"before calibration: {checkout_err}"
        )
        return _stage_failure(context, FlowStage.CALIBRATE, start_time, failure), None, False
    if sync_failure := sync_before_calibration(context, start_time):
        return sync_failure, None, False
    try:
        start_sha = sync_execution_ref(context)
        calibrated_created = prepare_calibrated_branch(context, start_sha)
    except CalibrationSyncError as e:
        failure = f"Calibrate stage failed: {e}"
        return _stage_failure(context, FlowStage.CALIBRATE, start_time, failure, calibrated_head=None), None, False
    return None, start_sha, calibrated_created


def _fail_closed(
    context: FlowContext,
    start_time: str,
    calibrated_created: bool,
    exc: CalibrationFormatError | CalibrationSelfCheckError,
) -> StageResult:
    discard_empty_calibrated_branch(context, calibrated_created)
    if isinstance(exc, CalibrationSelfCheckError):
        return _stage_failure(
            context,
            FlowStage.CALIBRATE,
            start_time,
            f"Calibrate stage failed: the calibration report self-check found {', '.join(exc.conditions)}, "
            "so nothing was committed or pushed.",
            self_check_conditions=list(exc.conditions),
        )
    return _stage_failure(
        context,
        FlowStage.CALIBRATE,
        start_time,
        "Calibrate stage failed: the calibration report did not pass the repository Prettier check, "
        f"so nothing was committed or pushed. {redact_agent_secrets(str(exc))}",
    )


def _review_pr_number(context: FlowContext) -> str | None:
    review = context.stage_results.get("review")
    payload = review.payload if review is not None and isinstance(review.payload, dict) else {}
    entries = (payload.get("consensus"), payload.get("pr"))
    numbers = (entry.get("pr_number") for entry in entries if isinstance(entry, dict))
    return next((str(number) for number in numbers if number), None)


def _supersede_stale_warning(context: FlowContext, evaluated_sha: str) -> dict[str, Any]:
    record = resolve_stale(context, _review_pr_number(context), evaluated_sha)
    if record.get("edited"):
        context.log(f"Stage 5: the stale-calibration warning is superseded by the report on {evaluated_sha[:12]}.")
    return record


def _publish_and_supersede(
    context: FlowContext, report_dict: dict[str, Any] | None, start_sha: str | None
) -> tuple[bool, dict[str, Any] | None]:
    if not publish_calibration(context):
        return False, None
    if getattr(context, _MERGED_FOLLOW_UP_ATTR, None) is not None:
        # why: the report only reached /calibrated, so the merged PR's stale-calibration warning still stands.
        return True, None
    evaluated_sha = str((report_dict or {}).get("evaluated_commit_sha") or start_sha or "")
    return True, _supersede_stale_warning(context, evaluated_sha)


def _final_head_ci(context: FlowContext, pushed: bool, follow_up: dict[str, Any] | None) -> dict[str, Any]:
    if follow_up:
        return final_head_record("skipped", "PR already merged; the execution branch was not pushed")
    if not pushed:
        return final_head_record("skipped", "nothing pushed")
    return check_final_head_ci(context, context.target_worktree, str(context.execution_branch))


def _finish_calibration(
    context: FlowContext,
    start_time: str,
    outcome: Any,
    start_sha: str | None,
    merged_head_ci: dict[str, Any] | None,
) -> StageResult:
    report_dict, pushed, stale_warning = outcome.report_dict, False, None
    # why: run_stage5 raises on every calibration failure, so reaching here means the report was generated.
    publish_attempted = not context.dry_run and bool(context.calibrated_branch)
    if publish_attempted:
        pushed, stale_warning = _publish_and_supersede(context, report_dict, start_sha)
    follow_up = getattr(context, _MERGED_FOLLOW_UP_ATTR, None)
    settle = partial(_settle_deferred_head, context, pushed=pushed and not follow_up)
    stopped, settled = _outside_stage_budget(context, "deferred head", settle)
    if stopped is not None:
        return stopped

    final_head_ci = _outside_stage_budget(context, "final head", partial(_final_head_ci, context, pushed, follow_up))
    context.log(format_final_head_ci(final_head_ci))
    reverified = reverify_and_report(context, context.target_worktree, final_head_ci, pushed and not follow_up)
    # why: a report that never reached origin does not cover the head; claim it only when published or not due.
    published = pushed or context.skip_push or not publish_attempted
    calibrated_head = start_sha if published else None
    _log_calibration_complete(context, calibrated_head)
    # why: deliberate: a pending or unmeasured verdict stays SUCCESS and is logged in ci_verdict
    blocked = reverified["verdict"] == RED
    result = StageResult(
        stage=FlowStage.CALIBRATE,
        status=StageStatus.FAILED if blocked else StageStatus.SUCCESS,
        start_time=start_time,
        end_time=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        error=blocked_error(reverified) if blocked else None,
        payload={
            "calibrated_branch": context.calibrated_branch,
            "calibrated_head": calibrated_head,
            "calibration_report": report_dict,
            "promoted_candidates": outcome.promoted_candidates,
            "stage5_reconciliation": outcome.reconciliation,
            "merged_head_ci": settled if settled is not None else merged_head_ci,
            "final_head_ci": final_head_ci,
            "excluded_ci_wait_seconds": round(float(vars(context).get(_EXCLUDED_TOTAL_KEY, 0.0)), 3),
            "ci_verdict": reverified,
            "stale_warning": stale_warning,
            "pr_merged": bool(follow_up),
            "calibration_follow_up": follow_up,
            **_fastpath_stage_payload(outcome),
            **_step_down_payload(context),
        },
    )
    context.stage_results["calibrate"] = result
    return result


def _execution_verdict(context: FlowContext) -> str:
    exec_status = context.stage_results.get("execute")
    return "success" if exec_status and exec_status.status == StageStatus.SUCCESS else "failure"


def _calibrate_execution_branch(context: FlowContext, merged_head_ci: dict[str, Any] | None = None) -> StageResult:
    start_time = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    context.log("Starting Stage 5: Post-Execution Calibration")
    if not context.execution_branch:
        err = "Cannot run Calibrate stage without an active execution_branch in FlowContext."
        context.log(err)
        return StageResult(FlowStage.CALIBRATE, StageStatus.FAILED, start_time=start_time, error=err)
    failure, start_sha, calibrated_created = _prepare_execution_branch(context, start_time)
    if failure is not None:
        return failure
    steps, retry_tip = stage5_steps(), [""]

    def _on_head_updated(new_sha: str) -> None:
        nonlocal start_sha
        start_sha = retry_tip[0] = new_sha

    retry = call_with_retries(
        steps.calibrate,
        log_fn=context.log,
        retry_safe=_retry_safe(context, _calibration_report_rel(str(context.execution_branch)), retry_tip),
        before_retry=make_calibrate_retry_sync(context, on_head_updated=_on_head_updated),
        on_quota_exhausted=partial(_step_down_calibration_model, context),
    )
    retry = calibrate_limit_wait._wrap_account_limit(context, start_time, retry, retry_tip, _on_head_updated)
    steps = dataclasses.replace(steps, calibrate=retry)
    try:
        outcome = run_stage5(context, steps, _execution_verdict(context))
    except LedgerRewriteError:
        raise
    except _CalibrateRestartRequired as e:
        discard_empty_calibrated_branch(context, calibrated_created)
        result = e.result
    except calibrate_limit_wait._CalibrateAccountLimitHalt as e:
        result = calibrate_limit_wait._halt_calibration_on_account_limit(context, start_time, calibrated_created, e)
    except (CalibrationFormatError, CalibrationSelfCheckError) as e:
        result = _fail_closed(context, start_time, calibrated_created, e)
    except Exception as e:
        logger.warning("%s failed (%s)", "stage 5 calibration", type(e).__name__)
        result = _fail_calibration(context, start_time, calibrated_created, e)
    else:
        return _finish_calibration(context, start_time, outcome, start_sha, merged_head_ci)
    return result
