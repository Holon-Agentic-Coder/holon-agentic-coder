from __future__ import annotations

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.head_test_evidence import TestMeasurement
from sandbox_executor.flow.review.test_run_record import _mode_and_seconds_text
from sandbox_executor.flow.stages.targeted_codemod import _codemod_test_fields


def _log_codemod_test_run(context: FlowContext, measurement: TestMeasurement | None) -> None:
    # why: a failed lint gate starts no test, so there is no run to log.
    if measurement is None:
        return
    measured = _mode_and_seconds_text(_codemod_test_fields(measurement))
    context.log(f"Stage 3: codemod fast path test run: {measured}.")
