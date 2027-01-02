from __future__ import annotations

import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sandbox_executor.budgets import _ACTIVE_STAGE_TIMER
from sandbox_executor.flow.calibrate_retry import _CalibrateAccountLimitError, classify_calibrate_error
from sandbox_executor.flow.calibrate_sync import _calibration_report_rel, discard_empty_calibrated_branch
from sandbox_executor.flow.calibrate_target_sync import (
    _leave_calibrated_branch,
    _retry_safe,
    make_calibrate_retry_sync,
)
from sandbox_executor.flow.checkpoint import save_checkpoint
from sandbox_executor.flow.checkpoint_guard import kept_dry_run_checkpoint
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.limit_wait import (
    LIMIT_WAIT_KEY,
    REPEATED_RESET,
    WAITING,
    LimitClock,
    LimitWaitDecision,
    _halt_line,
    _limit_marker,
    _unless_already_waited,
    decide_limit_wait,
)
from sandbox_executor.flow.telemetry import record_overhead_timing
from sandbox_executor.flow_limits import LIMIT_WAIT_MAX_SECONDS_ENV, active_flow_limits
from sandbox_executor.quota_park import (
    CALIBRATE_STAGE,
    RECORD_TIME_FORMAT,
    ExhaustedRunner,
    QuotaStop,
    attach_record,
    build_record,
)

_DEFAULT_LIMIT_CLOCK = LimitClock()
_UNSAFE_RETRY = "unsafe_retry"


def _halt_message(halt: _CalibrateAccountLimitHalt) -> str:
    if not halt.unsafe_retry:
        return _halt_line(FlowStage.CALIBRATE, halt.decision, halt.max_wait_seconds)
    runner = f"{halt.record.get('exhausted_agent')} / {halt.record.get('exhausted_model')}"
    resume_after = halt.record.get("resume_after")
    resume = f"resume with holon flow --checkpoint <the flow checkpoint> --from-stage {FlowStage.CALIBRATE.value}"
    return (
        f"Usage limit: {runner} is out of quota on stage {FlowStage.CALIBRATE.value} (resets {resume_after}), "
        "but the calibration attempt left a report change or a new /calibrated commit so it is not safe to wait "
        f"and retry automatically; halting. After resolving or after the reset, {resume}."
    )


class _CalibrateAccountLimitHalt(Exception):
    def __init__(
        self,
        record: dict[str, Any],
        decision: LimitWaitDecision,
        max_wait_seconds: int,
        *,
        unsafe_retry: bool = False,
    ) -> None:
        self.record = record
        self.decision = decision
        self.max_wait_seconds = max_wait_seconds
        self.unsafe_retry = unsafe_retry
        super().__init__(_halt_message(self))


