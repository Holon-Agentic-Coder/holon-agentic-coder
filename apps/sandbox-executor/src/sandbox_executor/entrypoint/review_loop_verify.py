from __future__ import annotations

import contextlib
import dataclasses
import functools
import logging
import subprocess
import time
from collections.abc import Callable
from typing import Any

from sandbox_executor.entrypoint.executor.impacted_tests import (
    FULL_SUITE_COMMAND,
    resolve_impacted_tests,
)
from sandbox_executor.entrypoint.failure_records import RecordRequest, run_command_with_records
from sandbox_executor.entrypoint.rejected_attempt import clear_rejected_attempts
from sandbox_executor.entrypoint.resolver_doc_only import (
    _changed_paths,
    _documentation_only_change,
    _register_untracked,
    _repo_wide_scan_tests,
)
from sandbox_executor.entrypoint.resolver_test_failure import FirstRun, resolver_test_verdict
from sandbox_executor.entrypoint.review_failure_detail import clear_full_output, with_short_summary
from sandbox_executor.entrypoint.review_loop_commit import (
    _RESOLVER_PATHSPEC,
    RunCmd,
    _bounded_error_context,
)
from sandbox_executor.entrypoint.review_loop_commit_status import status_failure_detail
from sandbox_executor.entrypoint.review_markdown_gate import MarkdownGateOutcome
from sandbox_executor.entrypoint.review_verification import verification_error
from sandbox_executor.entrypoint.targeted_test_mode import (
    NO_TARGETED_TESTS_REASON,
    PYTEST_NO_TESTS_COLLECTED_EXIT,
    TEST_MODE_FULL,
    TEST_MODE_TARGETED,
    ReviewTestRun,
    select_targeted_tests,
    targeted_impacted_command,
)
from sandbox_executor.entrypoint.test_failure_classify import RerunResult, ShortSummaryRunner, rerun_result
from sandbox_executor.entrypoint.test_failure_loop import measure_selection
from sandbox_executor.entrypoint.test_measurement import checkout_identity, record_finished_run
from sandbox_executor.entrypoint.test_run_entries import RESOLVER_PRE_PUSH_RUNS
from sandbox_executor.entrypoint.uv_lock import LockfileMismatchError, frozen_env
from sandbox_executor.entrypoint.whole_tree_tests import (
    STATUS_ABSENT,
    WholeTreeRunOptions,
    format_whole_tree_failure,
    run_whole_tree_tests,
)
from sandbox_executor.env_resolve import env_value, is_truthy
from sandbox_executor.last_test_run import KIND_RESOLVER_PRE_PUSH, suite_run_kind
from sandbox_executor.resolver_result import RAN_FULL_SUITE_KEY, RAN_TEST_FILES_KEY
from sandbox_executor.test_slots import full_suite_slot

logger = logging.getLogger("holon.entrypoint.review_loop")


@dataclasses.dataclass(frozen=True)
class VerifyCallbacks:
    run_cmd: RunCmd
    check_lockfile: Callable[..., str | None]
    run_markdown_gate: Callable[..., MarkdownGateOutcome]


@dataclasses.dataclass(frozen=True)
class _PrePushTests:
    command: tuple[str, ...]
    env: dict[str, str]
    mode: str = TEST_MODE_FULL
    rerun: dict[str, Any] = dataclasses.field(default_factory=dict)
    empty_run_passes: bool = False

    @property
    def selected_tests(self) -> tuple[str, ...] | None:
        # why: every other command names its test files as arguments, and no option can match a test name.
        return None if self.command == FULL_SUITE_COMMAND else self.command


def _verify_before_push(
    repo_dir: str, iteration: int | None = None, *, callbacks: VerifyCallbacks, test_run: ReviewTestRun | None = None
) -> tuple[bool, bool, str | None]:
    try:
        lock_problem = callbacks.check_lockfile(repo_dir)
    except LockfileMismatchError as exc:
        return False, False, f"Resolver pre-push verification failed: {_bounded_error_context(str(exc))}"
    if lock_problem:
        return False, False, f"Resolver pre-push verification could not run: {_bounded_error_context(lock_problem)}"
    lint_res = callbacks.run_cmd(["uv", "run", "task", "lint"], cwd=repo_dir, env=frozen_env(cwd=repo_dir), check=False)
    if lint_res.returncode != 0:
        return False, False, verification_error("lint", lint_res, _bounded_error_context)
    markdown = callbacks.run_markdown_gate(
        repo_dir, lambda args: callbacks.run_cmd(args, cwd=repo_dir, check=False), _RESOLVER_PATHSPEC
    )
    if markdown.error:
        return False, False, f"Resolver pre-push markdown formatting failed: {_bounded_error_context(markdown.error)}"
    if markdown.formatted:
        logger.info("Resolver formatted Markdown files: %s", ", ".join(markdown.formatted))
    return _verify_tests(repo_dir, iteration, callbacks=callbacks, test_run=test_run)


