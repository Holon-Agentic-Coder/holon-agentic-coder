from __future__ import annotations

import json
import os
import re
import sys
from typing import Any

from sandbox_executor.cli.commands._flow_terminal_gate import (
    GateSeams,
    TerminalVerdict,
    evaluate_terminal_gate,
    terminal_gate_report_line,
)
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.stage_status import _PIPELINE_STOP_STATUSES
from sandbox_executor.redaction import redact_agent_secrets

_READY_MARKER_PREFIX = "<!-- holon-pr-ready:"
_STAGE_ORDER = ("intent", "plan", "execute", "review", "calibrate")
_SLUG_UNSAFE = re.compile(r"[^a-zA-Z0-9_-]")


def state_file_path(target_worktree: str, slug: str) -> str:
    clean = _SLUG_UNSAFE.sub("-", slug).strip("-") or "default"
    return os.path.join(target_worktree, ".holon", "flow", f"state-{clean}.json")


def _flow_slug(context: FlowContext) -> str:
    return str(context.intent_data.get("slug") or "").strip() or "default"


def _stage_reached(context: FlowContext) -> str:
    reached = [stage for stage in _STAGE_ORDER if stage in context.stage_results]
    return reached[-1] if reached else ""


def _review_payload(context: FlowContext) -> dict[str, Any]:
    review = context.stage_results.get("review")
    payload = review.payload if review else {}
    return payload if isinstance(payload, dict) else {}


def _consensus_of(context: FlowContext) -> Any:
    return _review_payload(context).get("consensus")


def _review_pr_number(context: FlowContext) -> int | None:
    payload = _review_payload(context)
    consensus = payload.get("consensus") or {}
    number = consensus.get("pr_number") if isinstance(consensus, dict) else None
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
        "consensus": _consensus_of(context),
        "calibration_ev": _calibration_ev_of(context),
        "merge_state": None,
        "ci": None,
        "calibration": None,
        "next_action": f"resolve the halt, then resume holon flow; state file at {path}",
        "step_timings": context.step_timings,
        "slug": _flow_slug(context),
        "cause": _halt_cause(context),
    }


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
        "consensus": _consensus_of(context),
        "calibration_ev": _calibration_ev_of(context),
        "merge_state": verdict.merge_state,
        "ci": verdict.ci,
        "calibration": verdict.calibration,
        "next_action": next_action,
        "step_timings": context.step_timings,
        "slug": _flow_slug(context),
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


def _post_ready_comment(adapter: GitHubAdapter, pr_ref: str, verdict: TerminalVerdict) -> None:
    if not verdict.head_sha or _ready_comment_posted(verdict.comments, verdict.head_sha):
        return
    adapter.post_comment(pr_ref, _ready_comment_body(verdict.head_sha))


def _gate_seams(target_worktree: str) -> GateSeams:
    return GateSeams(adapter=GitHubAdapter(target_worktree))


def apply_terminal_gate(context: FlowContext, pipeline_exit: int, result_dict: dict[str, Any]) -> int:
    path = state_file_path(context.target_worktree, _flow_slug(context))
    result_dict["state_file"] = path
    if pipeline_exit != 0:
        _write_state_file(path, _halted_state(context, path))
        return pipeline_exit
    verdict = evaluate_terminal_gate(
        _gate_seams(context.target_worktree), context.execution_branch or "", _review_pr_number(context)
    )
    _write_state_file(path, _verdict_state(context, verdict, path))
    print(terminal_gate_report_line(verdict), file=sys.stderr)
    if not verdict.ready:
        return 1
    _post_ready_comment(GitHubAdapter(context.target_worktree), verdict.pr_number, verdict)
    return 0