@dataclass
class _CalibrateLimitWaitController:
    context: FlowContext
    start_time: str
    clock: LimitClock = field(default_factory=lambda: _DEFAULT_LIMIT_CLOCK)
    waited_resets: set[str] = field(default_factory=set)

    def handle_account_limit(self, error: Exception, retry_safe: Callable[[], bool]) -> None:
        now = self.clock.now()
        # why: the reset is read on the clock this wait runs on, by the one rule that classified the failure; the
        # why: reviewer ceiling plays no part in an account limit.
        failure = classify_calibrate_error(error, now, 0.0)
        recorded_at = now.strftime(RECORD_TIME_FORMAT)
        runner = ExhaustedRunner(self.context.agent, self.context.model)
        stop = QuotaStop(reset_at=failure.reset_at, account_wide=True, unknown_zone=failure.unknown_zone)
        record = build_record(CALIBRATE_STAGE, runner, stop, recorded_at)
        max_wait = active_flow_limits().limit_wait_max_seconds
        decision = _unless_already_waited(decide_limit_wait(record, now, max_wait), self.waited_resets)
        if decision.kind == WAITING and self.waited_resets:
            # why: a new relative reset on each attempt must still bound calibration to a single wait.
            decision = LimitWaitDecision(REPEATED_RESET, 0.0, record)
        if decision.kind != WAITING:
            raise _CalibrateAccountLimitHalt(record, decision, max_wait)
        if not retry_safe():
            self.context.log("Calibration attempt left a report change or a new /calibrated commit; not safe to wait.")
            raise _CalibrateAccountLimitHalt(record, decision, max_wait, unsafe_retry=True)
        self._wait_and_resume(runner, record, decision, max_wait)

    def _wait_and_resume(
        self,
        runner: ExhaustedRunner,
        record: dict[str, Any],
        decision: LimitWaitDecision,
        max_wait: int,
    ) -> None:
        payload: dict[str, Any] = {}
        attach_record(payload, record, self.context.log)
        payload[LIMIT_WAIT_KEY] = {
            "status": WAITING,
            "resume_after": record.get("resume_after"),
            "seconds": round(decision.seconds),
            "agent": runner.agent,
            "model": runner.model,
        }
        self.context.stage_results[FlowStage.CALIBRATE.value] = StageResult(
            stage=FlowStage.CALIBRATE,
            status=StageStatus.WAITING_FOR_LIMIT,
            start_time=self.start_time,
            payload=payload,
        )
        if self.context.checkpoint_path:
            kept_dry_run_checkpoint(self.context, self.context.checkpoint_path) or save_checkpoint(
                self.context, self.context.checkpoint_path
            )
        self.context.log(
            f"Usage limit: {runner.agent} / {runner.model} is out of quota on stage {FlowStage.CALIBRATE.value}; "
            f"waiting {decision.seconds:.0f}s until {record.get('resume_after')} "
            f"({LIMIT_WAIT_MAX_SECONDS_ENV}={max_wait}), then resuming {FlowStage.CALIBRATE.value} "
            "from where it stands on the same runner and model."
        )
        self.waited_resets.add(str(record.get("resume_after")))
        started = time.monotonic()
        timer = _ACTIVE_STAGE_TIMER.get()
        try:
            # why: the wait is the provider's time, not calibration work, so it is taken out of the stage budget.
            with timer.excluding_outside_budget_wait() if timer is not None else nullcontext():
                self.clock.sleep(decision.seconds)
        finally:
            elapsed = time.monotonic() - started
            record_overhead_timing(
                self.context, FlowStage.CALIBRATE.value, "quota_wait", elapsed, detail=f"{runner.agent}/{runner.model}"
            )
        self.context.log(
            f"Usage limit reset passed; resuming stage {FlowStage.CALIBRATE.value} on {runner.agent} / {runner.model}."
        )


def _wrap_account_limit(
    context: FlowContext,
    start_time: str,
    calibrate: Callable[..., Any],
    retry_tip: list[str],
    on_head_updated: Callable[[str], None],
) -> Callable[..., Any]:
    controller = _CalibrateLimitWaitController(context, start_time)
    retry_safe = _retry_safe(context, _calibration_report_rel(str(context.execution_branch)), retry_tip)
    before_retry = make_calibrate_retry_sync(context, on_head_updated=on_head_updated)

    def run(**kwargs: Any) -> Any:
        while True:
            try:
                return calibrate(**kwargs)
            except _CalibrateAccountLimitError as exc:
                controller.handle_account_limit(exc.original, retry_safe)
                before_retry(len(controller.waited_resets))
                if context.model and "evaluating_model" in kwargs:
                    kwargs["evaluating_model"] = context.model

    return run


def _halt_calibration_on_account_limit(
    context: FlowContext,
    start_time: str,
    calibrated_created: bool,
    halt: _CalibrateAccountLimitHalt,
) -> StageResult:
    _leave_calibrated_branch(context)
    discard_empty_calibrated_branch(context, calibrated_created)
    context.calibrated_branch = None
    payload: dict[str, Any] = {}
    attach_record(payload, halt.record, context.log)
    payload[LIMIT_WAIT_KEY] = (
        {"status": _UNSAFE_RETRY, "resume_after": halt.record.get("resume_after")}
        if halt.unsafe_retry
        else _limit_marker(halt.decision, halt.max_wait_seconds)
    )
    halt_line = _halt_message(halt)
    context.log(halt_line)
    result = StageResult(
        stage=FlowStage.CALIBRATE,
        status=StageStatus.FAILED,
        start_time=start_time,
        end_time=datetime.now(UTC).strftime(RECORD_TIME_FORMAT),
        error=halt_line,
        payload=payload,
    )
    context.stage_results[FlowStage.CALIBRATE.value] = result
    return result
