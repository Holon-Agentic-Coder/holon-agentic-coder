from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import replace
from typing import Any

from sandbox_executor.cli.commands._flow_terminal_acceptance import (
    STALE_TICK_ERROR,
    clear_stale_acceptance,
    reported_stale_tick_error,
    resolve_issue_number,
    verify_and_sync_acceptance,
)
from sandbox_executor.cli.commands._flow_terminal_card_move import move_card_to_in_review
from sandbox_executor.cli.commands._flow_terminal_closing import (
    hold_closing_keyword,
    post_ready_comment,
    restore_closing_keyword,
    withdraw_every_ready_comment,
    withdraw_ready_comments,
)
from sandbox_executor.cli.commands._flow_terminal_gate import (
    GateSeams,
    TerminalVerdict,
    evaluate_terminal_gate,
    terminal_gate_report_line,
)
from sandbox_executor.cli.commands._flow_terminal_independent_check import (
    report_unmet_acceptance,
    unmet_acceptance_exit_code,
    unmet_acceptance_status,
    verdict_status,
)
from sandbox_executor.cli.commands._flow_terminal_tokens import stage_token_totals
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.limit_wait import BEYOND_WINDOW, LIMIT_WAIT_KEY, limit_parked_exit_code
from sandbox_executor.flow.review.proxy_env import review_proxy_env
from sandbox_executor.flow.stage_status import _PIPELINE_STOP_STATUSES
from sandbox_executor.flow.stages.intent import release_flow_work_item
from sandbox_executor.flow_completion_notice import send_completion_notice
from sandbox_executor.flow_limits import LIMIT_PARKED_EXIT_CODE
from sandbox_executor.orchestration.flow_exit import AWAITING_INDEPENDENT_CHECK_EXIT_CODE
from sandbox_executor.redaction import redact_agent_secrets

_STAGE_ORDER = ("intent", "plan", "execute", "review", "calibrate")
_SLUG_UNSAFE = re.compile(r"[^a-zA-Z0-9_-]")


def state_file_path(target_worktree: str, slug: str) -> str:
    clean = _SLUG_UNSAFE.sub("-", slug).strip("-") or "default"
    return os.path.join(target_worktree, ".holon", "flow", f"state-{clean}.json")


def _stage_reached(context: FlowContext) -> str:
    reached = [stage for stage in _STAGE_ORDER if stage in context.stage_results]
    return reached[-1] if reached else ""


def _review_payload(context: FlowContext) -> dict[str, Any]:
    review = context.stage_results.get("review")
    payload = review.payload if review else {}
    return payload if isinstance(payload, dict) else {}


def _review_pr_number(context: FlowContext) -> int | None:
    payload = _review_payload(context)
    consensus = payload.get("consensus") or {}
    number = consensus.get("pr_number") if isinstance(consensus, dict) else None
    if not number and isinstance(payload.get("pr"), dict):
        number = payload["pr"].get("pr_number")
    if not isinstance(number, int | str):
        return None
    try:
        parsed = int(number)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _calibration_ev_of(context: FlowContext) -> Any:
    calibrate = context.stage_results.get("calibrate")
    payload = calibrate.payload if calibrate else {}
    return payload.get("calibration_ev") if isinstance(payload, dict) else None


def _halt_cause(context: FlowContext) -> str:
    for stage in reversed(_STAGE_ORDER):
        result = context.stage_results.get(stage)
        if result and result.status in _PIPELINE_STOP_STATUSES:
            return redact_agent_secrets(str(result.error or f"the {stage} stage halted"))
    return "the pipeline halted"


def _halted_state(context: FlowContext, path: str) -> dict[str, Any]:
    return {
        "status": "halted",
        "pr_number": None,
        "head_sha": None,
        "stage_reached": _stage_reached(context),
        "consensus": _review_payload(context).get("consensus"),
        "calibration_ev": _calibration_ev_of(context),
        "merge_state": None,
        "ci": None,
        "calibration": None,
        "next_action": f"resolve the halt, then resume holon flow; state file at {path}",
        "stage_token_totals": stage_token_totals(context),
        "step_timings": context.step_timings,
        "slug": context.flow_slug,
        "cause": _halt_cause(context),
    }


