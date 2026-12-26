from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

from sandbox_executor.flow.review.head_test_evidence import _MeasurementWithOutput


def _measure_background_suite(
    checkout: str,
    *,
    runner: Any,
    cancelled: threading.Event,
    run_task: Callable[..., Any],
) -> Any:
    measurement = run_task(checkout, runner=runner, cancelled=cancelled)
    return _MeasurementWithOutput(**vars(measurement), full_output=runner.last_output or measurement.output_excerpt)
