from __future__ import annotations

import dataclasses
import os
import shlex
import shutil
import tempfile
import uuid
from collections.abc import Callable, Mapping
from typing import Any
from xml.etree import ElementTree

from sandbox_executor.flow.review.background_measurement_record import BackgroundResult, measurement_output
from sandbox_executor.flow.review.background_rerun_checkout import _checkout_environment, _clean_checkout
from sandbox_executor.flow.review.background_run_record import _summary_lines_disagree
from sandbox_executor.flow.review.background_verdict import _ids_not_passed, _may_rerun, _passed, _result_facts
from sandbox_executor.last_test_run import KIND_TRIAL, suite_run_kind

FLAKY_PASSED = "flaky_passed"
_RUNNER_OPTIONS_VARIABLE = "PYTEST_ADDOPTS"
_RECORD_OPTION = "--junitxml="
_RECORD_DIR_PREFIX = "holon-background-rerun-record-"
_RECORD_NAME = "result.xml"
_NO_CHECKOUT_NAME = "no-checkout"
_RUNNER_PASS_STATUS = 0
_RUNNER_TIMEOUT_STATUS = 124
_TOTALS_OF_CHILD_TAGS = {"failures": "failure", "errors": "error", "skipped": "skipped"}
_CHILD_TAGS_OF_A_PASS = frozenset({"properties", "system-out", "system-err"})
_CaseKey = tuple[str, str]


@dataclasses.dataclass(frozen=True)
class _UnrunRerunResult:
    passed: bool = False
    failing_ids: tuple[str, ...] = ()
    ran: bool = False
    output: str = ""
    exit_code: int = 1
    seconds: float | None = 0.0


def judged_flaky_pass(measurement: Any) -> Any:
    every_test = sum(count or 0 for count in (measurement.passed, measurement.failed, measurement.errored))
    return dataclasses.replace(measurement, rate=1.0, passed=every_test, failed=0, errored=0, exit_code=0)


def _total(suite: ElementTree.Element, name: str) -> int | None:
    value = suite.get(name) or ""
    return int(value) if value.isdecimal() else None


def _cases_of_the_one_suite(root: ElementTree.Element) -> list[ElementTree.Element] | None:
    suites, cases = list(root.iter("testsuite")), list(root.iter("testcase"))
    if len(suites) != 1 or _total(suites[0], "tests") != len(cases) or cases != suites[0].findall("testcase"):
        return None
    for total, tag in _TOTALS_OF_CHILD_TAGS.items():
        if _total(suites[0], total) != sum(1 for case in cases if case.find(tag) is not None):
            return None
    # why: the record is read only after the runner ended without a failure, so a recorded one contradicts it.
    if _total(suites[0], "failures") or _total(suites[0], "errors"):
        return None
    return cases


def _recorded_cases(record_path: str) -> dict[_CaseKey, bool] | None:
    try:
        cases = _cases_of_the_one_suite(ElementTree.parse(record_path).getroot())
    except (OSError, ElementTree.ParseError):
        return None
    if cases is None:
        return None
    keys = [(case.get("classname") or "", case.get("name") or "") for case in cases]
    passed = [all(child.tag in _CHILD_TAGS_OF_A_PASS for child in case) for case in cases]
    return dict(zip(keys, passed, strict=True)) if len(set(keys)) == len(keys) else None


def _case_key(test_id: str, skipped_directories: int) -> _CaseKey | None:
    address, bracket, parameters = test_id.partition("[")
    path, *names = address.split("::")
    parts = path.split("/")
    if not names or skipped_directories >= len(parts):
        return None
    module = ".".join(parts[skipped_directories:]).removesuffix(".py")
    return ".".join([module, *names[:-1]]), names[-1] + bracket + parameters


def _case_keys(failing_ids: tuple[str, ...], recorded: set[_CaseKey]) -> dict[str, _CaseKey] | None:
    directories = [test_id.partition("[")[0].split("::")[0].split("/")[:-1] for test_id in failing_ids]
    matches = []
    # why: the runner names a test case from its own root directory, which may lie below the repository root.
    for skipped in range(min(map(len, directories), default=-1) + 1):
        keys = {test_id: key for test_id in failing_ids if (key := _case_key(test_id, skipped)) is not None}
        one_prefix = len({tuple(parts[:skipped]) for parts in directories}) == 1
        all_keyed = len(keys) == len(set(failing_ids))
        if one_prefix and all_keyed and len(set(keys.values())) == len(keys) and set(keys.values()) == recorded:
            matches.append(keys)
    return matches[0] if len(matches) == 1 else None


def _rerun_outcomes(
    failing_ids: tuple[str, ...],
    runner_status: Any,
    record_path: str,
    output: str = "",
    recorded_failures: Callable[[str], tuple[tuple[str, ...], Any]] | None = None,
) -> dict[str, bool]:
    none_passed = dict.fromkeys(failing_ids, False)
    if type(runner_status) is not int or runner_status != _RUNNER_PASS_STATUS:
        return none_passed
    if output and _summary_lines_disagree(output):
        return none_passed
    if output and recorded_failures is not None and recorded_failures(output)[0]:
        return none_passed
    cases = _recorded_cases(record_path)
    keys = _case_keys(failing_ids, set(cases)) if cases else None
    return {test_id: cases[key] for test_id, key in keys.items()} if cases and keys else none_passed