def _limit_park_marker(context: FlowContext) -> dict[str, Any] | None:
    for stage in reversed(_STAGE_ORDER):
        result = context.stage_results.get(stage)
        marker = (result.payload or {}).get(LIMIT_WAIT_KEY) if result else None
        if isinstance(marker, dict) and marker.get("status") == BEYOND_WINDOW:
            return marker
    return None


def _limit_parked_state(context: FlowContext, path: str) -> dict[str, Any]:
    marker = _limit_park_marker(context) or {}
    resume_after = str(marker.get("resume_after") or "the quota reset")
    state = _halted_state(context, path)
    state["status"] = "parked"
    state["next_action"] = f"after the quota reset at {resume_after}, resume holon flow; state file at {path}"
    state["cause"] = redact_agent_secrets(
        f"the runner is out of quota; the reset at {resume_after} lies beyond the wait window"
    )
    return state


def _verdict_state(context: FlowContext, verdict: TerminalVerdict, path: str) -> dict[str, Any]:
    status, next_action = verdict_status(verdict)
    return {
        "status": status,
        "pr_number": verdict.pr_number,
        "head_sha": verdict.head_sha,
        "stage_reached": _stage_reached(context),
        "consensus": _review_payload(context).get("consensus"),
        "calibration_ev": _calibration_ev_of(context),
        "merge_state": verdict.merge_state,
        "ci": verdict.ci,
        "calibration": verdict.calibration,
        "next_action": next_action,
        "stage_token_totals": stage_token_totals(context),
        "step_timings": context.step_timings,
        "slug": context.flow_slug,
        "cause": verdict.cause,
    }


