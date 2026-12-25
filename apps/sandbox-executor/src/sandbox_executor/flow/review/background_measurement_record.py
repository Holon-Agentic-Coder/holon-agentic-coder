from __future__ import annotations

import os
import uuid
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
PASSED_WITH_FLAKY = "passed_with_flaky"
STEP_NAME = "background_test_measurement"
_EXECUTIONS_LEDGER_REL = ("holon-knowledge", "ledger", "executions.jsonl")
_STAGE_3_SOURCE = "stage_3"
_FULL_MODE = "full"
_SECONDS_DECIMALS = 3
_LINK_KEYS = ("test_measurement_id", "test_failing_ids", "test_outcome", "flaky_test_ids", "flaky_of")


@dataclass(frozen=True)
class BackgroundResult:
    commit: str
    measurement: Any
    suite_seconds: float
    waited_seconds: float
    consulted: bool = False
    failing_ids: tuple[str, ...] = ()
    flaky_ids: tuple[str, ...] = ()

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

    @property
    def complete_failure(self) -> bool:
        return not self.blocks and not self.passed and not self.flaky_ids

    def outcome(self) -> str:
        if self.blocks:
            return f"not completed: {self.measurement.run_error or 'no pass rate'}"
        if self.flaky_ids:
            return f"passed with flaky tests {', '.join(self.flaky_ids)}"
        return "passed" if self.passed else "failed"


def measurement_output(measurement: Any) -> str:
    full_output = getattr(measurement, "full_output", "")
    return full_output or measurement.output_excerpt or ""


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


def is_passing_row(row: dict[str, Any], *, flaky_link_checked: bool = False) -> bool:
    counts = (row.get("test_exit_code"), row.get("tests_failed"), row.get("tests_errored"))
    no_failures = all(type(count) is int and count == 0 for count in counts)
    # why: a flaky row passes only together with the failed row it links to, never on its own fields.
    link_ruled = flaky_link_checked or "flaky_of" not in row
    return link_ruled and recorded_test_pass_rate(row.get("test_pass_rate")) == 1.0 and no_failures


def _test_ids(value: Any) -> tuple[str, ...] | None:
    if not isinstance(value, list) or not all(isinstance(test_id, str) and test_id for test_id in value):
        return None
    return tuple(value)


def is_complete_failed_row(row: dict[str, Any]) -> bool:
    rate = recorded_test_pass_rate(row.get("test_pass_rate"))
    counts = [row.get(key) for key in ("test_exit_code", "tests_failed", "tests_errored")]
    if rate is None or rate >= 1.0 or not all(type(count) is int for count in counts):
        return False
    exit_code, failed, errored = (int(count or 0) for count in counts)
    has_id = isinstance(row.get("test_measurement_id"), str) and bool(row.get("test_measurement_id"))
    return has_id and exit_code != 0 and failed + errored > 0 and _test_ids(row.get("test_failing_ids")) is not None


def _failed_row_of(rows: list[dict[str, Any]], flaky_row: dict[str, Any]) -> dict[str, Any] | None:
    flaky_ids = _test_ids(flaky_row.get("flaky_test_ids"))
    for row in rows:
        same_head = row.get("head_sha") == flaky_row.get("head_sha")
        linked = same_head and row.get("test_measurement_id") == flaky_row.get("flaky_of")
        if linked and is_complete_failed_row(row) and _test_ids(row["test_failing_ids"]) == flaky_ids:
            return row
    return None


def is_linked_flaky_row(rows: list[dict[str, Any]], row: dict[str, Any]) -> bool:
    if row.get("test_outcome") != PASSED_WITH_FLAKY or not _test_ids(row.get("flaky_test_ids")):
        return False
    return is_passing_row(row, flaky_link_checked=True) and _failed_row_of(rows, row) is not None


@dataclass(frozen=True)
class ReusableRow:
    row: dict[str, Any]
    flaky_ids: tuple[str, ...] = ()


