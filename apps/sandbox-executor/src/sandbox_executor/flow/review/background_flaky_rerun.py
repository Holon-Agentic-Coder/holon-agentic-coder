from __future__ import annotations

import dataclasses
from collections.abc import Callable
from typing import Any

from sandbox_executor.flow.review.background_measurement_record import BackgroundResult, measurement_output
from sandbox_executor.flow.review.background_verdict import _may_rerun, _passed, _result_facts

FLAKY_PASSED = "flaky_passed"
_FLAKY_RERUN_SOURCE = "flaky_rerun"


def judged_flaky_pass(measurement: Any) -> Any:
    every_test = sum(count or 0 for count in (measurement.passed, measurement.failed, measurement.errored))
    return dataclasses.replace(measurement, rate=1.0, passed=every_test, failed=0, errored=0, exit_code=0)


class BackgroundSelection:
    def __init__(self, result: BackgroundResult, required_reruns: int) -> None:
        self._result = result
        self._required_reruns = required_reruns
        self.loop: Any = None
        self.calls = 0

    @property
    def passed(self) -> bool:
        runs = getattr(self.loop, "test_runs", None) or ()
        # why: the loop asks for the full selection only after its id re-runs passed; the suite already ran once.
        passed_ids = dict.fromkeys(self._result.failing_ids, True)
        reruns = [passed_ids for run in runs if run.get("source") == _FLAKY_RERUN_SOURCE]
        return _passed(_result_facts(self._result, reruns, self._required_reruns))

    def __call__(self) -> tuple[Any, str]:
        self.calls += 1
        # why: the loop logs every selection it asks for as a run; this one started no suite, so it spent no time.
        failed = dataclasses.replace(self._result.measurement, seconds=0.0)
        if not self.passed:
            return failed, measurement_output(failed)
        return judged_flaky_pass(failed), ""


def background_failure_loop(
    loop_factory: Callable[[BackgroundSelection], Any], required_reruns: int, background: Any
) -> Any:
    result = background.finished_result()
    if result is None or not _may_rerun(_result_facts(result)):
        return None
    selection = background.flaky_selection = BackgroundSelection(result, required_reruns)
    selection.loop = loop_factory(selection)
    return selection.loop


def judge_flaky(measurement: Any, outcome: Any) -> None:
    selection = getattr(measurement, "flaky_selection", None)
    if selection is None or outcome is None or outcome.status != FLAKY_PASSED:
        return
    if selection.passed:
        measurement.judged_flaky(outcome.measurement)


def judged_flaky_ids(tester: Any, head: str) -> tuple[str, ...]:
    if tester.background is None or not tester.background.measures(head):
        return ()
    tester.measure()
    return tester.background.flaky_ids_for(head)
