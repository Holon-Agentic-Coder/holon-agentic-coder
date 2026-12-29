from __future__ import annotations

import os
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from sandbox_executor.entrypoint.failure_records import (
    RecordRequest,
    RunRecords,
    SessionRun,
    extract_failing_ids,
)
from sandbox_executor.entrypoint.resolver_doc_only import _is_documentation, _is_read_by_tests
from sandbox_executor.git_paths import is_metadata_path
from sandbox_executor.git_repository import run_git
from sandbox_executor.last_test_run import (
    KIND_CONSOLIDATED,
    KIND_LOCAL,
    KIND_TRIAL,
    FailedTests,
    SuiteRun,
    bounded_failed_tests,
    declared_suite_run_kind,
    record_suite_run,
)

if TYPE_CHECKING:
    from sandbox_executor.entrypoint.base_snapshot import RerunResult
    from sandbox_executor.entrypoint.test_measurement import TestMeasurement

NO_COMMIT = "no commit"
_MARKER_OPTION = "-m"
_MEASURED_NOTHING_EXIT_CODES = frozenset({4, 5})


@dataclass(frozen=True)
class CheckoutIdentity:
    kind: str
    target: str
    base: str


def _git_answer(workspace: str, *args: str) -> str | None:
    try:
        result = run_git(list(args), cwd=workspace, check=False)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def _staged_tree(workspace: str) -> str | None:
    if _git_answer(workspace, "diff", "--cached", "--quiet", "HEAD") is not None:
        return None
    return _git_answer(workspace, "write-tree")


def _undeclared_kind(workspace: str, has_own_commit: bool) -> str:
    if _git_answer(workspace, "symbolic-ref", "--quiet", "HEAD") is not None:
        return KIND_LOCAL
    moves = (_git_answer(workspace, "reflog", "show", "--format=%gs", "HEAD") or "").splitlines()
    # why: the merged fixes are the first commit of a new detached work tree; each later try starts with a reset.
    is_first_commit = has_own_commit and not any(move.startswith("reset:") for move in moves)
    return KIND_CONSOLIDATED if is_first_commit else KIND_TRIAL


def checkout_identity(workspace: str) -> CheckoutIdentity:
    declared = declared_suite_run_kind()
    commit = _git_answer(workspace, "rev-parse", "--verify", "HEAD^{commit}")
    if commit is None:
        return CheckoutIdentity(declared or KIND_LOCAL, NO_COMMIT, NO_COMMIT)
    staged = _staged_tree(workspace)
    unlisted = ("rev-list", "--first-parent", "--boundary", "HEAD", "--not", "--branches", "--remotes")
    # why: a commit that no branch holds was made for the run, so the branch was at the commit below it.
    own_commits = (_git_answer(workspace, *unlisted) or "").split()
    base = next((line.removeprefix("-") for line in own_commits if line.startswith("-")), commit)
    kind = declared or _undeclared_kind(workspace, bool(own_commits) and staged is None)
    return CheckoutIdentity(kind, staged or commit, base)


def measurement_passed(measurement: TestMeasurement) -> bool:
    return measurement.run_error is None and measurement.exit_code == 0 and (measurement.rate or 0.0) >= 1.0


def _selected_no_test(measurement: TestMeasurement) -> bool:
    # why: that module builds on the measurement, which records through this one, so the import waits for the call.
    from sandbox_executor.entrypoint.targeted_test_mode import ran_no_tests

    return ran_no_tests(measurement)


def failed_tests_of(measurement: TestMeasurement, output: str) -> FailedTests | None:
    if measurement_passed(measurement) or (measurement.mode == "targeted" and _selected_no_test(measurement)):
        return None
    return bounded_failed_tests(extract_failing_ids(output))


def failing_ids_of(output: str, records: RunRecords | None = None) -> tuple[str, ...]:
    return records.failing_ids if records is not None and records.readable else extract_failing_ids(output)


def record_finished_run(
    checkout: CheckoutIdentity,
    passed: bool,
    output: str,
    selected_tests: Sequence[str] | None = None,
    records: RunRecords | None = None,
) -> FailedTests | None:
    failing_ids = () if passed else failing_ids_of(output, records)
    record_suite_run(
        SuiteRun(
            checkout.kind,
            checkout.target,
            checkout.base,
            passed,
            failing_ids,
            selected_tests=tuple(selected_tests or ()),
            full_suite=selected_tests is None,
        )
    )
    return None if passed else bounded_failed_tests(failing_ids)


def record_measurement(
    checkout: CheckoutIdentity, measurement: TestMeasurement, output: str, selected_tests: Sequence[str] | None
) -> TestMeasurement:
    if selected_tests is not None and _selected_no_test(measurement):
        return measurement
    passed = measurement_passed(measurement)
    return replace(measurement, failed_names=record_finished_run(checkout, passed, output, selected_tests))


def _selected_ids(arguments: Iterable[str]) -> tuple[str, ...]:
    kept: list[str] = []
    marker_follows = False
    for argument in arguments:
        if not marker_follows and argument != _MARKER_OPTION:
            kept.append(argument)
        marker_follows = argument == _MARKER_OPTION
    return tuple(kept)


def run_failing_ids(
    failing_ids: tuple[str, ...],
    env: Mapping[str, str],
    cwd: str,
    session: SessionRun | None = None,
    *,
    records: RecordRequest | None = None,
) -> RerunResult:
    # why: the classifier builds on the measurement, which records through this module, so the import waits.
    from sandbox_executor.entrypoint import test_failure_classify

    checkout = checkout_identity(cwd)
    rerun = test_failure_classify.run_failing_ids(
        failing_ids, env, cwd, session or test_failure_classify.run_in_process_group, records=records
    )
    measured_nothing = not rerun.ran or (not rerun.failing_ids and rerun.exit_code in _MEASURED_NOTHING_EXIT_CODES)
    # why: a pass in a cleaned environment still blocks as an environment failure, so it must not clear the names.
    passed_elsewhere = rerun.passed and env.get("HOME") != os.environ.get("HOME")
    if not measured_nothing and not passed_elsewhere:
        record_finished_run(checkout, rerun.passed, rerun.output, _selected_ids(failing_ids), rerun.records)
    return rerun


def is_doc_or_record_only(paths: Iterable[str]) -> tuple[str, ...]:
    return tuple(
        path
        for path in paths
        if not _is_documentation(path) and not (is_metadata_path(path) and not _is_read_by_tests(PurePosixPath(path)))
    )
