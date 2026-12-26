from __future__ import annotations

from datetime import UTC, datetime

from sandbox_executor.base_ci_gate import BaseCiVerdict
from sandbox_executor.budgets import _ACTIVE_STAGE_TIMER
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult
from sandbox_executor.flow.dispatch import _stage_failure

_BASE_CI_WAIT_KEY = "base_ci_wait_seconds"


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