def _remote_covers_pushed_head(remote_ci_enabled: bool | None) -> bool:
    if remote_ci_enabled is not None:
        return remote_ci_enabled
    return not is_truthy(env_value("HOLON_DISABLE_REMOTE_CI"))


# why: no answer is not an empty one, and an empty one passes as a change without tests
def _refuse_unread_changes(status: subprocess.CompletedProcess[str]) -> None:
    detail = status_failure_detail(status, f"exit code {status.returncode}")
    raise RuntimeError(f"git status failed while the changed files were listed for the tests: {detail}")


def _changed_worktree_paths(repo_dir: str, run_cmd: RunCmd) -> tuple[str, ...]:
    paths = _changed_paths(repo_dir, run_cmd, _RESOLVER_PATHSPEC, _refuse_unread_changes) or []
    # why: git status can repeat a path for several status fields, and a duplicate only re-runs the same test
    return tuple(dict.fromkeys(paths))


def _pre_push_test_command(repo_dir: str, run_cmd: RunCmd, remote_ci_enabled: bool | None) -> tuple[str, ...]:
    if not _remote_covers_pushed_head(remote_ci_enabled):
        return FULL_SUITE_COMMAND
    selection = resolve_impacted_tests(repo_dir, _changed_worktree_paths(repo_dir, run_cmd))
    return FULL_SUITE_COMMAND if selection.runs_full_suite else targeted_impacted_command(selection.files)


def _slot_for(repo_dir: str, test_command: tuple[str, ...]) -> contextlib.AbstractContextManager[str | None]:
    return full_suite_slot(repo_dir) if test_command == FULL_SUITE_COMMAND else contextlib.nullcontext()


def _targeted_not_measured(tests: ReviewTestRun, seconds: float = 0.0) -> tuple[bool, bool, str | None]:
    # why: an empty targeted selection is recorded as not measured and never widens to the full suite.
    logger.info("Resolver pre-push: %s; every test is left to merge-request CI.", NO_TARGETED_TESTS_REASON)
    tests.record_not_measured(seconds)
    return True, True, None


def _ran_tests_entries(planned: _PrePushTests) -> list[dict[str, Any]]:
    if planned.selected_tests is None:
        return [{RAN_FULL_SUITE_KEY: True}]
    # why: the host clears a name only by the file of its test, and an option of the command names no file.
    files = [argument for argument in planned.command if ".py" in argument and not argument.startswith("-")]
    return [{RAN_TEST_FILES_KEY: files}] if files else []


def _record_pre_push_run(repo_dir: str, planned: _PrePushTests, request: RecordRequest, run: RerunResult) -> None:
    part_of_the_selection = bool(request.only or request.left_out)
    measured_nothing = run.exit_code == PYTEST_NO_TESTS_COLLECTED_EXIT
    # why: a pass that left tests out did not run every test of the selection, so it must not clear their names.
    if (measured_nothing and (planned.empty_run_passes or part_of_the_selection)) or (run.passed and request.left_out):
        return
    selected = request.only or planned.selected_tests
    record_finished_run(checkout_identity(repo_dir), run.passed, run.output, selected, run.records)


def _run_recorded(
    repo_dir: str, run_cmd: RunCmd, planned: _PrePushTests, request: RecordRequest
) -> tuple[subprocess.CompletedProcess[str], RerunResult]:
    with _slot_for(repo_dir, planned.command):
        started = time.monotonic()
        result, records = run_command_with_records(
            lambda env: run_cmd(list(planned.command), cwd=repo_dir, env=env, check=False), planned.env, request
        )
        run = rerun_result(result, time.monotonic() - started, repo_dir, records)
    _record_pre_push_run(repo_dir, planned, request, run)
    return result, run


@suite_run_kind(KIND_RESOLVER_PRE_PUSH)
def _run_pre_push_tests(
    repo_dir: str, iteration: int | None, run_cmd: RunCmd, planned: _PrePushTests, tests: ReviewTestRun
) -> tuple[bool, bool, str | None]:
    test_res, first = _run_recorded(repo_dir, run_cmd, planned, RecordRequest())
    if planned.empty_run_passes and test_res.returncode == PYTEST_NO_TESTS_COLLECTED_EXIT:
        return _targeted_not_measured(tests, first.seconds or 0.0)
    first_run = FirstRun(first, lambda request: _run_recorded(repo_dir, run_cmd, planned, request)[1], planned.mode)
    verdict = None if first.passed else resolver_test_verdict(repo_dir, test_res, first_run, **planned.rerun)
    tests.record(planned.mode, first.seconds)
    if verdict is not None:
        RESOLVER_PRE_PUSH_RUNS.extend(verdict.test_runs)
    if verdict is not None and not verdict.cleared:
        error = verification_error("test", test_res, _bounded_error_context, workspace=repo_dir, iteration=iteration)
        return True, False, f"{error}\n{verdict.note}" if verdict.note else error
    if verdict is not None:
        logger.info("Resolver pre-push test failure cleared: %s", verdict.note)
        record_finished_run(checkout_identity(repo_dir), True, "", planned.selected_tests)
    clear_full_output(repo_dir, "test")
    clear_rejected_attempts(repo_dir)
    RESOLVER_PRE_PUSH_RUNS.extend(_ran_tests_entries(planned))
    return True, True, None


