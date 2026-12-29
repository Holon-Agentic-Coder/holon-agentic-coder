from __future__ import annotations

import time
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.git_refs import _append_ledger_row
from sandbox_executor.flow.review.head_test_evidence import TestMeasurement
from sandbox_executor.flow.review.test_run_record import _mode_and_seconds_text
from sandbox_executor.flow.stages.targeted_codemod import _codemod_test_fields
from sandbox_executor.ledger import generate_action_id
from sandbox_executor.ledger.order import utc_now_z
from sandbox_executor.redaction import redact_agent_secrets

_ROW_ACTION = "codemod_test_gate"


def _log_codemod_test_run(context: FlowContext, measurement: TestMeasurement | None) -> None:
    # why: a failed lint gate starts no test, so there is no run to log.
    if measurement is None:
        return
    measured = _mode_and_seconds_text(_codemod_test_fields(measurement))
    context.log(f"Stage 3: codemod fast path test run: {measured}.")


def _failed_gate_row(context: FlowContext, measurement: TestMeasurement, failure: str) -> dict[str, Any]:
    return {
        "action_id": generate_action_id("ACT-TESTRUN"),
        # why: readers pick an execution's latest row by its id, so this row carries an id of its own.
        "execution_id": f"CODEMOD-TESTRUN-{int(time.time())}",
        "action": _ROW_ACTION,
        "category": "code",
        "target": str(context.plan_branch),
        # why: a gate that passed but whose commit raised keeps the commit failure in error_context only.
        "outcome": "success" if measurement.exit_code == 0 else "failure",
        "entry_type": "action",
        "test_exit_code": measurement.exit_code,
        **_codemod_test_fields(measurement),
        "error_context": redact_agent_secrets(failure),
        "labels": [_ROW_ACTION, "test-run"],
        "created_at": utc_now_z(),
    }


# why: the rollback restores the executions ledger and deletes the execution branch, so the failed gate's row is
# why: committed to the plan branch through a throwaway ledger worktree, the way the parent-sync re-test row is.
def _record_failed_codemod_test_run(context: FlowContext, measurement: TestMeasurement | None, failure: str) -> None:
    if measurement is None or context.dry_run or not context.plan_branch:
        return
    row = _failed_gate_row(context, measurement, failure)
    plan_branch = str(context.plan_branch)
    if error := _append_ledger_row(context, plan_branch, "executions.jsonl", row, f"execute: record {_ROW_ACTION}"):
        context.log(f"Warning: could not record the failed codemod test gate row: {error}")
