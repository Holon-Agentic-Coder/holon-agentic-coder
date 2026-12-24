from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from collections.abc import Iterable
from dataclasses import dataclass

from sandbox_executor.entrypoint.executor.self_check_plan_tip import (
    UNBOUNDED_TIMEOUT,
    UNCHANGED_EXIT_CODES,
    PlanTipComparison,
)
from sandbox_executor.entrypoint.executor_impacted_tests import (
    DEFAULT_IMPACTED_TEST_CAP,
    _is_test_module,
    impacted_test_files,
)
from sandbox_executor.entrypoint.review_failure_detail import failed_test_ids
from sandbox_executor.entrypoint.test_failure_classify import SessionRun, rerun_ids_command
from sandbox_executor.entrypoint.test_measurement import run_in_process_group
from sandbox_executor.entrypoint.uv_lock import frozen_env
from sandbox_executor.git import GitRunner

BASE_TEST_SECONDS_BUDGET = 600.0
BASE_COPY_PREFIX = "base_copy_"
BASE_COPY_SUFFIX = "_verdicts.py"
CODE_FILE_SUFFIX = ".py"
TESTS_PATH_SEGMENT = "tests"
NO_BYTECODE_OVERLAY = {"PYTHONDONTWRITEBYTECODE": "1"}
BUDGET_USED = f"not run, the {BASE_TEST_SECONDS_BUDGET:.0f} seconds budget was used"
STOPPED_BY_BUDGET = f"stopped by the {BASE_TEST_SECONDS_BUDGET:.0f} seconds budget"
NO_FREE_PLACE = "not run, its temporary copy has no free place"
OVER_DISCOVERY_LIMIT = (
    f"not run, impacted test discovery found more importing files than its limit of {DEFAULT_IMPACTED_TEST_CAP}"
)

NODE_SEPARATOR = "::"
TEST_FUNCTION_DEFINITION = re.compile(r"^[ \t]*(?:async[ \t]+)?def[ \t]+(test_\w+)", re.MULTILINE)

_PLAN_TIP_LISTING = ["ls-tree", "-r", "-z", "--name-only"]


@dataclass(frozen=True)
class BaseVerdictReport:
    changed_test_cases: tuple[str, ...] = ()
    unrun_test_files: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ChangeSelection:
    source_paths: tuple[str, ...] = ()
    changed_tests: tuple[str, ...] = ()


def base_copy_name(test_file: str) -> str:
    stem = os.path.basename(test_file).removesuffix(CODE_FILE_SUFFIX)
    return f"{BASE_COPY_PREFIX}{stem}{BASE_COPY_SUFFIX}"


def readable_text(repo_dir: str, path: str) -> str:
    try:
        with open(os.path.join(repo_dir, path), encoding="utf-8") as handle:
            return handle.read()
    except (OSError, UnicodeDecodeError):
        # why: a deleted, binary or unreadable file holds no added line and defines no test, so it reads as empty.
        return ""


def _defining_a_test_function(
    paths: Iterable[str], at_plan_tip: set[str], worktree: str, plan_tip: str, git: GitRunner
) -> set[str]:
    texts = {
        path: git(["show", f"{plan_tip}:{path}"]) if path in at_plan_tip else readable_text(worktree, path)
        for path in paths
    }
    return {path for path, text in texts.items() if TEST_FUNCTION_DEFINITION.search(text)}


def changed_source_and_tests(
    worktree: str, change_set: Iterable[str], plan_tip: str, git: GitRunner
) -> ChangeSelection:
    changed = [path for path in change_set if path.endswith(CODE_FILE_SUFFIX)]
    test_named = sorted({path for path in changed if _is_test_module(path)})
    outside_tests = {path for path in changed if TESTS_PATH_SEGMENT not in path.split("/")}
    if not outside_tests:
        return ChangeSelection()
    at_plan_tip = set(git([*_PLAN_TIP_LISTING, plan_tip, "--", *test_named]).split("\0")) if test_named else set()
    # why: a test-named module outside a tests directory is source unless its plan tip, or worktree if new, has a test.
    named_outside_tests = outside_tests.intersection(test_named)
    source = outside_tests - _defining_a_test_function(named_outside_tests, at_plan_tip, worktree, plan_tip, git)
    if not source:
        return ChangeSelection()
    changed_tests = tuple(path for path in test_named if path in at_plan_tip and path not in source)
    return ChangeSelection(tuple(sorted(source)), changed_tests)


def unedited_importing_tests(
    worktree: str, selection: ChangeSelection, change_set: Iterable[str]
) -> tuple[list[str], list[str]]:
    edited = set(change_set)
    if not selection.source_paths:
        return [], []
    found = impacted_test_files(worktree, selection.source_paths, cap=sys.maxsize)
    unedited = [path for path in found if path not in edited and _is_test_module(path)]
    return unedited[:DEFAULT_IMPACTED_TEST_CAP], unedited[DEFAULT_IMPACTED_TEST_CAP:]


