from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.head_test_evidence import TestMeasurement
from sandbox_executor.flow.test_evidence import _TEST_MODES

_TARGETED, _FULL = _TEST_MODES
_GATE = "(verification gate run by the codemod fast path)"

_TargetedRequest = dict[str, tuple[list[str], list[str]]]


def _codemod_measurement_args(
    context: FlowContext, changed_paths: Iterable[str], named_paths: Iterable[str]
) -> _TargetedRequest:
    if not context.targeted_execute_tests:
        return {}
    # why: only the plain pair crosses to the measurement seam, where the one selection rule lives.
    return {"targeted": (list(changed_paths), list(named_paths))}


def _codemod_test_note(measurement: TestMeasurement) -> str:
    detail = (
        "not measured"
        if measurement.rate is None
        else f"test_pass_rate {measurement.rate:.3f} "
        f"({measurement.passed} passed, {measurement.failed} failed, {measurement.errored} errored)"
    )
    if measurement.mode != _TARGETED:
        return f"- `uv run task test`: passed, {detail} {_GATE}"
    if measurement.rate is None:
        return f"- targeted tests: not measured (no tests selected) {_GATE}"
    return f"- targeted tests (`uv run pytest` on the selected test files): passed, {detail} {_GATE}"


def _codemod_test_fields(measurement: TestMeasurement) -> dict[str, Any]:
    fields: dict[str, Any] = {"test_mode": measurement.mode}
    if measurement.seconds is not None:
        fields["test_seconds"] = round(measurement.seconds, 3)
    # why: a targeted run that selected no test must read as unmeasured downstream, never as a pass.
    if measurement.mode == _TARGETED and measurement.run_error:
        fields["test_run_error"] = measurement.run_error
    return fields
