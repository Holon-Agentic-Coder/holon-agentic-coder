from __future__ import annotations

import os
import shutil
import tempfile
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from sandbox_executor.flow.review.background_run_record import (
    _prepare_run_record,
    _read_run_record,
    _summary_lines_disagree,
)
from sandbox_executor.flow.review.background_verdict import _record_incomplete_reason
from sandbox_executor.flow.review.head_test_evidence import _MeasurementWithOutput
from sandbox_executor.last_test_run import KIND_TRIAL, suite_run_kind

_RECORD_DIR_PREFIX = "holon-background-suite-record-"
_INCOMPLETE_EXIT_CODE = 1


@dataclass(frozen=True)
class _SuiteRunHooks:
    run_task: Callable[..., Any]
    recorded_failures: Callable[[str], tuple[tuple[str, ...], Any]]
    measurement_type: Callable[..., Any]


class _RecordAwareSession:
    def __init__(self, session: Any, record_dir: str) -> None:
        self._session = session
        self._record_dir = record_dir
        self.record_path = ""
        self.nonce = ""

    def __call__(self, argv: list[str], cwd: str, timeout: float, env: Mapping[str, str] | None = None) -> Any:
        overlaid, self.record_path, self.nonce = _prepare_run_record(self._record_dir, env or {})
        return self._session(argv, cwd, timeout, overlaid)


def _measure_background_suite(
    checkout: str,
    *,
    runner: Any,
    cancelled: threading.Event,
    hooks: _SuiteRunHooks,
) -> Any:
    record_dir = os.path.realpath(tempfile.mkdtemp(prefix=_RECORD_DIR_PREFIX))
    original_session = getattr(runner, "_session", None)
    aware = _RecordAwareSession(original_session, record_dir) if original_session is not None else None
    try:
        if aware is not None:
            runner._session = aware
        # why: a run nobody waits for is stopped, so its tests are recorded once the review takes over its result.
        with suite_run_kind(KIND_TRIAL):
            measurement = hooks.run_task(checkout, runner=runner, cancelled=cancelled)
        record = _read_run_record(aware.record_path, aware.nonce) if aware and aware.record_path else None
    finally:
        if aware is not None:
            runner._session = original_session
        shutil.rmtree(record_dir, ignore_errors=True)
    full_output = getattr(runner, "last_output", "") or measurement.output_excerpt
    failure_ids, _excerpts = hooks.recorded_failures(full_output)
    disagreement = _summary_lines_disagree(full_output)
    if (reason := _record_incomplete_reason(measurement, record, tuple(failure_ids), disagreement)) is not None:
        unmeasured = hooks.measurement_type(
            None,
            None,
            None,
            None,
            _INCOMPLETE_EXIT_CODE,
            reason,
            measurement.output_excerpt,
            seconds=measurement.seconds,
        )
        return _MeasurementWithOutput(**vars(unmeasured), full_output=full_output)
    return _MeasurementWithOutput(**vars(measurement), full_output=full_output)
