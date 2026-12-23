from __future__ import annotations

import json
import os
import re
import sys
from typing import Any

from sandbox_executor.cli.commands._flow_terminal_acceptance import verify_and_sync_acceptance
from sandbox_executor.cli.commands._flow_terminal_card_move import move_card_to_in_review
from sandbox_executor.cli.commands._flow_terminal_gate import (
    GateSeams,
    TerminalVerdict,
    evaluate_terminal_gate,
    terminal_gate_report_line,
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
from sandbox_executor.redaction import redact_agent_secrets

_READY_MARKER_PREFIX = "<!-- holon-pr-ready:"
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
    status = "ready" if verdict.ready else "not_ready"
    next_action = (
        "the maintainer merges the pull request"
        if verdict.ready
        else f"clear the cause and rerun holon flow: {verdict.cause}"
    )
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


def _ready_comment_body(head_sha: str) -> str:
    body = (
        f"**Ready to merge** — head `{head_sha}` passed the terminal gate; "
        "this comment supersedes the earlier on-hold comment."
    )
    return f"{body}\n\n{_READY_MARKER_PREFIX}{head_sha} -->"


def _ready_comment_posted(comments: tuple[Any, ...], head_sha: str) -> bool:
    marker = f"{_READY_MARKER_PREFIX}{head_sha}"
    return any(isinstance(comment, dict) and marker in str(comment.get("body") or "") for comment in comments)


def _post_ready_comment(adapter: GitHubAdapter, pr_ref: str, verdict: TerminalVerdict) -> str | None:
    if not verdict.head_sha or _ready_comment_posted(verdict.comments, verdict.head_sha):
        return None
    res = adapter.gh_result(["pr", "comment", pr_ref, "--body", _ready_comment_body(verdict.head_sha)])
    if res.ok:
        return None
    return redact_agent_secrets(res.error or res.output or "gh pr comment failed")


def _notice_pr_number(verdict: TerminalVerdict) -> int | None:
    text = str(verdict.pr_number).strip()
    return int(text) if text.isdecimal() and int(text) > 0 else None


def _notify_calibrated(context: FlowContext, verdict: TerminalVerdict) -> None:
    pr_number = _notice_pr_number(verdict)
    if pr_number is not None:
        send_completion_notice(context.flow_slug, pr_number)


def _report_unmet_acceptance(acceptance: dict[str, Any]) -> None:
    unmet_boxes = acceptance.get("unmet_boxes") or []
    if cause := acceptance.get("cause"):
        print(f"Acceptance criteria not checked: {cause}", file=sys.stderr)
        if not unmet_boxes:
            return
    print("Unmet acceptance criteria (follow-up slice required):", file=sys.stderr)
    for box in unmet_boxes:
        print(f"  - {box}", file=sys.stderr)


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
        "status": "not_ready",
        "acceptance_verification": acceptance,
        "cause": cause,
        "next_action": next_action,
    }


def _record_acceptance(path: str, state: dict[str, Any], acceptance: dict[str, Any]) -> dict[str, Any] | None:
    if not acceptance.get("checked"):
        return state
    if acceptance.get("verified") is not True:
        _write_state_file(path, _unmet_acceptance_state(state, acceptance))
        _report_unmet_acceptance(acceptance)
        return None
    verified_state = {**state, "acceptance_verification": acceptance}
    _write_state_file(path, verified_state)
    if acceptance.get("unmet_boxes"):
        _report_unmet_acceptance(acceptance)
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


def apply_terminal_gate(context: FlowContext, pipeline_exit: int, result_dict: dict[str, Any]) -> int:
    path = state_file_path(context.target_worktree, context.flow_slug)
    result_dict["state_file"] = path
    if pipeline_exit != 0:
        parked = limit_parked_exit_code(context.stage_results.values()) == LIMIT_PARKED_EXIT_CODE
        _write_state_file(path, _limit_parked_state(context, path) if parked else _halted_state(context, path))
        # why: a limit-parked flow is resumed after the quota reset and keeps its issue; a halted flow gives it back
        if not parked:
            release_flow_work_item(context)
        return pipeline_exit
    seams = GateSeams(adapter=GitHubAdapter(context.target_worktree, review_proxy_env(context)))
    verdict = evaluate_terminal_gate(seams, context.execution_branch or "", _review_pr_number(context))
    state = _verdict_state(context, verdict, path)
    _write_state_file(path, state)
    print(terminal_gate_report_line(verdict), file=sys.stderr)
    if not verdict.ready:
        return 1
    acceptance = verify_and_sync_acceptance(seams.adapter, context, verdict)
    state_with_acceptance = _record_acceptance(path, state, acceptance)
    if state_with_acceptance is None:
        return 1
    state = state_with_acceptance
    comment_error = _post_ready_comment(seams.adapter, verdict.pr_number, verdict)
    if comment_error is not None:
        print(
            f"WARNING: Failed to post the Ready to merge comment on PR {verdict.pr_number}: {comment_error}",
            file=sys.stderr,
        )
        state = {**state, "comment_error": comment_error}
        _write_state_file(path, state)
    state = _record_card_move(seams.adapter, context, path, state)
    _notify_calibrated(context, verdict)
    return 0