def reusable_row(context: FlowContext, commit: str) -> ReusableRow | None:
    rows = recorded_background_rows(context, commit)
    if (flaky := latest_summary_row([row for row in rows if is_linked_flaky_row(rows, row)])) is not None:
        return ReusableRow(flaky, _test_ids(flaky["flaky_test_ids"]) or ())
    complete = [row for row in rows if is_passing_row(row) or is_complete_failed_row(row)]
    return ReusableRow(latest) if (latest := latest_summary_row(complete)) is not None else None


def background_suite_deferred(context: FlowContext) -> bool:
    rows = worktree_execution_rows(context)
    latest_row = latest_summary_row(rows) or {}
    marker = latest_row.get("test_measurement")
    passed = is_passing_row(latest_row) or is_linked_flaky_row(rows, latest_row)
    return marker == BACKGROUND_PENDING or (marker == BACKGROUND and not passed)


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


def _failure_fields(result: BackgroundResult) -> dict[str, Any]:
    if not result.complete_failure:
        return {}
    return {"test_measurement_id": uuid.uuid4().hex, "test_failing_ids": list(result.failing_ids)}


def background_summary_row(prior_row: dict[str, Any], result: BackgroundResult, now: str) -> dict[str, Any]:
    kept = {key: value for key, value in prior_row.items() if key not in (*TEST_MEASUREMENT_KEYS, *_LINK_KEYS)}
    return {
        **kept,
        "created_at": now,
        "ledger_revision": _ledger_revision(prior_row) + 1,
        "head_sha": result.commit,
        **_measured_test_fields(result.measurement),
        "test_measurement": BACKGROUND,
        "test_waited_seconds": round(result.waited_seconds, _SECONDS_DECIMALS),
        "test_saved_seconds": round(result.saved_seconds, _SECONDS_DECIMALS),
        **_failure_fields(result),
    }


def flaky_summary_row(failed_row: dict[str, Any], result: BackgroundResult, now: str) -> dict[str, Any]:
    kept = {key: value for key, value in failed_row.items() if key not in (*TEST_MEASUREMENT_KEYS, *_LINK_KEYS)}
    return {
        **kept,
        "created_at": now,
        "ledger_revision": _ledger_revision(failed_row) + 1,
        **_measured_test_fields(result.measurement),
        "test_outcome": PASSED_WITH_FLAKY,
        "flaky_test_ids": list(result.flaky_ids),
        "flaky_of": failed_row["test_measurement_id"],
    }


def _already_recorded(context: FlowContext, result: BackgroundResult) -> bool:
    rate = result.measurement.rate
    recorded = recorded_background_rows(context, result.commit)
    # why: a row whose fields disagree is no measurement, so a coherent re-measurement must still be written.
    coherent = [row for row in recorded if is_passing_row(row) or is_complete_failed_row(row)]
    return any(recorded_test_pass_rate(row.get("test_pass_rate")) == rate for row in coherent)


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


def _append_execution_row(context: FlowContext, row: dict[str, Any]) -> None:
    try_append_ledger_line(
        os.path.join(context.target_worktree, *_EXECUTIONS_LEDGER_REL),
        row,
        label="Stage 4 background test measurement",
        log_fn=context.log,
    )


def _record_flaky_pass(context: FlowContext, result: BackgroundResult) -> None:
    context.log(f"[Review Loop] Background test measurement of {result.commit[:7]}: {result.outcome()}.")
    rows = recorded_background_rows(context, result.commit)
    failed_row = latest_summary_row([row for row in rows if is_complete_failed_row(row)])
    if failed_row is None or _superseded(context, result):
        return
    if any(row.get("flaky_of") == failed_row["test_measurement_id"] and is_linked_flaky_row(rows, row) for row in rows):
        return
    _append_execution_row(context, flaky_summary_row(failed_row, result, utc_now_z()))


def record_background_result(context: FlowContext, result: BackgroundResult) -> None:
    if result.flaky_ids:
        _record_flaky_pass(context, result)
        return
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
    _append_execution_row(context, background_summary_row(prior_row, result, utc_now_z()))
