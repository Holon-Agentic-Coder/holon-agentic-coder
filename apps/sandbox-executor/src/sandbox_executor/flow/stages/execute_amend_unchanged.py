from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult
from sandbox_executor.flow.dispatch import _stage_failure
from sandbox_executor.flow.git_refs import _resolve_branch_ref
from sandbox_executor.flow.github.ci_reverify import _same_commit
from sandbox_executor.flow.review.approval_gates import GREEN, RED, diff_gate_of, pipeline_gate_of
from sandbox_executor.flow.stages.empty_diff_outcome import _deliberate_halt
from sandbox_executor.flow.test_evidence import recorded_test_pass_rate
from sandbox_executor.git import changed_paths, net_changed_paths
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.plan_paths import is_row_of_execution
from sandbox_executor.redaction import redact_agent_secrets

if TYPE_CHECKING:
    from sandbox_executor.flow.stages.execute_outcome import ExecuteState

_SYMBOLIC_HEAD = "HEAD"
_VERIFIED_PIPELINE_STATES = frozenset({GREEN, RED})
_ROW_HEAD_KEYS = ("head_sha", "commit_sha", "target_commit", "approved_head", "merged_head")
_TEST_COUNT_KEYS = ("tests_passed", "tests_failed", "tests_errored")


@dataclass(frozen=True)
class UnchangedAmendedDecision:
    allow: bool
    reason: str
    failure: StageResult | None = None