def _write_state_file(path: str, record: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(record, handle, indent=2, sort_keys=True)


def _hold_closing_keyword(adapter: GitHubAdapter, context: FlowContext, pr_number: str) -> str | None:
    issue_number = resolve_issue_number(context)
    # why: without the gh CLI no pull request body can be read or written, and the card move reports it
    if context.dry_run or issue_number is None or not pr_number or not adapter.available:
        return None
    failure = hold_closing_keyword(adapter, pr_number, issue_number)
    if failure is None:
        return None
    return redact_agent_secrets(f"the pull request body could not be rewritten to Refs #{issue_number}: {failure}")


def _restore_closing_keyword(adapter: GitHubAdapter, context: FlowContext, pr_number: str) -> str | None:
    issue_number = resolve_issue_number(context)
    # why: without the gh CLI no pull request body can be read or written, and the card move reports it
    if context.dry_run or issue_number is None or not pr_number or not adapter.available:
        return None
    failure = restore_closing_keyword(adapter, pr_number, issue_number)
    return None if failure is None else redact_agent_secrets(f"the closing keyword could not be restored: {failure}")


def _withdraw_earlier_ready_comments(
    adapter: GitHubAdapter, verdict: TerminalVerdict, current_head: str | None, verdict_line: str
) -> str | None:
    failure = withdraw_ready_comments(adapter, verdict.comments, current_head, verdict_line)
    if failure is not None:
        print(f"WARNING: {failure} on PR {verdict.pr_number}", file=sys.stderr)
    return failure


def _notice_pr_number(verdict: TerminalVerdict) -> int | None:
    text = str(verdict.pr_number).strip()
    return int(text) if text.isdecimal() and int(text) > 0 else None


def _notify_calibrated(context: FlowContext, verdict: TerminalVerdict) -> None:
    pr_number = _notice_pr_number(verdict)
    if pr_number is not None:
        send_completion_notice(context.flow_slug, pr_number)


def _unmet_acceptance_state(base_state: dict[str, Any], acceptance: dict[str, Any]) -> dict[str, Any]:
    cause = "unmet acceptance criteria on linked issue"
    next_action = "address the unmet acceptance criteria in a follow-up slice and rerun holon flow"
    if unchecked_cause := acceptance.get("cause"):
        cause = unchecked_cause
        next_action = f"clear the cause and rerun holon flow: {unchecked_cause}"
        if acceptance.get("unmet_boxes"):
            next_action = f"{next_action}; address the unmet acceptance criteria in a follow-up slice"
    return {
        **base_state,
        "status": unmet_acceptance_status(acceptance),
        "acceptance_verification": acceptance,
        "cause": cause,
        "next_action": next_action,
    }


def _record_acceptance(path: str, state: dict[str, Any], acceptance: dict[str, Any]) -> dict[str, Any] | None:
    if not acceptance.get("checked"):
        return state
    if acceptance.get("verified") is not True:
        _write_state_file(path, _unmet_acceptance_state(state, acceptance))
        report_unmet_acceptance(acceptance)
        return None
    verified_state = {**state, "acceptance_verification": acceptance}
    _write_state_file(path, verified_state)
    if acceptance.get("unmet_boxes"):
        report_unmet_acceptance(acceptance)
    return verified_state


def _record_card_move(adapter: GitHubAdapter, context: FlowContext, path: str, state: dict[str, Any]) -> dict[str, Any]:
    card_move = move_card_to_in_review(adapter, context)
    if card_move.get("error"):
        print(
            f"WARNING: Failed to move issue #{card_move.get('issue_number')} card to In review: {card_move['error']}",
            file=sys.stderr,
        )
    # why: flows without a linked issue omit card_move from state just like acceptance_verification
    if card_move.get("reason") == "no_linked_issue":
        return state
    updated = {**state, "card_move": card_move}
    _write_state_file(path, updated)
    return updated


def _not_ready_after_ready_gate(path: str, state: dict[str, Any], cause: str) -> int:
    next_action = f"clear the cause and rerun holon flow: {cause}"
    _write_state_file(path, {**state, "status": "not_ready", "cause": cause, "next_action": next_action})
    print(f"holon flow terminal gate: not ready: {cause}", file=sys.stderr)
    return 1


def _ready_record_errors(adapter: GitHubAdapter, verdict: TerminalVerdict, summary: str | None) -> dict[str, str]:
    errors: dict[str, str] = {}
    if comment_error := post_ready_comment(adapter, verdict, summary):
        print(
            f"WARNING: Failed to post the terminal gate comment on PR {verdict.pr_number}: {comment_error}",
            file=sys.stderr,
        )
        errors["comment_error"] = comment_error
    verdict_line = f"ready at head `{verdict.head_sha}`" + (f"; acceptance: {summary}" if summary else "")
    if withdrawal_error := _withdraw_earlier_ready_comments(adapter, verdict, verdict.head_sha, verdict_line):
        errors["ready_withdrawal_error"] = withdrawal_error
    return errors


def _finish_ready_gate(
    adapter: GitHubAdapter, context: FlowContext, path: str, verdict: TerminalVerdict, state: dict[str, Any]
) -> int:
    if verdict.awaits_independent_check:
        if withdrawal_error := _withdraw_earlier_ready_comments(adapter, verdict, None, verdict.cause):
            state = {**state, "ready_withdrawal_error": withdrawal_error}
            _write_state_file(path, state)
        if (state.get("acceptance_verification") or {}).get("unmet_boxes"):
            return _not_ready_after_ready_gate(path, state, "unmet acceptance criteria on linked issue")
        _notify_calibrated(context, verdict)
        return AWAITING_INDEPENDENT_CHECK_EXIT_CODE
    acceptance = state.get("acceptance_verification") or {}
    record_errors = _ready_record_errors(adapter, verdict, acceptance.get("summary"))
    if record_errors:
        state = {**state, **record_errors}
        _write_state_file(path, state)
    keyword_stays_held = acceptance.get("all_met", True) is not True or bool(record_errors)
    restore_error = None if keyword_stays_held else _restore_closing_keyword(adapter, context, verdict.pr_number)
    if restore_error is not None:
        if withdrawal_error := withdraw_every_ready_comment(adapter, verdict.pr_number, f"not ready: {restore_error}"):
            print(f"WARNING: {withdrawal_error} on PR {verdict.pr_number}", file=sys.stderr)
            state = {**state, "ready_withdrawal_error": withdrawal_error}
        return _not_ready_after_ready_gate(path, state, restore_error)
    state = _record_card_move(adapter, context, path, state)
    _notify_calibrated(context, verdict)
    return 0


def _record_halt(context: FlowContext, path: str, pipeline_exit: int) -> int:
    parked = limit_parked_exit_code(context.stage_results.values()) == LIMIT_PARKED_EXIT_CODE
    state = _limit_parked_state(context, path) if parked else _halted_state(context, path)
    if (review_pr_number := _review_pr_number(context)) is not None:
        adapter = GitHubAdapter(context.target_worktree, review_proxy_env(context))
        if closing_rewrite_error := _hold_closing_keyword(adapter, context, str(review_pr_number)):
            state["closing_rewrite_error"] = closing_rewrite_error
        # why: a limit-parked flow judges its head again after the quota reset, so its ticks wait for that verdict
        stale_tick_failure = None if parked else clear_stale_acceptance(adapter, context, str(review_pr_number))
        state.update(reported_stale_tick_error(stale_tick_failure))
    _write_state_file(path, state)
    # why: a limit-parked flow is resumed after the quota reset and keeps its issue; a halted flow gives it back
    if not parked:
        release_flow_work_item(context)
    return pipeline_exit


def _gate_with_closing_keyword_held(seams: GateSeams, context: FlowContext) -> TerminalVerdict:
    review_pr_number = _review_pr_number(context)
    hold_failure = None
    if review_pr_number is not None:
        hold_failure = _hold_closing_keyword(seams.adapter, context, str(review_pr_number))
    verdict = evaluate_terminal_gate(seams, context.execution_branch or "", review_pr_number)
    if review_pr_number is None:
        hold_failure = _hold_closing_keyword(seams.adapter, context, verdict.pr_number)
    return verdict if hold_failure is None else replace(verdict, ready=False, cause=hold_failure)


def apply_terminal_gate(context: FlowContext, pipeline_exit: int, result_dict: dict[str, Any]) -> int:
    path = state_file_path(context.target_worktree, context.flow_slug)
    result_dict["state_file"] = path
    if pipeline_exit != 0:
        return _record_halt(context, path, pipeline_exit)
    seams = GateSeams(adapter=GitHubAdapter(context.target_worktree, review_proxy_env(context)))
    verdict = _gate_with_closing_keyword_held(seams, context)
    state = _verdict_state(context, verdict, path)
    _write_state_file(path, state)
    print(terminal_gate_report_line(verdict), file=sys.stderr)
    if not verdict.ready:
        _withdraw_earlier_ready_comments(seams.adapter, verdict, None, f"not ready: {verdict.cause}")
        if verdict.pr_number and (failure := clear_stale_acceptance(seams.adapter, context, verdict.pr_number)):
            _write_state_file(path, {**state, **reported_stale_tick_error(failure)})
        return 1
    acceptance = verify_and_sync_acceptance(seams.adapter, context, verdict)
    state = {**state, **reported_stale_tick_error(acceptance.pop(STALE_TICK_ERROR, None))}
    state_with_acceptance = _record_acceptance(path, state, acceptance)
    if state_with_acceptance is None:
        cause = str(acceptance.get("cause") or "the acceptance criteria could not be verified")
        _withdraw_earlier_ready_comments(seams.adapter, verdict, None, f"not ready: {cause}")
        return unmet_acceptance_exit_code(acceptance)
    return _finish_ready_gate(seams.adapter, context, path, verdict, state_with_acceptance)
