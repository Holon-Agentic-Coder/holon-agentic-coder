from __future__ import annotations

import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from xml.etree import ElementTree

from sandbox_executor.entrypoint.executor.self_check_plan_tip import (
    NODE_SEPARATOR,
    STOPPED_BY_BUDGET,
    UNBOUNDED_TIMEOUT,
    UNCHANGED_EXIT_CODES,
    PlanTipComparison,
    failing_run_ids,
    on_run_path,
)
from sandbox_executor.entrypoint.test_failure_classify import (
    RERUN_COMMAND,
    BaseSnapshot,
    SessionRun,
    _extract_snapshot,
    rerun_ids_command,
)

OUTCOME_DIRECTORY_PREFIX = "holon-self-check-outcomes-"
HYBRID_TREE_PREFIX = "holon-self-check-helpers-"
JUNIT_REPORT_NAME = "outcomes.xml"
SHOWN_SKIPS_FLAG = "-rsx"
PYTHON_SUFFIX = ".py"
PASSED = "passed"
FAILED = "failed"
SKIPPED = "skipped"
FAILED_ELEMENTS = frozenset({"failure", "error"})
CASE_NOW_SKIPS = "this test case passed at the plan tip and now skips against the change"
MODULE_NOW_SKIPS = "this test module ran passing cases at the plan tip and now skips as a whole against the change"
FAILS_WITH_PLAN_TIP_HELPERS = (
    "this test case passes at the plan tip and fails when the change runs with the plan tip test helpers"
)
SKIP_COMPARISON_NOT_POSSIBLE = (
    "skips against the change, but no per-case outcome was read, so the skip was not compared with the plan tip"
)
HELPER_COMPARISON_NOT_POSSIBLE = (
    "reached from a changed test helper, but its run with the plan tip helpers could not be compared"
)
_REPORTED_SKIPS = re.compile(r"\b\d+ (?:skipped|xfailed)\b")


@dataclass(frozen=True)
class ComparedCases:
    changed: tuple[tuple[str, str], ...] = ()
    not_compared: tuple[tuple[str, str], ...] = ()


def reports_skips(result: subprocess.CompletedProcess[str]) -> bool:
    output = "\n".join(part for part in (result.stdout, result.stderr) if part)
    return _REPORTED_SKIPS.search(output) is not None


def _matched_module_parts(dotted_parts: list[str], module_parts: list[str]) -> int:
    for length in range(min(len(dotted_parts), len(module_parts)), 0, -1):
        if dotted_parts[:length] == module_parts[-length:]:
            return length
    return 0


def case_id_on_run_path(classname: str, name: str, run_path: str) -> str | None:
    module_parts = run_path.removesuffix(PYTHON_SUFFIX).split("/")
    if not classname:
        name_parts = name.split(".")
        return run_path if _matched_module_parts(name_parts, module_parts) == len(name_parts) else None
    class_parts = classname.split(".")
    matched = _matched_module_parts(class_parts, module_parts)
    return NODE_SEPARATOR.join([run_path, *class_parts[matched:], name]) if matched else None


def case_outcome(case: ElementTree.Element) -> str:
    tags = {child.tag for child in case}
    if tags & FAILED_ELEMENTS:
        return FAILED
    return SKIPPED if SKIPPED in tags else PASSED


def recorded_outcomes(report_path: str, run_path: str) -> dict[str, str]:
    try:
        report = ElementTree.parse(report_path)
    except (OSError, ElementTree.ParseError):
        return {}
    outcomes: dict[str, str] = {}
    for case in report.getroot().iter("testcase"):
        case_id = case_id_on_run_path(case.get("classname", ""), case.get("name", ""), run_path)
        if case_id is not None and outcomes.get(case_id) != FAILED:
            outcomes[case_id] = case_outcome(case)
    return outcomes


@dataclass(frozen=True)
class OutcomeRecordingSession:
    session: SessionRun
    report_path: str

    def __call__(
        self, argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
    ) -> subprocess.CompletedProcess[str]:
        if os.path.lexists(self.report_path):
            os.remove(self.report_path)
        # why: the flags go before the run ids, which stay last, and the report stays outside the worktree.
        options_end = len(RERUN_COMMAND)
        flags = [f"--junitxml={self.report_path}", SHOWN_SKIPS_FLAG]
        return self.session([*argv[:options_end], *flags, *argv[options_end:]], cwd, timeout, env)


