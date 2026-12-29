from __future__ import annotations

import os
import re
import subprocess
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace

from sandbox_executor.entrypoint.executor.self_check_plan_tip import (
    BASE_TEST_SECONDS_BUDGET,
    NODE_SEPARATOR,
    STOPPED_BY_BUDGET,
    UNBOUNDED_TIMEOUT,
    UNCHANGED_EXIT_CODES,
    PlanTipComparison,
    failing_run_ids,
)
from sandbox_executor.entrypoint.executor.self_check_skipped_cases import (
    ComparedCases,
    failing_with_plan_tip_helpers,
    now_skipping,
    reports_skips,
)
from sandbox_executor.entrypoint.executor.self_check_test_reach import (
    CONFTEST_NAME,
    PAST_HOP_LIMIT,
    STOPPED_IMPORT_REACH,
    STOPPED_REACH,
    UNREACHED_RULE_FILE,
    UNREADABLE_FILE,
    ImportGraph,
    import_graph,
    is_outside_tests,
    is_rule_file,
    listed_unrun,
    tests_naming_each_file,
)
from sandbox_executor.entrypoint.executor.self_check_test_reach import (
    tests_naming_files as tests_naming_files,
)
from sandbox_executor.entrypoint.executor_impacted_tests import DEFAULT_IMPACTED_TEST_CAP, _is_test_module
from sandbox_executor.entrypoint.test_failure_classify import SessionRun, rerun_ids_command
from sandbox_executor.entrypoint.test_measurement import run_in_process_group
from sandbox_executor.entrypoint.uv_lock import frozen_env
from sandbox_executor.git import GitRunner

BASE_COPY_PREFIX = "base_copy_"
BASE_COPY_SUFFIX = "_verdicts.py"
CODE_FILE_SUFFIX = ".py"
NO_BYTECODE_OVERLAY = {"PYTHONDONTWRITEBYTECODE": "1"}
BUDGET_USED = f"not run, the {BASE_TEST_SECONDS_BUDGET:.0f} seconds budget was used"
NO_FREE_PLACE = "not run, its temporary copy has no free place"
OVER_DISCOVERY_LIMIT = (
    f"not run, impacted test discovery found more importing files than its limit of {DEFAULT_IMPACTED_TEST_CAP}"
)
ABSENT_AT_PLAN_TIP = "fails against the change and is not found at the plan tip, so its verdict could not be compared"
COLLECTION_ERROR_ON_BOTH_TREES = "failed collection on both head and plan tip, so its verdicts could not be compared"
ID_NOT_RESOLVED = "fails against the change but its full test id could not be read from the pytest output"

TEST_FUNCTION_DEFINITION = re.compile(r"^[ \t]*(?:async[ \t]+)?def[ \t]+(test_\w+)", re.MULTILINE)

_PLAN_TIP_LISTING = ["ls-tree", "-r", "-z", "--name-only"]


@dataclass(frozen=True)
class BaseVerdictReport:
    changed_test_cases: tuple[str, ...] = ()
    unrun_test_files: tuple[tuple[str, str], ...] = ()
    uncomparable_test_cases: tuple[tuple[str, str], ...] = ()
    changed_with_detail: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ChangeSelection:
    source_paths: tuple[str, ...] = ()
    changed_tests: tuple[str, ...] = ()
    named_sources: tuple[str, ...] = ()
    changed_helpers: tuple[str, ...] = ()


@dataclass(frozen=True)
class SelectedTests:
    importers: tuple[str, ...] = ()
    helper_reached: tuple[str, ...] = ()
    unrun: tuple[tuple[str, str], ...] = ()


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


def _source_and_plan_tip_tests(
    outside_tests: set[str], test_named: list[str], worktree: str, plan_tip: str, git: GitRunner
) -> tuple[set[str], tuple[str, ...]]:
    at_plan_tip = set(git([*_PLAN_TIP_LISTING, plan_tip, "--", *test_named]).split("\0")) if test_named else set()
    # why: a test-named module outside a tests directory is source unless its plan tip, or worktree if new, has a test.
    named_outside_tests = outside_tests.intersection(test_named)
    source = outside_tests - _defining_a_test_function(named_outside_tests, at_plan_tip, worktree, plan_tip, git)
    return source, tuple(path for path in test_named if path in at_plan_tip and path not in source)


def _plan_tip_file_text(plan_tip: str, git: GitRunner) -> Callable[[str], str]:
    def text(path: str) -> str:
        listed = git([*_PLAN_TIP_LISTING, plan_tip, "--", path]).split("\0")
        return git(["show", f"{plan_tip}:{path}"]) if path in listed else ""

    return text


