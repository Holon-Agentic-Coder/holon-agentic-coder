from __future__ import annotations

import copy
import logging
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from sandbox_executor.base_ci_gate import REPAIRS_BASE_FIELD, child_repairs_base
from sandbox_executor.flow.checkpoint import save_checkpoint
from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.flow.child_progress import (
    FAILED,
    HELD,
    IN_PROGRESS,
    MERGED,
    PROGRESS_KEY,
    REVIEW_DONE,
    _sub_intent_depth,
    check_child_plan_base_ci,
    mark_held_if_base_ci_blocked,
    next_child_action,
    reconcile_with_origin,
    sub_intent_item,
)
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.dispatch import _stage_failure
from sandbox_executor.flow.git_refs import _fetch_refspecs_error
from sandbox_executor.flow.github.merge import merge_child_pr
from sandbox_executor.flow.stage_status import REVIEW_BOUNDARY_STATUSES
from sandbox_executor.flow.stages.child_parent_sync import _sync_and_retest_child
from sandbox_executor.flow.stages.child_resume_state import _load_child_checkpoint
from sandbox_executor.flow.stages.integration import integrate_children
from sandbox_executor.flow.stages.plan_child import _carry_superseded_execution
from sandbox_executor.flow.stages.work_item_children import propagate_work_item
from sandbox_executor.flow.sub_intent_records import _SUB_INTENT_FIELD, _item_sub_intent
from sandbox_executor.flow.target_sync_hooks import _hand_down_target_merge_notice, at_turn_boundary
from sandbox_executor.intent_assumption_rules import default_assumptions_fields
from sandbox_executor.plan_paths import is_child_plan_branch
from sandbox_executor.redaction import redact_agent_secrets

logger = logging.getLogger(__name__)
_PR_URL_RE = re.compile(r"https?://\S+/pull/\d+")
ChildPipelineRunner = Callable[[FlowContext, FlowStage | None], dict[str, StageResult]]
_default_child_pipeline_runner: ChildPipelineRunner | None = None


def _register_child_pipeline_runner(runner: ChildPipelineRunner) -> None:
    global _default_child_pipeline_runner
    _default_child_pipeline_runner = runner


def _resolve_child_pipeline_runner(run_child: ChildPipelineRunner | None) -> ChildPipelineRunner:
    if runner := run_child or _default_child_pipeline_runner:
        return runner
    raise RuntimeError("No ChildPipelineRunner configured; pass run_child or import sandbox_executor.flow.pipeline.")


def _child_review_pr(results: dict[str, StageResult]) -> tuple[Any, Any]:
    review = results.get(FlowStage.REVIEW.value)
    pr = review.payload.get("pr") if review is not None else None
    if not isinstance(pr, dict):
        return None, None
    pr_url = pr.get("pr_url")
    if not pr_url:
        match = _PR_URL_RE.search(str(pr.get("output") or ""))
        pr_url = match.group(0) if match else None
    return pr_url, pr.get("pr_number")


def _child_context(context: FlowContext, intent_data: dict[str, Any]) -> FlowContext:
    child = FlowContext(
        target_worktree=context.target_worktree,
        intent_data=intent_data,
        agent=context.agent,
        model=context.model,
        dry_run=context.dry_run,
        auto_calibrate=context.auto_calibrate,
        token_reduce=context.token_reduce,
        proxy_attach=context.proxy_attach,
        skip_push=context.skip_push,
        skip_calibrate=context.skip_calibrate,
        max_review_iterations=context.max_review_iterations,
        review_ensemble_size=context.review_ensemble_size,
        mitm_web=context.mitm_web,
        allow_overlap=context.allow_overlap,
        targeted_execute_tests=context.targeted_execute_tests,
        targeted_review_tests=context.targeted_review_tests,
        superseded_pull_requests=list(context.superseded_pull_requests),
        dispatcher=context.dispatcher,
        intent_amended=context.intent_amended,
    )
    _hand_down_target_merge_notice(context, child)
    return child