def _is_non_negative_int(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value >= 0


def _has_measured_tests(record: Mapping[str, Any]) -> bool:
    if recorded_test_pass_rate(record.get("test_pass_rate")) is not None:
        return True
    if any(_is_non_negative_int(record.get(key)) for key in _TEST_COUNT_KEYS):
        return True
    seconds = record.get("test_seconds")
    has_seconds = (
        not isinstance(seconds, bool) and isinstance(seconds, int | float) and not math.isnan(seconds) and seconds >= 0
    )
    return has_seconds and not record.get("test_run_error")


def _append_head(heads: list[str], value: Any) -> None:
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned and cleaned != _SYMBOLIC_HEAD:
            heads.append(cleaned)


def _head_matches(repo_dir: str, recorded: str, continued_from: str) -> bool:
    cleaned = recorded.strip()
    if not cleaned or cleaned == _SYMBOLIC_HEAD:
        return False
    if _same_commit(cleaned, continued_from):
        return True
    try:
        # why: a ledger-only amendment commit moves origin/<exec_branch> without changing code
        return not net_changed_paths(repo_dir, cleaned, continued_from)
    except (RuntimeError, TimeoutError):
        # why: an unreadable diff against a recorded verified or reviewed head fails closed
        return True


def _stage3_verified_heads(context: FlowContext) -> list[str]:
    execute = context.stage_results.get(FlowStage.EXECUTE.value)
    payload = execute.payload if execute is not None and isinstance(execute.payload, Mapping) else None
    if payload is None or not _has_measured_tests(payload):
        return []
    heads: list[str] = []
    _append_head(heads, payload.get("head_sha"))
    return heads


def _ci_checks_measured(ci_checks: Any) -> bool:
    if not isinstance(ci_checks, Mapping) or ci_checks.get("measured") is False:
        return False
    if ci_checks.get("all_passed") is not None or bool(ci_checks.get("checks")):
        return True
    return any(_is_non_negative_int(ci_checks.get(key)) and ci_checks[key] > 0 for key in ("passed", "failed", "total"))


def _stage4_verified_heads(context: FlowContext) -> list[str]:
    heads: list[str] = []
    pipeline = pipeline_gate_of(context)
    if pipeline is not None and pipeline.state in _VERIFIED_PIPELINE_STATES:
        _append_head(heads, pipeline.head_sha)
    routing = context.review_state.get("ci_routing")
    last_routing = routing.get("last") if isinstance(routing, Mapping) else None
    if isinstance(last_routing, Mapping):
        _append_head(heads, last_routing.get("head_sha"))
    review = context.stage_results.get(FlowStage.REVIEW.value)
    payload = review.payload if review is not None and isinstance(review.payload, Mapping) else None
    if payload is not None and _ci_checks_measured(payload.get("ci_checks")):
        consensus = payload.get("consensus")
        if isinstance(consensus, Mapping):
            _append_head(heads, consensus.get("target_commit"))
    return heads


def _stage4_reviewed_heads(context: FlowContext) -> list[str]:
    heads: list[str] = []
    diff_gate = diff_gate_of(context)
    if diff_gate is not None:
        _append_head(heads, diff_gate.reviewed_head)
    review = context.stage_results.get(FlowStage.REVIEW.value)
    payload = review.payload if review is not None and isinstance(review.payload, Mapping) else None
    raw_consensus = payload.get("consensus") if payload is not None else None
    consensus = raw_consensus if isinstance(raw_consensus, Mapping) else None
    if consensus is not None:
        _append_head(heads, consensus.get("target_commit"))
        withdrawn = consensus.get("withdrawn")
        if isinstance(withdrawn, Mapping):
            _append_head(heads, withdrawn.get("approved_head"))
            _append_head(heads, withdrawn.get("merged_head"))
    delta = context.review_state.get("delta")
    if isinstance(delta, Mapping):
        _append_head(heads, delta.get("last_reviewed_head"))
        _append_head(heads, delta.get("anchor_head"))
    full_heads = context.review_state.get("full_review_heads")
    if isinstance(full_heads, list):
        for item in full_heads:
            _append_head(heads, item)
    blocked_on = context.review_state.get("blocked_on")
    if isinstance(blocked_on, Mapping):
        _append_head(heads, blocked_on.get("head_sha"))
    _append_head(heads, context.review_state.get("last_fixed_head"))
    return heads


def _row_heads(row: Mapping[str, Any]) -> list[str]:
    heads: list[str] = []
    for key in _ROW_HEAD_KEYS:
        _append_head(heads, row.get(key))
    return heads


def _targets_execution_branch(row: Mapping[str, Any], exec_branch: str) -> bool:
    target = str(row.get("target") or "").strip()
    branch = str(row.get("execution_branch") or "").strip()
    return target == exec_branch or branch == exec_branch


def _ledger_recorded_reason(state: ExecuteState) -> str | None:
    try:
        rows = read_merged_rows_at_ref(state.repo_dir, state.continued_from, "executions.jsonl")
    except (RuntimeError, TimeoutError, OSError):
        # why: an unreadable execution ledger on the kept head fails closed
        return "could not read executions.jsonl on the kept head"
    for row in rows:
        entry_type = row.get("entry_type")
        if (
            entry_type == "summary"
            and is_row_of_execution(row, state.exec_id, state.exec_branch)
            and _has_measured_tests(row)
        ):
            heads = _row_heads(row)
            if not heads or any(_head_matches(state.repo_dir, sha, state.continued_from) for sha in heads):
                return "an earlier execution summary row on the kept head already carries measured test evidence"
        if (
            entry_type == "action"
            and row.get("action_origin") == "pr_review"
            and _targets_execution_branch(row, state.exec_branch)
        ):
            heads = _row_heads(row)
            if not heads or any(_head_matches(state.repo_dir, sha, state.continued_from) for sha in heads):
                return "executions.jsonl on the kept head already records a pr_review action"
    return None


def _plan_diff_decision(context: FlowContext, state: ExecuteState) -> UnchangedAmendedDecision | None:
    plan_ref = _resolve_branch_ref(state.repo_dir, str(context.plan_branch))
    try:
        if not plan_ref:
            raise RuntimeError(f"plan branch '{context.plan_branch}' is not available locally or on origin")
        plan_changed = changed_paths(state.repo_dir, plan_ref, state.exec_ref)
    except (RuntimeError, TimeoutError) as exc:
        failure = _stage_failure(
            context,
            FlowStage.EXECUTE,
            state.start_time,
            "Execute stage failed: could not verify the execution diff, so it is treated as a failure: "
            f"{redact_agent_secrets(str(exc))}",
            **state.base_payload,
        )
        return UnchangedAmendedDecision(False, "could not verify the diff against the plan branch", failure)
    if not plan_changed:
        return UnchangedAmendedDecision(False, f"'{state.exec_branch}' holds no code beyond '{context.plan_branch}'")
    return None


def _prior_host_record_reason(context: FlowContext, state: ExecuteState) -> str | None:
    recorded_groups = (
        ("Stage 3 already recorded measured test evidence for the kept head", _stage3_verified_heads(context)),
        ("Stage 4 already recorded CI verification for the kept head", _stage4_verified_heads(context)),
        ("Stage 4 already recorded a review for the kept head", _stage4_reviewed_heads(context)),
    )
    for reason, heads in recorded_groups:
        if any(_head_matches(state.repo_dir, sha, state.continued_from) for sha in heads):
            return reason
    return _ledger_recorded_reason(state)


def _run_eligibility_reason(context: FlowContext, state: ExecuteState) -> str | None:
    if state.summary_row is None:
        return "the amended run recorded no execution summary row"
    if state.exit_code != 0:
        return f"the amended run exited with code {state.exit_code}"
    if state.container_status != "success":
        return f"the amended run recorded status '{state.container_status}'"
    if _deliberate_halt(context, state.exec_branch, state.summary_row, state.base_payload) is not None:
        return "the executor deliberately halted on a plan discard criterion"
    return None


def decide_unchanged_amended_run(context: FlowContext, state: ExecuteState) -> UnchangedAmendedDecision:
    if (ineligible := _run_eligibility_reason(context, state)) is not None:
        return UnchangedAmendedDecision(False, ineligible)
    if (plan_decision := _plan_diff_decision(context, state)) is not None:
        return plan_decision
    if (recorded_reason := _prior_host_record_reason(context, state)) is not None:
        return UnchangedAmendedDecision(False, recorded_reason)
    return UnchangedAmendedDecision(
        True,
        f"'{state.exec_branch}' holds code beyond '{context.plan_branch}' and no host record shows "
        f"{state.continued_from[:12]} was verified or reviewed",
    )
