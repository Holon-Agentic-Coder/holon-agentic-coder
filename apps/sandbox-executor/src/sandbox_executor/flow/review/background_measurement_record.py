from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

from sandbox_executor.calibration_outcome import latest_summary_row
from sandbox_executor.calibration_rows import is_execution_row
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.background_code_state import git_head, same_code_state
from sandbox_executor.flow.telemetry import record_step_timing
from sandbox_executor.flow.test_evidence import TEST_MEASUREMENT_KEYS, recorded_test_pass_rate
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.ledger.order import utc_now_z
from sandbox_executor.ledger.rows import try_append_ledger_line
from sandbox_executor.ref_names import execution_id_of

BACKGROUND = "background"
BACKGROUND_PENDING = "background_pending"
STEP_NAME = "background_test_measurement"
_EXECUTIONS_LEDGER_REL = ("holon-knowledge", "ledger", "executions.jsonl")
_STAGE_3_SOURCE = "stage_3"
_FULL_MODE = "full"
_SECONDS_DECIMALS = 3


@dataclass(frozen=True)
class BackgroundResult:
    commit: str
    measurement: Any
    suite_seconds: float
    waited_seconds: float
    consulted: bool = False

    @property
    def saved_seconds(self) -> float:
        return max(0.0, self.suite_seconds - self.waited_seconds) if self.consulted else 0.0

    @property
    def blocks(self) -> bool:
        return bool(self.measurement.run_error) or self.measurement.rate is None

    @property
    def passed(self) -> bool:
        measured = self.measurement
        no_failures = not measured.failed and not measured.errored
        return not self.blocks and measured.rate == 1.0 and measured.exit_code == 0 and no_failures

    def outcome(self) -> str:
        if self.blocks:
            return f"not completed: {self.measurement.run_error or 'no pass rate'}"
        return "passed" if self.passed else "failed"


def worktree_execution_rows(context: FlowContext) -> list[dict[str, Any]]:
    execution_id = execution_id_of(context.execution_branch or "")
    if not execution_id:
        return []
    return [
        row
        for row in read_merged_rows(os.path.join(context.target_worktree, *_EXECUTIONS_LEDGER_REL))
        if row.get("entry_type", "summary") == "summary"
        and str(row.get("execution_id") or "") == execution_id
        and is_execution_row(row, execution_id)
    ]


def recorded_background_rows(context: FlowContext, commit: str) -> list[dict[str, Any]]:
    return [
        row
        for row in worktree_execution_rows(context)
        if row.get("test_measurement") == BACKGROUND and row.get("head_sha") == commit
    ]


def is_passing_row(row: dict[str, Any]) -> bool:
    counts = (row.get("test_exit_code"), row.get("tests_failed"), row.get("tests_errored"))
    no_failures = all(type(count) is int and count == 0 for count in counts)
    return recorded_test_pass_rate(row.get("test_pass_rate")) == 1.0 and no_failures


def recorded_passing_row(context: FlowContext, commit: str) -> dict[str, Any] | None:
    passing = [row for row in recorded_background_rows(context, commit) if is_passing_row(row)]
    return latest_summary_row(passing)


def background_suite_deferred(context: FlowContext) -> bool:
    latest_row = latest_summary_row(worktree_execution_rows(context)) or {}
    marker = latest_row.get("test_measurement")
    return marker == BACKGROUND_PENDING or (marker == BACKGROUND and not is_passing_row(latest_row))


def _measured_test_fields(measurement: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "test_pass_rate": measurement.rate,
        "tests_passed": measurement.passed,
        "tests_failed": measurement.failed,
        "tests_errored": measurement.errored,
        "test_exit_code": measurement.exit_code,
        "test_source": _STAGE_3_SOURCE,
        "test_mode": _FULL_MODE,
    }
    if measurement.seconds is not None:
        fields["test_seconds"] = round(measurement.seconds, _SECONDS_DECIMALS)
    return fields


def _ledger_revision(row: dict[str, Any]) -> int:
    try:
        return int(row.get("ledger_revision") or 1)
    except (TypeError, ValueError):
        return 1


def background_summary_row(prior_row: dict[str, Any], result: BackgroundResult, now: str) -> dict[str, Any]:
    kept = {key: value for key, value in prior_row.items() if key not in TEST_MEASUREMENT_KEYS}
    return {
        **kept,
        "created_at": now,
        "ledger_revision": _ledger_revision(prior_row) + 1,
        "head_sha": result.commit,
        **_measured_test_fields(result.measurement),
        "test_measurement": BACKGROUND,
        "test_waited_seconds": round(result.waited_seconds, _SECONDS_DECIMALS),
        "test_saved_seconds": round(result.saved_seconds, _SECONDS_DECIMALS),
    }


def _already_recorded(context: FlowContext, result: BackgroundResult) -> bool:
    rate = result.measurement.rate
    recorded = recorded_background_rows(context, result.commit)
    return any(recorded_test_pass_rate(row.get("test_pass_rate")) == rate for row in recorded)


def _report_timings(context: FlowContext, result: BackgroundResult) -> None:
    context.log(
        f"[Review Loop] Background test measurement of {result.commit[:7]}: {result.outcome()} in "
        f"{result.suite_seconds:.1f}s; review waited {result.waited_seconds:.1f}s; saved {result.saved_seconds:.1f}s."
    )
    metadata = {
        "commit": result.commit,
        "waited_seconds": round(result.waited_seconds, _SECONDS_DECIMALS),
        "saved_seconds": round(result.saved_seconds, _SECONDS_DECIMALS),
        "outcome": result.outcome(),
    }
    record_step_timing(context, STEP_NAME, result.suite_seconds, stage="review", metadata=metadata)


def _superseded(context: FlowContext, result: BackgroundResult) -> bool:
    return not same_code_state(context.target_worktree, result.commit, git_head(context.target_worktree))


def record_background_result(context: FlowContext, result: BackgroundResult) -> None:
    _report_timings(context, result)
    # why: an unfinished run measured nothing, so the Stage 3 row stays the honest "not yet measured" record.
    if result.blocks or _already_recorded(context, result):
        return
    if _superseded(context, result):
        context.log(f"[Review Loop] No row for the superseded code state of {result.commit[:7]}.")
        return
    prior_row = latest_summary_row(worktree_execution_rows(context))
    if prior_row is None:
        context.log(f"Warning: no execution summary row to record the background test result of {result.commit[:7]}.")
        return
    try_append_ledger_line(
        os.path.join(context.target_worktree, *_EXECUTIONS_LEDGER_REL),
        background_summary_row(prior_row, result, utc_now_z()),
        label="Stage 4 background test measurement",
        log_fn=context.log,
    )