def _build_child_intent(context: FlowContext, payload: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any]:
    item = sub_intent_item(payload, entry)
    slug = str(entry["slug"])
    plan_branch = str(payload["plan_branch"])
    sub_intent = _item_sub_intent({**item, "slug": slug}, int(entry["index"]))
    child_data: dict[str, Any] = {
        "branch": str(entry["intent_branch"]).removesuffix("/_"),
        "slug": slug,
        "description": str(item.get("description") or item.get("goal") or slug),
        "goal": sub_intent["acceptance"],
        "parent_intent_id": plan_branch,
        "target_branch": plan_branch,
        "sub_intent_depth": _sub_intent_depth(context.intent_data) + 1,
    }
    if is_child_plan_branch(child_data["branch"]):
        child_data[_SUB_INTENT_FIELD] = sub_intent
    if child_repairs_base(context.intent_data, item):
        child_data[REPAIRS_BASE_FIELD] = True
    if payload.get("entropy_budget") is not None:
        child_data["entropy_budget"] = payload["entropy_budget"]
    labels = context.intent_data.get("labels")
    if isinstance(labels, list):
        child_data["labels"] = list(labels)
    if entry.get("original_slug"):
        child_data["original_slug"] = entry["original_slug"]
    for field_name, default_value in default_assumptions_fields().items():
        value = item.get(field_name)
        if value is None:
            value = context.intent_data.get(field_name)
        child_data[field_name] = copy.deepcopy(default_value if value is None else value)
    propagate_work_item(context.intent_data, child_data, payload, entry)
    # why: a deeper child inherits the root scope from its parent's root_scope; only the root intent carries scope
    root_scope = context.intent_data.get("root_scope") or context.intent_data.get("scope")
    if isinstance(root_scope, list) and root_scope:
        child_data["root_scope"] = list(root_scope)
    return child_data


def _save_progress(context: FlowContext, start_time: str, payload: dict[str, Any]) -> None:
    context.stage_results[FlowStage.EXECUTE.value] = StageResult(
        stage=FlowStage.EXECUTE, status=StageStatus.RUNNING, start_time=start_time, payload=payload
    )
    save_checkpoint(context)


def _set_child_summary(payload: dict[str, Any], summary: dict[str, Any]) -> None:
    children = payload.setdefault("children", [])
    for position, existing in enumerate(children):
        if isinstance(existing, dict) and existing.get("index") == summary["index"]:
            children[position] = {**existing, **summary}
            return
    children.append(summary)


def _child_summary(entry: dict[str, Any], child: FlowContext, results: dict[str, StageResult]) -> dict[str, Any]:
    final_stage = next(reversed(results)) if results else None
    summary: dict[str, Any] = {
        "index": entry["index"],
        "slug": entry["slug"],
        "intent_branch": child.intent_branch or entry["intent_branch"],
        "execution_branch": entry.get("execution_branch"),
        "pr_url": entry.get("pr_url"),
        "pr_number": entry.get("pr_number"),
        "final_stage": final_stage,
        "status": results[final_stage].status.value if final_stage else None,
    }
    child_execute = results.get(FlowStage.EXECUTE.value)
    if child_execute is not None and child_execute.payload.get("decomposed"):
        summary["decomposed"] = True
        summary["plan_branch"] = child_execute.payload.get("plan_branch")
        summary["children"] = list(child_execute.payload.get("children") or [])
    return summary


def _merge_readiness_error(results: dict[str, StageResult]) -> str | None:
    review = results.get(FlowStage.REVIEW.value)
    calibrate = results.get(FlowStage.CALIBRATE.value)
    consensus = review.payload.get("consensus") if review is not None else None
    if review is None or review.status not in REVIEW_BOUNDARY_STATUSES:
        return f"its Stage 4 did not reach consensus approval (status {review.status.value if review else 'not run'})"
    if not (isinstance(consensus, dict) and consensus.get("approved")):
        return "its Stage 4 did not reach consensus approval"
    if calibrate is None or calibrate.status not in (StageStatus.SUCCESS, StageStatus.SKIPPED):
        return f"its Stage 5 did not complete (status {calibrate.status.value if calibrate else 'not run'})"
    return None