def _rule_files_and_helpers(
    worktree: str, change_set: list[str], plan_tip_text: Callable[[str], str]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    named_sources = sorted(
        path for path in change_set if is_outside_tests(path) and is_rule_file(worktree, path, plan_tip_text)
    )
    code_in_tests = (path for path in change_set if path.endswith(CODE_FILE_SUFFIX) and not is_outside_tests(path))
    return tuple(named_sources), tuple(sorted(path for path in code_in_tests if not _is_test_module(path)))


def changed_source_and_tests(
    worktree: str, change_set: Iterable[str], plan_tip: str, git: GitRunner
) -> ChangeSelection:
    change_set = list(change_set)
    changed = [path for path in change_set if path.endswith(CODE_FILE_SUFFIX)]
    named_sources, helpers = _rule_files_and_helpers(worktree, change_set, _plan_tip_file_text(plan_tip, git))
    test_named = sorted({path for path in changed if _is_test_module(path)})
    outside_tests = {path for path in changed if is_outside_tests(path)}
    # why: with no changed source, a plan tip tree holding the head sources is the plan tip, so helpers alone wait.
    if not outside_tests and not named_sources:
        return ChangeSelection()
    source, changed_tests = _source_and_plan_tip_tests(outside_tests, test_named, worktree, plan_tip, git)
    if not source and not named_sources:
        return ChangeSelection()
    return ChangeSelection(tuple(sorted(source)), changed_tests, named_sources, helpers)


def _plan_tip_texts(paths: Iterable[str], plan_tip: str, git: GitRunner) -> Callable[[str], str]:
    fixture_files = sorted(path for path in paths if os.path.basename(path) == CONFTEST_NAME)
    at_plan_tip = set(git([*_PLAN_TIP_LISTING, plan_tip, "--", *fixture_files]).split("\0")) if fixture_files else set()
    texts = {path: git(["show", f"{plan_tip}:{path}"]) for path in fixture_files if path in at_plan_tip}
    return lambda path: texts.get(path, "")


def discovered_tests(
    worktree: str, selection: ChangeSelection, edited: set[str], git: GitRunner, head_graph: ImportGraph
) -> SelectedTests:
    importers, past_limit = head_graph.reach(selection.source_paths) if selection.source_paths else ((), ())
    named_tests, unreached_rules = tests_naming_each_file(worktree, selection.named_sources, git)
    found = dict.fromkeys([*importers, *named_tests])
    unedited = [path for path in found if path not in edited and _is_test_module(path)]
    unrun = (
        *listed_unrun(unedited[DEFAULT_IMPACTED_TEST_CAP:], OVER_DISCOVERY_LIMIT),
        *listed_unrun((path for path in past_limit if path not in found and path not in edited), PAST_HOP_LIMIT),
        *listed_unrun(head_graph.left_out, STOPPED_REACH),
        *listed_unrun((path for path in head_graph.stopped_importers if path not in found), STOPPED_IMPORT_REACH),
        # why: reach starts from a changed source, so its own parse never hides a test reaching it.
        *listed_unrun((path for path in head_graph.unreadable if path not in selection.source_paths), UNREADABLE_FILE),
        *listed_unrun(unreached_rules, UNREACHED_RULE_FILE),
    )
    return SelectedTests(tuple(unedited[:DEFAULT_IMPACTED_TEST_CAP]), (), unrun)


def with_helper_tests(
    discovery: SelectedTests, selection: ChangeSelection, head_graph: ImportGraph, plan_tip: str, git: GitRunner
) -> SelectedTests:
    reached = head_graph.reach(selection.changed_helpers)[0] if selection.changed_helpers else ()
    at_plan_tip = set(git([*_PLAN_TIP_LISTING, plan_tip, "--", *reached]).split("\0")) if reached else set()
    # why: a test added by the change has no plan tip version to run against the plan tip helpers.
    reached = tuple(path for path in reached if path in at_plan_tip)
    over_limit = listed_unrun(reached[DEFAULT_IMPACTED_TEST_CAP:], OVER_DISCOVERY_LIMIT)
    return replace(discovery, helper_reached=reached[:DEFAULT_IMPACTED_TEST_CAP], unrun=(*discovery.unrun, *over_limit))


def reach_graph(
    worktree: str, selection: ChangeSelection, deadline: float, plan_tip_text: Callable[[str], str]
) -> ImportGraph:
    if not selection.source_paths and not selection.changed_helpers:
        return ImportGraph()
    return import_graph(worktree, deadline, time.monotonic, plan_tip_text)


def _copy_can_be_placed(worktree: str, copy_path: str) -> bool:
    root = os.path.realpath(worktree)
    directory = os.path.realpath(os.path.dirname(copy_path))
    inside_the_worktree = os.path.commonpath([root, directory]) == root
    return inside_the_worktree and os.path.isdir(directory) and not os.path.lexists(copy_path)


def _original_id(run_id: str, test_file: str) -> str:
    _file_part, separator, node = run_id.partition(NODE_SEPARATOR)
    return f"{test_file}{separator}{node}"


@dataclass(frozen=True)
class _HeadFailures:
    test_file: str
    still_failing: tuple[str, ...] = ()
    unparsed_exit_code: int | None = None
    unresolved: tuple[str, ...] = ()
    skips: ComparedCases = field(default_factory=ComparedCases)

    def listed(self, comparison: PlanTipComparison) -> BaseVerdictReport:
        still_failing = tuple(dict.fromkeys(_original_id(case, self.test_file) for case in self.still_failing))
        verdicts = comparison.changed_against_plan_tip(still_failing)
        uncomparable = (
            *((_original_id(case, self.test_file), ID_NOT_RESOLVED) for case in self.unresolved),
            *((case, ABSENT_AT_PLAN_TIP) for case in verdicts.uncomparable),
            *((case, COLLECTION_ERROR_ON_BOTH_TREES) for case in verdicts.collection_errors),
            *((case, STOPPED_BY_BUDGET) for case in verdicts.stopped),
            *self.skips.not_compared,
        )
        changed = verdicts.changed
        if self.unparsed_exit_code is not None:
            # why: pytest named no case, so the file is listed with the exit code that shows why it failed.
            changed = tuple(f"{self.test_file} (pytest exit code {self.unparsed_exit_code})" for _ in changed)
        return BaseVerdictReport(changed, (), uncomparable, self.skips.changed)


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
        skips = self.compared_skips(run_path, test_file, environment) if reports_skips(result) else ComparedCases()
        if result.returncode in UNCHANGED_EXIT_CODES:
            return _HeadFailures(test_file, skips=skips)
        parsed = failing_run_ids(result, run_path)
        if not parsed:
            still_failing = self.comparison.still_failing_on_head((run_path,), environment)
            return _HeadFailures(test_file, still_failing, result.returncode, skips=skips)
        head_ids = self.comparison.resolved_head_ids(parsed, run_path, environment)
        still_failing = (
            self.comparison.still_failing_on_head(head_ids.resolved, environment) if head_ids.resolved else ()
        )
        return _HeadFailures(test_file, still_failing, unresolved=head_ids.unresolved, skips=skips)

    def compared_skips(self, run_path: str, test_file: str, environment: Mapping[str, str]) -> ComparedCases:
        try:
            return now_skipping(self.comparison, run_path, test_file, environment)
        except subprocess.TimeoutExpired:
            return ComparedCases(not_compared=((test_file, STOPPED_BY_BUDGET),))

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

    def reports_within_budget(self, queue: list[tuple[str, bool]]) -> list[BaseVerdictReport]:
        reports: list[BaseVerdictReport] = []
        for position, (test_file, changed) in enumerate(queue):
            if self.comparison.out_of_time():
                left = listed_unrun((path for path, _changed in queue[position:]), BUDGET_USED)
                return [*reports, BaseVerdictReport(unrun_test_files=left)]
            reports.append(self.report_for(test_file, changed))
        return reports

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
        return failures.listed(self.comparison)


def _helper_report(
    comparison: PlanTipComparison, change_set: list[str], discovery: SelectedTests, already_changed: list[str]
) -> BaseVerdictReport:
    if not discovery.helper_reached:
        return BaseVerdictReport()
    if comparison.out_of_time():
        return BaseVerdictReport(unrun_test_files=listed_unrun(discovery.helper_reached, BUDGET_USED))
    source_changes = [path for path in change_set if is_outside_tests(path)]
    compared = failing_with_plan_tip_helpers(comparison, source_changes, discovery.helper_reached)
    changed = tuple(entry for entry in compared.changed if entry[0] not in already_changed)
    return BaseVerdictReport(uncomparable_test_cases=compared.not_compared, changed_with_detail=changed)


def changed_base_verdicts(
    worktree: str, plan_tip: str, change_set: Iterable[str], git: GitRunner, session: SessionRun | None = None
) -> BaseVerdictReport:
    change_set = list(change_set)
    selection = changed_source_and_tests(worktree, change_set, plan_tip, git)
    deadline = time.monotonic() + BASE_TEST_SECONDS_BUDGET
    graph = reach_graph(worktree, selection, deadline, _plan_tip_texts(selection.changed_helpers, plan_tip, git))
    discovery = discovered_tests(worktree, selection, set(change_set), git, graph)
    discovery = with_helper_tests(discovery, selection, graph, plan_tip, git)
    queue = [*((path, True) for path in selection.changed_tests), *((path, False) for path in discovery.importers)]
    if not queue and not discovery.helper_reached:
        return BaseVerdictReport(unrun_test_files=discovery.unrun)
    comparison = PlanTipComparison(worktree, plan_tip, session or run_in_process_group, deadline, time.monotonic)
    reports = _BaseTestRun(worktree, plan_tip, git, comparison).reports_within_budget(queue)
    changed_test_cases = [case for report in reports for case in report.changed_test_cases]
    reports.append(_helper_report(comparison, change_set, discovery, changed_test_cases))
    return merged_report(BaseVerdictReport(unrun_test_files=discovery.unrun), *reports)


def merged_report(*reports: BaseVerdictReport) -> BaseVerdictReport:
    return BaseVerdictReport(
        tuple(case for report in reports for case in report.changed_test_cases),
        tuple(entry for report in reports for entry in report.unrun_test_files),
        tuple(entry for report in reports for entry in report.uncomparable_test_cases),
        tuple(entry for report in reports for entry in report.changed_with_detail),
    )
