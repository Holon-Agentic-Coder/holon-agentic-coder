from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.dispatch import _stage_failure
from sandbox_executor.flow.git_refs import _append_superseding_execution_row
from sandbox_executor.flow.partial_head import FAILED_EXECUTION_STATUSES
from sandbox_executor.flow.stage_status import _branch_leaf_id, _context_intent_id
from sandbox_executor.flow.stages.touch_set_guard import superseding_failure_row
from sandbox_executor.git import EMPTY_DIFF_FAILURE_REASON, EMPTY_DIFF_STATUS, empty_diff_summary, run_git
from sandbox_executor.preflight_model_error import UNKNOWN_MODEL_SUMMARY_RE
from sandbox_executor.redaction import redact_agent_secrets

_DISCARD_HALT_FAILURE_REASON = "discard_halt"
_MAX_HALT_REASON_CHARS = 500
_METRIC_ROW = re.compile(r"\|\s*([a-zA-Z_0-9]+)\s*\|\s*([0-9.\-]+)\s*\|")
# why: the executor's discard notes land in one of these headings; the first non-empty body wins.
_HALT_REASON_HEADINGS = (
    ("## Halt Reason",),
    ("## Discard Criterion", "## Discard Reason"),
    ("## Summary",),
)


def empty_diff_failure(
    context: FlowContext,
    start_time: str,
    exec_branch: str,
    summary_row: dict[str, Any] | None,
    base_payload: dict[str, Any],
) -> StageResult:
    # why: an empty_diff row would mask the executor's own recorded status, which is the truth for a halt.
    halt = _deliberate_halt(context, exec_branch, summary_row, base_payload)
    if halt is not None:
        return _halted_needs_recut_result(context, start_time, halt, base_payload)
    guard_summary = empty_diff_summary(str(context.plan_branch))
    outcome, recorded = _empty_diff_outcome(context, exec_branch, summary_row, base_payload, guard_summary)
    guard_payload = {
        **base_payload,
        "status": EMPTY_DIFF_STATUS,
        "failure_reason": EMPTY_DIFF_FAILURE_REASON,
        "container_status": base_payload["status"],
        "superseding_row_recorded": recorded,
    }
    return _stage_failure(
        context,
        FlowStage.EXECUTE,
        start_time,
        f"Execute stage failed: {_failure_lead(context, summary_row, guard_summary)}; {outcome}; "
        "no PR will be created or updated.",
        **guard_payload,
    )


def _deliberate_halt(
    context: FlowContext,
    exec_branch: str,
    summary_row: dict[str, Any] | None,
    base_payload: dict[str, Any],
) -> dict[str, str] | None:
    if base_payload.get("exit_code") != 0:
        return None
    container_status = str(base_payload.get("status") or "")
    if container_status in FAILED_EXECUTION_STATUSES:
        return None
    if summary_row is not None and UNKNOWN_MODEL_SUMMARY_RE.search(str(summary_row.get("summary") or "")):
        return None
    record = _committed_execution_record(context, exec_branch, str(base_payload.get("execution_id") or ""))
    if record is None or _metric_value(record, "success_actual") != 0.0:
        return None
    reason = _halt_reason(record)
    if not reason:
        return None
    return {"halt_reason": reason, "container_status": container_status}


def _committed_execution_record(context: FlowContext, exec_branch: str, exec_id: str) -> str | None:
    if not exec_id:
        return None
    ref = f"refs/remotes/origin/{exec_branch}"
    res = run_git(["show", f"{ref}:executions/{exec_id}.md"], cwd=context.target_worktree, check=False)
    if res.returncode != 0 or not isinstance(res.stdout, str):
        return None
    return res.stdout


def _metric_value(markdown: str, name: str) -> float | None:
    # why: records may repeat the metric with differing values; the last parseable row is the latest verdict.
    value: float | None = None
    for metric, raw in _METRIC_ROW.findall(markdown):
        if metric != name:
            continue
        try:
            value = float(raw)
        except ValueError:
            continue
    return value


def _halt_reason(markdown: str) -> str:
    for headings in _HALT_REASON_HEADINGS:
        reason = _section_body(markdown, headings)
        if reason:
            return reason
    return ""


