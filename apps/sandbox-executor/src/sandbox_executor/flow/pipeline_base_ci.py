from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from sandbox_executor.base_ci_gate import BaseCiVerdict
from sandbox_executor.base_ci_red_wait import (
    RED_VERDICTS,
    polling_seams,
    red_wait_seconds_from_env,
    wait_while_base_is_red,
)
from sandbox_executor.base_ci_wait_record import WaitingRecord
from sandbox_executor.budgets import _ACTIVE_STAGE_TIMER
from sandbox_executor.flow.checkpoint_discovery import _checkpoint_names, get_default_checkpoint_path
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult
from sandbox_executor.flow.dispatch import _stage_failure
from sandbox_executor.flow.github import ci_head_checks

_BASE_CI_WAIT_KEY = "base_ci_wait_seconds"


def _verdicts_waited_out(context: FlowContext) -> frozenset[str]:
    return frozenset() if context.is_child_flow or red_wait_seconds_from_env() == 0 else RED_VERDICTS


def _wait_while_base_is_red(context: FlowContext, verdict: BaseCiVerdict) -> BaseCiVerdict:
    # why: a child's base is its parent's plan branch, and the parent runs one child at a time, so nothing would repair
    # why: that branch during a wait; the child is held and its parent ends
    if verdict.proceed or context.is_child_flow:
        return verdict
    checkpoint = get_default_checkpoint_path(context.target_worktree, _checkpoint_names(context.intent_data)[1])
    seams = polling_seams(context.target_worktree, ci_head_checks)
    return wait_while_base_is_red(context, verdict, ci_head_checks, seams, WaitingRecord(Path(checkpoint)))


def _exclude_base_ci_wait(context: FlowContext, verdict: BaseCiVerdict) -> BaseCiVerdict:
    if verdict.waited_seconds > 0:
        if (timer := _ACTIVE_STAGE_TIMER.get()) is not None:
            timer.credit(verdict.waited_seconds)
        context.log(f"Stage 3 excludes {verdict.waited_seconds:.1f}s of base CI wait on {verdict.branch}.")
    return verdict


def _refuse_execution(context: FlowContext, verdict: BaseCiVerdict) -> StageResult:
    started = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return _stage_failure(context, FlowStage.EXECUTE, started, verdict.message(), base_ci=verdict.as_record())


def _record_base_ci_wait(result: StageResult, verdict: BaseCiVerdict) -> StageResult:
    result.payload = {**result.payload, _BASE_CI_WAIT_KEY: verdict.waited_seconds}
    return result