def _copy_can_be_placed(worktree: str, copy_path: str) -> bool:
    root = os.path.realpath(worktree)
    directory = os.path.realpath(os.path.dirname(copy_path))
    inside_the_worktree = os.path.commonpath([root, directory]) == root
    return inside_the_worktree and os.path.isdir(directory) and not os.path.lexists(copy_path)


def failing_run_ids(result: subprocess.CompletedProcess[str], run_path: str) -> tuple[str, ...]:
    output = "\n".join(part for part in (result.stdout, result.stderr) if part)
    run_name = os.path.basename(run_path)
    return tuple(
        failed_id
        for failed_id in failed_test_ids(output)
        if os.path.basename(failed_id.partition(NODE_SEPARATOR)[0]) == run_name
    )


def _original_id(run_id: str, test_file: str) -> str:
    _file_part, separator, node = run_id.partition(NODE_SEPARATOR)
    return f"{test_file}{separator}{node}"


@dataclass(frozen=True)
class _HeadFailures:
    test_file: str
    still_failing: tuple[str, ...] = ()
    unparsed_exit_code: int | None = None

    def listed(self, comparison: PlanTipComparison) -> tuple[str, ...]:
        original_ids = tuple(dict.fromkeys(_original_id(case, self.test_file) for case in self.still_failing))
        changed = comparison.changed_against_plan_tip(original_ids)
        if self.unparsed_exit_code is None:
            return changed
        # why: pytest named no case, so the file is listed with the exit code that shows why it failed.
        return tuple(f"{self.test_file} (pytest exit code {self.unparsed_exit_code})" for _ in changed)


@dataclass(frozen=True)
class _BaseTestRun:
    worktree: str
    plan_tip: str
    git: GitRunner
    comparison: PlanTipComparison

    def head_failures(self, run_path: str, test_file: str) -> _HeadFailures:
        environment = {**frozen_env(cwd=self.worktree), **NO_BYTECODE_OVERLAY}
        argv = rerun_ids_command((run_path,))
        result = self.comparison.budgeted_session(argv, self.worktree, UNBOUNDED_TIMEOUT, environment)
        if result.returncode in UNCHANGED_EXIT_CODES:
            return _HeadFailures(test_file)
        parsed = failing_run_ids(result, run_path)
        still_failing = self.comparison.still_failing_on_head(parsed or (run_path,), environment)
        return _HeadFailures(test_file, still_failing, None if parsed else result.returncode)

    def copied_file_failures(self, test_file: str, copy_relative: str) -> _HeadFailures:
        copy_path = os.path.join(self.worktree, copy_relative)
        base_content = self.git(["show", f"{self.plan_tip}:{test_file}"])
        try:
            with open(copy_path, "w", encoding="utf-8") as handle:
                handle.write(base_content)
            return self.head_failures(copy_relative, test_file)
        finally:
            if os.path.lexists(copy_path):
                os.remove(copy_path)

    def report_for(self, test_file: str, changed: bool) -> BaseVerdictReport:
        copy_relative = os.path.join(os.path.dirname(test_file), base_copy_name(test_file))
        if changed and not _copy_can_be_placed(self.worktree, os.path.join(self.worktree, copy_relative)):
            return BaseVerdictReport(unrun_test_files=((test_file, NO_FREE_PLACE),))
        try:
            if changed:
                failures = self.copied_file_failures(test_file, copy_relative)
            else:
                failures = self.head_failures(test_file, test_file)
        except subprocess.TimeoutExpired:
            return BaseVerdictReport(unrun_test_files=((test_file, STOPPED_BY_BUDGET),))
        return BaseVerdictReport(changed_test_cases=failures.listed(self.comparison))


def changed_base_verdicts(
    worktree: str, plan_tip: str, change_set: Iterable[str], git: GitRunner, session: SessionRun | None = None
) -> BaseVerdictReport:
    change_set = list(change_set)
    selection = changed_source_and_tests(worktree, change_set, plan_tip, git)
    importers, over_limit = unedited_importing_tests(worktree, selection, change_set)
    queue = [*((path, True) for path in selection.changed_tests), *((path, False) for path in importers)]
    unrun = [(path, OVER_DISCOVERY_LIMIT) for path in over_limit]
    if not queue:
        return BaseVerdictReport(unrun_test_files=tuple(unrun))
    deadline = time.monotonic() + BASE_TEST_SECONDS_BUDGET
    comparison = PlanTipComparison(worktree, plan_tip, session or run_in_process_group, deadline, time.monotonic)
    base_test_run = _BaseTestRun(worktree, plan_tip, git, comparison)
    changed_test_cases: list[str] = []
    for position, (test_file, changed) in enumerate(queue):
        if deadline - time.monotonic() <= 0:
            unrun.extend((path, BUDGET_USED) for path, _changed in queue[position:])
            break
        report = base_test_run.report_for(test_file, changed)
        changed_test_cases.extend(report.changed_test_cases)
        unrun.extend(report.unrun_test_files)
    return BaseVerdictReport(tuple(changed_test_cases), tuple(unrun))