def _section_body(markdown: str, headings: tuple[str, ...]) -> str:
    lines = markdown.splitlines()
    for index, line in enumerate(lines):
        stripped = line.strip().casefold()
        if not stripped.startswith("## ") or not any(stripped.startswith(heading.casefold()) for heading in headings):
            continue
        body: list[str] = []
        for follow in lines[index + 1 :]:
            if follow.startswith("## "):
                break
            body.append(follow)
        return "\n".join(body).strip()
    return ""


def _halted_needs_recut_result(
    context: FlowContext,
    start_time: str,
    halt: dict[str, str],
    base_payload: dict[str, Any],
) -> StageResult:
    reason = redact_agent_secrets(halt["halt_reason"])[:_MAX_HALT_REASON_CHARS]
    error = (
        "Execute stage halted: the executor deliberately halted on a plan discard criterion with no code "
        f"changes: '{reason}'; amend the intent or plan and resume the flow from its checkpoint with --amend-intent "
        "before Stage 3 can run again; no PR will be created or updated."
    )
    context.log(error)
    result = StageResult(
        stage=FlowStage.EXECUTE,
        status=StageStatus.HALTED_NEEDS_RECUT,
        start_time=start_time,
        end_time=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        payload={
            **base_payload,
            "failure_reason": _DISCARD_HALT_FAILURE_REASON,
            "halt_reason": reason,
            "container_status": halt["container_status"],
            "intent_id": _context_intent_id(context),
            "plan_id": _branch_leaf_id(context.plan_branch),
            "intent_branch": context.intent_branch,
            "plan_branch": context.plan_branch,
        },
        error=error,
    )
    context.stage_results[FlowStage.EXECUTE.value] = result
    return result


def _failure_lead(context: FlowContext, summary_row: dict[str, Any] | None, guard_summary: str) -> str:
    if summary_row is None:
        return guard_summary
    summary = summary_row.get("summary")
    if not (isinstance(summary, str) and UNKNOWN_MODEL_SUMMARY_RE.search(summary)):
        return guard_summary
    model = summary_row.get("model") or context.model
    agent = summary_row.get("agent") or context.agent
    return f"the runner did not recognise model '{model}' ({agent})"


def _empty_diff_outcome(
    context: FlowContext,
    exec_branch: str,
    summary_row: dict[str, Any] | None,
    base_payload: dict[str, Any],
    guard_summary: str,
) -> tuple[str, bool]:
    exec_id, container_status = base_payload["execution_id"], base_payload["status"]
    agent_exit = f"the executor agent exited with code {base_payload['exit_code']}"
    if summary_row is None:
        outcome = (
            f"{agent_exit} but '{exec_branch}' carries no executions.jsonl summary row for {exec_id}, "
            "so no superseding row was recorded"
        )
        return outcome, False
    if container_status in FAILED_EXECUTION_STATUSES:
        detail = summary_row.get("summary") or "no summary"
        outcome = (
            f"{agent_exit} and the container already recorded status '{container_status}': {detail}; "
            "no superseding row was written"
        )
        return outcome, False
    superseding = superseding_failure_row(summary_row, EMPTY_DIFF_STATUS, EMPTY_DIFF_FAILURE_REASON, guard_summary)
    write_error = _append_superseding_execution_row(context, exec_branch, superseding)
    if write_error is not None:
        context.log(f"Warning: could not record the empty-diff failure row on '{exec_branch}': {write_error}")
        outcome = (
            f"{agent_exit} and the container recorded status '{container_status}', but recording the "
            f"superseding '{EMPTY_DIFF_STATUS}' row (failure_reason '{EMPTY_DIFF_FAILURE_REASON}') failed, "
            f"so the ledger still shows '{container_status}': {write_error}"
        )
        return outcome, False
    outcome = (
        f"{agent_exit} and the container recorded status '{container_status}'; recorded a superseding "
        f"status '{EMPTY_DIFF_STATUS}' row (failure_reason '{EMPTY_DIFF_FAILURE_REASON}')"
    )
    return outcome, True