def compared_skips(skipped: tuple[str, ...], plan_tip: Mapping[str, str], test_file: str) -> ComparedCases:
    if not plan_tip:
        return ComparedCases(not_compared=tuple((case, SKIP_COMPARISON_NOT_POSSIBLE) for case in skipped))
    passed_cases = {case for case, outcome in plan_tip.items() if outcome == PASSED and case != test_file}
    changed = [
        (case, MODULE_NOW_SKIPS if case == test_file else CASE_NOW_SKIPS)
        for case in skipped
        if (case == test_file and passed_cases) or case in passed_cases
    ]
    return ComparedCases(tuple(changed))


def now_skipping(comparison: PlanTipComparison, run_path: str, test_file: str, env: Mapping[str, str]) -> ComparedCases:
    with tempfile.TemporaryDirectory(prefix=OUTCOME_DIRECTORY_PREFIX) as directory:
        recording = OutcomeRecordingSession(comparison.budgeted_session, os.path.join(directory, JUNIT_REPORT_NAME))
        recording(rerun_ids_command((run_path,)), comparison.worktree, UNBOUNDED_TIMEOUT, env)
        head = recorded_outcomes(recording.report_path, run_path)
        skipped = tuple(on_run_path(case, test_file) for case, outcome in head.items() if outcome == SKIPPED)
        if not skipped:
            return ComparedCases(not_compared=((test_file, SKIP_COMPARISON_NOT_POSSIBLE),))
        if not BaseSnapshot(comparison.worktree, comparison.plan_tip, recording)(skipped).ran:
            return ComparedCases(not_compared=tuple((case, SKIP_COMPARISON_NOT_POSSIBLE) for case in skipped))
        return compared_skips(skipped, recorded_outcomes(recording.report_path, test_file), test_file)


def copy_head_file(worktree: str, root: str, path: str) -> None:
    target = os.path.join(root, path)
    if not os.path.normpath(target).startswith(os.path.join(os.path.normpath(root), "")):
        return
    if os.path.lexists(target):
        os.remove(target)
    source = os.path.join(worktree, path)
    if os.path.isfile(source):
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copyfile(source, target)


def plan_tip_tree_with_head_sources(worktree: str, plan_tip: str, source_changes: Iterable[str], root: str) -> bool:
    try:
        if not _extract_snapshot(worktree, plan_tip, root):
            return False
        for path in source_changes:
            copy_head_file(worktree, root, path)
    except (OSError, tarfile.TarError):
        return False
    return True


def failing_in_tree(
    comparison: PlanTipComparison, root: str, test_files: Iterable[str]
) -> tuple[tuple[str, ...], list[tuple[str, str]]]:
    environment = BaseSnapshot(comparison.worktree, comparison.plan_tip).environment(root)
    failing: list[str] = []
    not_compared: list[tuple[str, str]] = []
    for test_file in test_files:
        if not os.path.isfile(os.path.join(root, test_file)):
            not_compared.append((test_file, HELPER_COMPARISON_NOT_POSSIBLE))
            continue
        try:
            result = comparison.budgeted_session(rerun_ids_command((test_file,)), root, UNBOUNDED_TIMEOUT, environment)
        except subprocess.TimeoutExpired:
            not_compared.append((test_file, STOPPED_BY_BUDGET))
            continue
        parsed = () if result.returncode in UNCHANGED_EXIT_CODES else failing_run_ids(result, test_file)
        failing.extend(parsed)
        if result.returncode not in UNCHANGED_EXIT_CODES and not parsed:
            not_compared.append((test_file, HELPER_COMPARISON_NOT_POSSIBLE))
    return tuple(dict.fromkeys(failing)), not_compared


def failing_with_plan_tip_helpers(
    comparison: PlanTipComparison, source_changes: Iterable[str], test_files: tuple[str, ...]
) -> ComparedCases:
    root = tempfile.mkdtemp(prefix=HYBRID_TREE_PREFIX)
    try:
        if not plan_tip_tree_with_head_sources(comparison.worktree, comparison.plan_tip, source_changes, root):
            return ComparedCases(not_compared=tuple((path, HELPER_COMPARISON_NOT_POSSIBLE) for path in test_files))
        failing, not_compared = failing_in_tree(comparison, root, test_files)
    finally:
        shutil.rmtree(root, ignore_errors=True)
    verdicts = comparison.changed_against_plan_tip(failing)
    not_compared.extend(
        (case, HELPER_COMPARISON_NOT_POSSIBLE) for case in (*verdicts.uncomparable, *verdicts.collection_errors)
    )
    not_compared.extend((case, STOPPED_BY_BUDGET) for case in verdicts.stopped)
    return ComparedCases(tuple((case, FAILS_WITH_PLAN_TIP_HELPERS) for case in verdicts.changed), tuple(not_compared))
