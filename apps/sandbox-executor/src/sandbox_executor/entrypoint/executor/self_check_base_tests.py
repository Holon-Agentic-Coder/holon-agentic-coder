from __future__ import annotations

import os
import re
import subprocess
import time
from collections.abc import Iterable
from dataclasses import dataclass

from sandbox_executor.entrypoint.executor_impacted_tests import _is_test_module
from sandbox_executor.entrypoint.review_failure_detail import failed_test_ids
from sandbox_executor.entrypoint.test_failure_classify import PYTEST_NO_TESTS_COLLECTED, SessionRun, rerun_ids_command
from sandbox_executor.entrypoint.test_measurement import run_in_process_group
from sandbox_executor.entrypoint.uv_lock import frozen_env
from sandbox_executor.git import GitRunner

BASE_TEST_FILE_LIMIT = 3
BASE_TEST_SECONDS_LIMIT = 120.0
BASE_COPY_PREFIX = "base_copy_"
BASE_COPY_SUFFIX = "_verdicts.py"
CODE_FILE_SUFFIX = ".py"
TESTS_PATH_SEGMENT = "tests"
NO_BYTECODE_OVERLAY = {"PYTHONDONTWRITEBYTECODE": "1"}
UNCHANGED_EXIT_CODES = (0, PYTEST_NO_TESTS_COLLECTED)

NODE_SEPARATOR = "::"
TEST_FUNCTION_DEFINITION = re.compile(r"^[ \t]*(?:async[ \t]+)?def[ \t]+(test_\w+)", re.MULTILINE)

_PLAN_TIP_LISTING = ["ls-tree", "-r", "-z", "--name-only"]


@dataclass(frozen=True)
class BaseVerdictReport:
    changed_test_cases: tuple[str, ...] = ()
    bound_statements: tuple[str, ...] = ()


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


def changed_tests_with_a_base_version(
    worktree: str, change_set: Iterable[str], plan_tip: str, git: GitRunner
) -> list[str]:
    changed = [path for path in change_set if path.endswith(CODE_FILE_SUFFIX)]
    test_named = sorted({path for path in changed if _is_test_module(path)})
    outside_tests = {path for path in changed if TESTS_PATH_SEGMENT not in path.split("/")}
    if not test_named or not outside_tests:
        return []
    at_plan_tip = set(git([*_PLAN_TIP_LISTING, plan_tip, "--", *test_named]).split("\0"))
    # why: a test-named module outside a tests directory is source unless its plan tip, or worktree if new, has a test.
    named_outside_tests = outside_tests.intersection(test_named)
    source = outside_tests - _defining_a_test_function(named_outside_tests, at_plan_tip, worktree, plan_tip, git)
    if not source:
        return []
    return [path for path in test_named if path in at_plan_tip and path not in source]


def _copy_can_be_placed(worktree: str, copy_path: str) -> bool:
    root = os.path.realpath(worktree)
    directory = os.path.realpath(os.path.dirname(copy_path))
    inside_the_worktree = os.path.commonpath([root, directory]) == root
    return inside_the_worktree and os.path.isdir(directory) and not os.path.lexists(copy_path)


def _changed_cases(result: subprocess.CompletedProcess[str], test_file: str) -> tuple[str, ...]:
    if result.returncode in UNCHANGED_EXIT_CODES:
        return ()
    output = "\n".join(part for part in (result.stdout, result.stderr) if part)
    copy_name = base_copy_name(test_file)
    # why: the base cases are taken to pass at the plan tip, so a failing or erroring case is a changed verdict.
    cases: list[str] = []
    for failed_id in failed_test_ids(output):
        file_part, separator, node = failed_id.partition(NODE_SEPARATOR)
        if os.path.basename(file_part) == copy_name:
            cases.append(f"{test_file}{separator}{node}")
    return tuple(cases) or (f"{test_file} (pytest exit code {result.returncode})",)


@dataclass(frozen=True)
class _BaseTestRun:
    worktree: str
    plan_tip: str
    git: GitRunner
    session: SessionRun

    def report_for(self, test_file: str, timeout: float) -> BaseVerdictReport:
        copy_relative = os.path.join(os.path.dirname(test_file), base_copy_name(test_file))
        copy_path = os.path.join(self.worktree, copy_relative)
        if not _copy_can_be_placed(self.worktree, copy_path):
            return BaseVerdictReport(bound_statements=(f"base tests: {test_file} not run, its copy has no free place",))
        base_content = self.git(["show", f"{self.plan_tip}:{test_file}"])
        environment = {**frozen_env(cwd=self.worktree), **NO_BYTECODE_OVERLAY}
        try:
            with open(copy_path, "w", encoding="utf-8") as handle:
                handle.write(base_content)
            result = self.session(rerun_ids_command((copy_relative,)), self.worktree, timeout, environment)
        except subprocess.TimeoutExpired:
            return BaseVerdictReport(bound_statements=(f"base tests: {test_file} stopped after the time limit",))
        finally:
            if os.path.lexists(copy_path):
                os.remove(copy_path)
        return BaseVerdictReport(changed_test_cases=_changed_cases(result, test_file))


def changed_base_verdicts(
    worktree: str, plan_tip: str, change_set: Iterable[str], git: GitRunner, session: SessionRun | None = None
) -> BaseVerdictReport:
    kept = changed_tests_with_a_base_version(worktree, change_set, plan_tip, git)
    selected = kept[:BASE_TEST_FILE_LIMIT]
    statements: list[str] = []
    if len(kept) > len(selected):
        statements.append(f"base tests: only the first {len(selected)} of {len(kept)} changed test files were run")
    base_test_run = _BaseTestRun(worktree, plan_tip, git, session or run_in_process_group)
    changed_test_cases: list[str] = []
    deadline = time.monotonic() + BASE_TEST_SECONDS_LIMIT
    for position, test_file in enumerate(selected):
        remaining_seconds = deadline - time.monotonic()
        if remaining_seconds <= 0:
            not_run = len(selected) - position
            statements.append(
                f"base tests: {not_run} file(s) not run, the {BASE_TEST_SECONDS_LIMIT:.0f} seconds were used"
            )
            break
        report = base_test_run.report_for(test_file, remaining_seconds)
        changed_test_cases.extend(report.changed_test_cases)
        statements.extend(report.bound_statements)
    return BaseVerdictReport(tuple(changed_test_cases), tuple(statements))
