from __future__ import annotations

import contextlib
import os
import re
from collections.abc import Generator, Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from typing import Any

from sandbox_executor.entrypoint.executor_impacted_tests import (
    DEFAULT_IMPACTED_TEST_CAP,
    TARGETED_COMMAND_PREFIX,
    _is_test_module,
    impacted_test_files,
    touch_set_from_plan,
)
from sandbox_executor.entrypoint.test_measurement import (
    FULL_TEST_MODE,
    NO_TESTS_RAN_ERROR,
    Runner,
    TestMeasurement,
    configured_timeout,
    measure_command,
    run_in_process_group,
)

TEST_MODE_TARGETED = "targeted"
TEST_MODE_FULL = FULL_TEST_MODE
TEST_MODES = (TEST_MODE_TARGETED, TEST_MODE_FULL)
NO_TARGETED_TESTS_REASON = "no targeted tests selected; tests not measured"
PYTEST_NO_TESTS_COLLECTED_EXIT = 5
NOT_MEASURED = TestMeasurement(
    None, None, None, None, 0, NO_TARGETED_TESTS_REASON, "", mode=TEST_MODE_TARGETED, seconds=0.0
)

# why: `uv run task test` excludes these marks, so a targeted gate without the marker runs the slow suites too
UNIT_TEST_MARKER_SELECTION = ("-m", "not integration_test and not stress")

OLDER_TEMPLATE_TARGETED_OVERRIDE_HEADER = (
    "Targeted test rule. The rule below replaces every instruction above that asks for the full test suite or "
    "`uv run task test`:"
)

_BACKTICKED_PYTHON_PATH_RE = re.compile(r"`([A-Za-z0-9_./-]+\.py)`")


def with_targeted_rule_appended(text: str, rule: str) -> str:
    return f"{text.rstrip()}\n\n{OLDER_TEMPLATE_TARGETED_OVERRIDE_HEADER}\n\n{rule}"


def apply_test_mode_rule(template: str, placeholder: str, rule: str, *, targeted_tests: bool) -> str:
    if placeholder in template:
        return template.replace(placeholder, rule)
    if not targeted_tests:
        return template
    return with_targeted_rule_appended(template, rule)


def targeted_impacted_command(files: Sequence[str]) -> tuple[str, ...]:
    return (*TARGETED_COMMAND_PREFIX, *UNIT_TEST_MARKER_SELECTION, *files)


def _repository_relative(paths: Iterable[str]) -> list[str]:
    kept: list[str] = []
    for path in paths:
        pure = PurePosixPath(str(path).strip().replace("\\", "/"))
        # why: a leading hyphen would reach pytest as an option, and a parent or absolute part leaves the repository.
        if pure.parts and not pure.is_absolute() and ".." not in pure.parts and not pure.parts[0].startswith("-"):
            kept.append(pure.as_posix())
    return kept


def named_test_modules(repo_dir: str, paths: Iterable[str]) -> list[str]:
    return sorted(
        {
            path
            for path in _repository_relative(paths)
            if _is_test_module(path) and os.path.isfile(os.path.join(repo_dir, path))
        }
    )


def plan_named_tests(repo_dir: str, plan_content: str) -> list[str]:
    backticked = _BACKTICKED_PYTHON_PATH_RE.findall(plan_content)
    return named_test_modules(repo_dir, [*touch_set_from_plan(plan_content), *backticked])


def select_targeted_tests(
    repo_dir: str,
    changed_paths: Iterable[str],
    named_paths: Iterable[str],
    cap: int = DEFAULT_IMPACTED_TEST_CAP,
) -> list[str]:
    named = _repository_relative(named_paths)
    touched = sorted({*_repository_relative(changed_paths), *named})
    # why: an empty or over-cap impacted set narrows to the named modules and never widens to the full suite.
    return impacted_test_files(repo_dir, touched, cap) or named_test_modules(repo_dir, named)


def ran_no_tests(measurement: TestMeasurement) -> bool:
    return measurement.rate is None and (
        measurement.run_error in (NO_TESTS_RAN_ERROR, NO_TARGETED_TESTS_REASON)
        or measurement.exit_code == PYTEST_NO_TESTS_COLLECTED_EXIT
    )


def run_targeted_selection(
    repo_dir: str, test_paths: Sequence[str], runner: Runner | None = None, timeout: float | None = None
) -> TestMeasurement:
    if not test_paths:
        return NOT_MEASURED
    limit = timeout if timeout is not None else configured_timeout()
    # why: the full-suite slot serialises full-suite runs only, so a targeted run takes none.
    measurement = measure_command(
        targeted_impacted_command(test_paths), repo_dir, limit, runner or run_in_process_group
    )
    if ran_no_tests(measurement):
        return replace(NOT_MEASURED, seconds=measurement.seconds or 0.0)
    return replace(measurement, mode=TEST_MODE_TARGETED)


@dataclass
class ReviewTestRun:
    targeted: bool = False
    named_paths: tuple[str, ...] = ()
    mode: str | None = None
    seconds: float | None = None
    run_error: str | None = None

    def record(self, mode: str, seconds: float | None) -> None:
        self.mode = mode
        if seconds is not None:
            self.seconds = (self.seconds or 0.0) + seconds

    def record_not_measured(self, seconds: float = 0.0) -> None:
        self.record(TEST_MODE_TARGETED, seconds)
        self.run_error = NO_TARGETED_TESTS_REASON

    @contextlib.contextmanager
    def scoped(self, targeted: bool, named_paths: Iterable[str]) -> Generator[ReviewTestRun]:
        self.targeted, self.named_paths = targeted, tuple(path for path in named_paths if path)
        self.mode, self.seconds, self.run_error = None, None, None
        try:
            yield self
        finally:
            # why: the mode outlives the scope for the outcome; the selection inputs must not reach a later run.
            self.mode = self.mode or (TEST_MODE_TARGETED if targeted else TEST_MODE_FULL)
            self.targeted, self.named_paths = False, ()

    def outcome_fields(self) -> dict[str, Any]:
        fields: dict[str, Any] = {"test_mode": self.mode or TEST_MODE_FULL}
        if self.seconds is not None:
            fields["test_seconds"] = round(self.seconds, 3)
        if self.run_error:
            fields["test_run_error"] = self.run_error
        return fields