def _record_child_results(
    payload: dict[str, Any], entry: dict[str, Any], child: FlowContext, results: dict[str, StageResult]
) -> None:
    pr_url, pr_number = _child_review_pr(results)
    entry["execution_branch"] = child.execution_branch or entry.get("execution_branch")
    entry["pr_url"], entry["pr_number"] = pr_url or entry.get("pr_url"), pr_number or entry.get("pr_number")
    _set_child_summary(payload, _child_summary(entry, child, results))
    mark_held_if_base_ci_blocked(entry, results)


def _child_run_error(results: dict[str, StageResult], entry: dict[str, Any], plan_branch: str) -> str | None:
    if not results:
        return "failed at stage 'none': no stage ran"
    for name, res in results.items():
        if res.status == StageStatus.FAILED:
            return f"failed at stage '{name}': {res.error or 'no stage ran'}"
    error = _merge_readiness_error(results)
    if error is None and not entry.get("pr_number"):
        error = "its Stage 4 recorded no PR number"
    return f"is not ready to merge into '{plan_branch}': {error}" if error else None


def _run_one_child(
    context: FlowContext,
    payload: dict[str, Any],
    entry: dict[str, Any],
    resume: bool,
    *,
    run_child: ChildPipelineRunner | None = None,
) -> str | None:
    child = _child_context(context, _build_child_intent(context, payload, entry))
    from_stage, error = _load_child_checkpoint(context, child, entry) if resume else (None, None)
    if error:
        return error
    if from_stage is not None:
        _carry_superseded_execution(child, str(entry["intent_branch"]))
    plan_branch = str(payload["plan_branch"])
    # why: Stage 1 cuts the child from origin's plan branch tip, so the local view of it must be fresh first.
    refspec = f"+refs/heads/{plan_branch}:refs/remotes/origin/{plan_branch}"
    if fetch_error := _fetch_refspecs_error(context.target_worktree, [refspec]):
        return f"could not refresh plan branch '{plan_branch}' before cutting it: {fetch_error}"
    context.log(f"Stage 3: {'resuming' if resume else 'running'} sub-intent {entry['index']} '{entry['slug']}'.")
    try:
        results = (
            child.stage_results
            if from_stage == FlowStage.COMPLETED
            else _resolve_child_pipeline_runner(run_child)(child, from_stage)
        )
    finally:
        context.logs.extend(f"[sub-intent {entry['slug']}] {line}" for line in child.logs)
    _record_child_results(payload, entry, child, results)
    return _child_run_error(results, entry, plan_branch)


def _merge_ready_child(context: FlowContext, payload: dict[str, Any], entry: dict[str, Any]) -> str | None:
    plan_branch = str(payload["plan_branch"])
    gate = _sync_and_retest_child(context, payload, entry)
    if gate.error:
        return gate.error
    head = str(entry.get("execution_branch") or "")
    result = merge_child_pr(context.target_worktree, entry["pr_number"], plan_branch, gate.gh, expected_head=head)
    if not result.merged:
        # why: stay review_done so a resume retries only this guarded merge, not the child's Stage 4/5.
        entry["merge_error"] = result.reason
        return f"could not be merged into '{plan_branch}' (PR #{entry['pr_number']}): {result.reason}"
    entry["status"], entry["merge_commit"] = MERGED, result.merge_commit
    entry.pop("merge_error", None)
    _set_child_summary(payload, {"index": entry["index"], "merged": True, "merge_commit": result.merge_commit})
    context.log(f"Stage 3: merged sub-intent '{entry['slug']}' (PR #{entry['pr_number']}) into '{plan_branch}'.")
    return None


def _sync_sub_intent_plan_branch(context: FlowContext, payload: dict[str, Any], index: int) -> StageResult | None:
    prev_plan, prev_exec = context.plan_branch, context.execution_branch
    context.plan_branch = str(payload.get("plan_branch") or context.plan_branch or "") or None
    context.execution_branch = None
    try:
        return at_turn_boundary(context, FlowStage.EXECUTE, index)
    finally:
        context.plan_branch, context.execution_branch = prev_plan, prev_exec