@suite_run_kind(KIND_RESOLVER_PRE_PUSH)
def _verify_whole_tree_tests(
    repo_dir: str,
    iteration: int | None,
    run_cmd: RunCmd,
    tests: ReviewTestRun,
    *,
    affected_empty: bool,
) -> tuple[bool, bool, str | None]:
    target_ref = env_value("HOLON_TARGET_BRANCH") or "main"
    whole = run_whole_tree_tests(
        repo_dir,
        target_ref=target_ref,
        register_untracked=True,
        options=WholeTreeRunOptions(
            runner=ShortSummaryRunner(lambda argv, cwd, _timeout, env: run_cmd(argv, cwd=cwd, env=env, check=False)),
            git_cmd=run_cmd,
            untracked_pathspec=_RESOLVER_PATHSPEC,
            log_fn=logger.info,
        ),
    )
    if whole.status == STATUS_ABSENT:
        return _targeted_not_measured(tests) if affected_empty else (True, True, None)
    if whole.blocks_push:
        tests.run_error = None
        tests.record(TEST_MODE_TARGETED, whole.seconds)
        returncode = (
            whole.measurement.exit_code
            if whole.measurement is not None and whole.measurement.exit_code is not None
            else 1
        )
        raw_output = whole.output or format_whole_tree_failure(whole)
        proc = subprocess.CompletedProcess([], returncode, stdout=raw_output, stderr="")
        return (
            True,
            False,
            verification_error("test", proc, _bounded_error_context, workspace=repo_dir, iteration=iteration),
        )
    clear_full_output(repo_dir, "test")
    clear_rejected_attempts(repo_dir)
    if affected_empty:
        return _targeted_not_measured(tests, whole.seconds)
    tests.record(TEST_MODE_TARGETED, whole.seconds)
    return True, True, None


def _verify_targeted_tests(
    repo_dir: str, iteration: int | None, run_cmd: RunCmd, tests: ReviewTestRun
) -> tuple[bool, bool, str | None]:
    targeted = (list(_changed_worktree_paths(repo_dir, run_cmd)), list(tests.named_paths))
    files = select_targeted_tests(repo_dir, *targeted)
    if not files:
        return _verify_whole_tree_tests(repo_dir, iteration, run_cmd, tests, affected_empty=True)
    logger.info("Resolver pre-push: running %d targeted test file(s); every test is left to CI.", len(files))
    planned = _PrePushTests(
        targeted_impacted_command(files),
        with_short_summary(frozen_env(cwd=repo_dir)),
        TEST_MODE_TARGETED,
        # why: a flaky-suspect re-run repeats the same targeted selection, never the full suite.
        {"run_selection": functools.partial(measure_selection, repo_dir, targeted=targeted)},
        empty_run_passes=True,
    )
    lint_ok, tests_ok, error = _run_pre_push_tests(repo_dir, iteration, run_cmd, planned, tests)
    if not tests_ok:
        return lint_ok, tests_ok, error
    return _verify_whole_tree_tests(
        repo_dir, iteration, run_cmd, tests, affected_empty=tests.run_error == NO_TARGETED_TESTS_REASON
    )


def _verify_tests(
    repo_dir: str,
    iteration: int | None,
    *,
    callbacks: VerifyCallbacks,
    remote_ci_enabled: bool | None = None,
    test_run: ReviewTestRun | None = None,
) -> tuple[bool, bool, str | None]:
    run_cmd = callbacks.run_cmd
    tests = test_run or ReviewTestRun()
    if tests.targeted:
        return _verify_targeted_tests(repo_dir, iteration, run_cmd, tests)
    documentation = _documentation_only_change(repo_dir, run_cmd, _RESOLVER_PATHSPEC)
    test_env = with_short_summary(frozen_env(cwd=repo_dir))
    if documentation:
        logger.info(
            "Resolver pre-push: only documentation changed (%d); the full test suite is left to CI.", len(documentation)
        )
        scans = _repo_wide_scan_tests(repo_dir)
        if not scans:
            return True, True, None
        register_error = _register_untracked(repo_dir, run_cmd, _RESOLVER_PATHSPEC)
        if register_error:
            detail = _bounded_error_context(register_error)
            return True, False, f"Resolver pre-push could not register new files: {detail}"
        planned = _PrePushTests(
            ("uv", "run", "pytest", "-q", *scans),
            test_env,
            TEST_MODE_TARGETED,
            # why: the scan runs a chosen set of test files, never the whole suite.
            {"run_selection": functools.partial(measure_selection, repo_dir, targeted=([], scans))},
        )
        return _run_pre_push_tests(repo_dir, iteration, run_cmd, planned, tests)
    planned = _PrePushTests(_pre_push_test_command(repo_dir, run_cmd, remote_ci_enabled), test_env)
    return _run_pre_push_tests(repo_dir, iteration, run_cmd, planned, tests)