def _rerun_outcome_label(runner_status: Any, ran: bool, outcomes: Mapping[str, bool]) -> str:
    if not ran:
        return "timed_out" if runner_status == _RUNNER_TIMEOUT_STATUS else "unknown"
    if outcomes and all(outcomes.values()):
        return "passed"
    return "timed_out" if runner_status == _RUNNER_TIMEOUT_STATUS else "failed"


def _with_record_option(env: Mapping[str, str], record_path: str) -> dict[str, str]:
    options = [env.get(_RUNNER_OPTIONS_VARIABLE, "").strip(), shlex.quote(f"{_RECORD_OPTION}{record_path}")]
    return {**env, _RUNNER_OPTIONS_VARIABLE: " ".join(option for option in options if option)}


class _CleanCheckoutReruns:
    def __init__(self, rerun_ids: Callable[..., Any], background: Any, evidence: list[dict[str, bool]]) -> None:
        self._rerun_ids = rerun_ids
        self._background = background
        self._repo_dir = background.repo_dir
        self._commit = background.commit
        self._evidence = evidence
        self._recorded_failures = getattr(getattr(background, "_suite", None), "recorded_failures", None)

    def _record_end(
        self, rerun_id: str, failing_ids: tuple[str, ...], not_passed: tuple[str, ...], outcome_label: str
    ) -> None:
        if (on_end := getattr(self._background, "on_rerun_end", None)) is not None:
            on_end(rerun_id, {"failing_ids": failing_ids, "not_passed": not_passed, "outcome": outcome_label})
        if not_passed and (rerun_failed := getattr(self._background, "rerun_failed", None)) is not None:
            rerun_failed(not_passed)

    def __call__(self, failing_ids: tuple[str, ...], env: Mapping[str, str]) -> Any:
        rerun_id = uuid.uuid4().hex
        if (on_start := getattr(self._background, "on_rerun_start", None)) is not None and not on_start(
            rerun_id, failing_ids
        ):
            self._evidence.append(dict.fromkeys(failing_ids, False))
            self._record_end(rerun_id, failing_ids, failing_ids, "unknown")
            return _UnrunRerunResult(failing_ids=failing_ids)
        # why: a fresh directory per re-run, so the record of an earlier re-run is never read.
        record_dir = os.path.realpath(tempfile.mkdtemp(prefix=_RECORD_DIR_PREFIX))
        record_path = os.path.join(record_dir, _RECORD_NAME)
        outcomes = dict.fromkeys(failing_ids, False)
        ran = False
        outcome_label = "unknown"
        completed = False
        try:
            with _clean_checkout(self._repo_dir, self._commit) as checkout:
                # why: without a checkout nothing may run in the flow worktree; a missing directory starts no process.
                directory = checkout or os.path.join(record_dir, _NO_CHECKOUT_NAME)
                environment = _with_record_option(_checkout_environment(env, self._repo_dir, directory), record_path)
                # why: every re-run must pass, so the judged result clears the names and no single re-run does.
                with suite_run_kind(KIND_TRIAL):
                    result = self._rerun_ids(failing_ids, environment, cwd=directory)
                ran = bool(checkout) and bool(result.ran)
                if ran:
                    outcomes = _rerun_outcomes(
                        failing_ids, result.exit_code, record_path, result.output, self._recorded_failures
                    )
                outcome_label = _rerun_outcome_label(result.exit_code, ran, outcomes)
                completed = True
        finally:
            shutil.rmtree(record_dir, ignore_errors=True)
            if completed:
                not_passed = tuple(test_id for test_id in failing_ids if outcomes.get(test_id) is not True)
                self._record_end(rerun_id, failing_ids, not_passed, outcome_label)
        if ran:
            self._evidence.append(outcomes)
        return dataclasses.replace(result, ran=ran, passed=ran and bool(outcomes) and all(outcomes.values()))


class BackgroundSelection:
    def __init__(self, result: BackgroundResult, required_reruns: int) -> None:
        self._result = result
        self._required_reruns = required_reruns
        self.loop: Any = None
        self.calls = 0
        self.reruns: list[dict[str, bool]] = []

    @property
    def facts(self) -> Any:
        return _result_facts(self._result, self.reruns, self._required_reruns)

    @property
    def passed(self) -> bool:
        return _passed(self.facts)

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
    # why: the loop re-runs the ids once to diagnose them before its flaky re-runs, and every one of them must pass.
    selection = background.flaky_selection = BackgroundSelection(result, required_reruns + 1)
    loop = selection.loop = loop_factory(selection)
    if getattr(loop, "ports", None) is not None:
        reruns = _CleanCheckoutReruns(loop.ports.rerun_ids, background, selection.reruns)
        loop.ports = dataclasses.replace(loop.ports, rerun_ids=reruns)
    return loop


def judge_flaky(measurement: Any, outcome: Any) -> None:
    selection = getattr(measurement, "flaky_selection", None)
    if selection is None:
        return
    # why: a re-run that failed is final whatever the loop reported afterwards, also when the loop raised.
    if not_passed := _ids_not_passed(selection.facts):
        measurement.rerun_failed(not_passed)
    elif outcome is not None and outcome.status == FLAKY_PASSED and selection.passed:
        measurement.judged_flaky(outcome.measurement)


def judged_flaky_ids(tester: Any, head: str) -> tuple[str, ...]:
    if tester.background is None or not tester.background.measures(head):
        return ()
    tester.measure()
    return tester.background.flaky_ids_for(head)