def _advance_child(
    context: FlowContext,
    start_time: str,
    payload: dict[str, Any],
    entry: dict[str, Any],
    *,
    run_child: ChildPipelineRunner | None = None,
) -> str | None:
    checkpoint = get_default_checkpoint_path(
        context.target_worktree, str(entry.get("intent_branch") or "").removesuffix("/_")
    )
    action = next_child_action(entry, os.path.exists(checkpoint))
    if action == "skip":
        # why: a child promoted to merged by origin reconciliation has no merged summary yet.
        merged = {"index": entry["index"], "merged": True, "merge_commit": entry.get("merge_commit")}
        _set_child_summary(payload, merged)
        return None
    if int(entry["index"]) > 1 and (turn_err := _sync_sub_intent_plan_branch(context, payload, int(entry["index"]))):
        return turn_err.error or "target sync blocked at sub-intent boundary"
    if action in ("dispatch", "resume"):
        if hold_error := check_child_plan_base_ci(context, payload, entry):
            return hold_error
        entry["status"] = IN_PROGRESS
        _save_progress(context, start_time, payload)
        error = _run_one_child(context, payload, entry, resume=action == "resume", run_child=run_child)
        if error:
            return error
        entry["status"] = REVIEW_DONE
        _save_progress(context, start_time, payload)
    error = _merge_ready_child(context, payload, entry)
    _save_progress(context, start_time, payload)
    return error


def _drive_children(
    context: FlowContext, start_time: str, payload: dict[str, Any], *, run_child: ChildPipelineRunner | None = None
) -> StageResult:
    progress = payload[PROGRESS_KEY]
    total = len(progress)
    for entry in progress:
        error = _advance_child(context, start_time, payload, entry, run_child=run_child)
        if error:
            if entry.get("status") not in (REVIEW_DONE, HELD):
                entry["status"] = FAILED
            _save_progress(context, start_time, payload)
            msg = f"Execute stage failed: sub-intent {entry['index']}/{total} '{entry['slug']}' {error}"
            return _stage_failure(context, FlowStage.EXECUTE, start_time, msg, **payload)
    context.log(f"Stage 3: all {total} sub-intent(s) merged into '{payload['plan_branch']}'.")
    return integrate_children(context, start_time, payload)


def run_children(
    context: FlowContext, start_time: str, payload: dict[str, Any], *, run_child: ChildPipelineRunner | None = None
) -> StageResult:
    try:
        for note in reconcile_with_origin(context.target_worktree, payload[PROGRESS_KEY], str(payload["plan_branch"])):
            context.log(f"Stage 3: {note} (origin wins).")
        return _drive_children(context, start_time, payload, run_child=run_child)
    # why: an exception reaching the pipeline would store a payload-less failure over the checkpointed progress
    except Exception as exc:
        logger.warning("%s failed (%s)", "sub-intent loop", type(exc).__name__)
        error = f"Execute stage failed: the sub-intent loop raised {type(exc).__name__}: {exc}"
        try:
            _save_progress(context, start_time, payload)
        except Exception as save_exc:
            logger.warning("%s failed (%s)", "progress checkpoint save", type(save_exc).__name__)
            # why: a failing save never replaces the original failure; it is reported next to it.
            error += f" (the progress checkpoint could not be saved either: {type(save_exc).__name__}: {save_exc})"
        return _stage_failure(context, FlowStage.EXECUTE, start_time, redact_agent_secrets(error), **payload)


def resume_children(
    context: FlowContext, previous: StageResult, *, run_child: ChildPipelineRunner | None = None
) -> StageResult:
    start_time = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = {**previous.payload, PROGRESS_KEY: [dict(e) for e in previous.payload[PROGRESS_KEY]]}
    payload["children"] = [dict(c) for c in payload.get("children") or [] if isinstance(c, dict)]
    context.log("Stage 3 resume: the plan was already decomposed; continuing its children, not the parent executor.")
    if payload.get("execution_branch"):
        context.execution_branch = str(payload["execution_branch"])
    return run_children(context, start_time, payload, run_child=run_child)
