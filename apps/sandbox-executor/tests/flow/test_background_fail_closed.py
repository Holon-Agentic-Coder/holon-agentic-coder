from __future__ import annotations

import ast
import dataclasses
import json
import os
import shlex
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint.test_failure_classify import RERUN_COMMAND, run_failing_ids
from sandbox_executor.entrypoint.test_failure_record import MAX_RECORDED_IDS, recorded_failures
from sandbox_executor.entrypoint.test_measurement import TIMEOUT_EXIT_CODE, TestMeasurement, run_in_process_group
from sandbox_executor.flow.review import background_test_measurement, background_verdict
from sandbox_executor.flow.review.background_code_state import same_code_state
from sandbox_executor.flow.review.background_flaky_rerun import _CleanCheckoutReruns, judged_flaky_pass
from sandbox_executor.flow.review.background_measurement_record import (
    BackgroundResult,
    is_complete_failed_row,
    is_linked_flaky_row,
    is_passing_row,
    record_background_result,
    recorded_background_rows,
    reusable_row,
)
from sandbox_executor.flow.review.background_rerun_checkout import (
    _checkout_environment,
    _clean_checkout,
    _rerun_record_path,
)
from sandbox_executor.flow.review.background_stage_lifetime import _started
from sandbox_executor.flow.review.background_suite_process import SUITE_RECORD_FILE, suite_record_path
from sandbox_executor.flow.review.background_test_measurement import BackgroundTestMeasurement
from sandbox_executor.flow.review.background_verdict import (
    _ROW_FAILED,
    _ROW_PASSED,
    _ROW_UNFINISHED,
    _failed_rerun_ids,
    _may_rerun,
    _passed,
    _result_facts,
    _row_class,
    _row_facts,
)
from sandbox_executor.flow.review.head_test_evidence import _measured_failed
from sandbox_executor.git import run_git

from tests.flow.helpers import (
    RECORDED_FAILURE,
    StubSuiteSpawns,
    _git,
    deferred_review_context,
    runner_case,
    runner_record_path,
    write_runner_record,
)

COMMIT = "a" * 40
FAILING_ID = "tests/test_a.py::test_one"
OTHER_ID = "tests/test_a.py::test_two"
SIXTY_IDS = tuple(f"tests/test_many.py::test_{number:02d}" for number in range(60))
KILLED_BY_SIGNAL = -9
REQUIRED_RERUNS = 3
VERDICT_MODULE = Path(background_verdict.__file__)
GUARDED_NAMES = frozenset(
    {
        "rate",
        "failed",
        "errored",
        "exit_code",
        "test_pass_rate",
        "tests_passed",
        "tests_failed",
        "tests_errored",
        "test_exit_code",
    }
)


@dataclass(frozen=True)
class Run:
    rate: Any = 0.9
    failed: Any = 1
    errored: Any = 0
    exit_code: Any = 1
    named: tuple[str, ...] = (FAILING_ID,)
    run_error: str | None = None

    def parsed_ids(self) -> tuple[str, ...]:
        summary = "\n".join(f"FAILED {test_id} - AssertionError" for test_id in self.named)
        return recorded_failures(f"{summary}\n1 failed, 9 passed")[0]

    def result(self) -> BackgroundResult:
        measurement = TestMeasurement(self.rate, 9, self.failed, self.errored, self.exit_code, self.run_error, "")
        return BackgroundResult(COMMIT, measurement, 1.0, 0.0, failing_ids=self.parsed_ids())

    def row(self) -> dict[str, Any]:
        counts = {"test_pass_rate": self.rate, "tests_passed": 9, "tests_failed": self.failed}
        codes = {"tests_errored": self.errored, "test_exit_code": self.exit_code}
        links = {"test_measurement_id": "m-1", "test_failing_ids": list(self.parsed_ids())}
        return {**counts, **codes, **links, "head_sha": COMMIT, "test_measurement": "background"}


CLEAN_PASS = Run(1.0, 0, 0, 0, ())
RUNS = {
    "clean-pass": (CLEAN_PASS, True, False, _ROW_PASSED),
    "one-failure-one-name": (Run(), False, True, _ROW_FAILED),
    "one-failure-one-error-two-names": (Run(0.8, 1, 1, 1, (FAILING_ID, OTHER_ID)), False, True, _ROW_FAILED),
    "sixty-failures-fifty-names": (Run(0.4, 60, 0, 1, SIXTY_IDS), False, False, _ROW_FAILED),
    "two-failures-one-name": (Run(0.8, 2), False, False, _ROW_FAILED),
    "one-failure-two-names": (Run(named=(FAILING_ID, OTHER_ID)), False, False, _ROW_FAILED),
    "one-failure-no-name": (Run(named=()), False, False, _ROW_FAILED),
    "failing-exit-code-without-a-failure": (Run(1.0, 0, 0, 1, ()), False, False, _ROW_FAILED),
    "failing-exit-code-with-a-full-rate": (Run(1.0), False, False, _ROW_FAILED),
    "interrupted-exit-code-2": (Run(exit_code=2), False, False, _ROW_UNFINISHED),
    "internal-error-exit-code-3": (Run(exit_code=3), False, False, _ROW_UNFINISHED),
    "usage-error-exit-code-4": (Run(exit_code=4), False, False, _ROW_UNFINISHED),
    "nothing-collected-exit-code-5": (Run(exit_code=5), False, False, _ROW_UNFINISHED),
    "timeout-exit-code": (Run(exit_code=TIMEOUT_EXIT_CODE), False, False, _ROW_UNFINISHED),
    "killed-by-a-signal": (Run(exit_code=KILLED_BY_SIGNAL), False, False, _ROW_UNFINISHED),
    "exit-code-0-with-a-failed-count": (Run(exit_code=0), False, False, _ROW_UNFINISHED),
    "exit-code-0-with-an-errored-count": (Run(1.0, 0, 1, 0, ()), False, False, _ROW_UNFINISHED),
    "exit-code-0-below-a-full-rate": (Run(0.9, 0, 0, 0, ()), False, False, _ROW_UNFINISHED),
    "boolean-failed-count": (Run(1.0, False, 0, 0, ()), False, False, _ROW_UNFINISHED),
    "boolean-errored-count": (Run(1.0, 0, False, 0, ()), False, False, _ROW_UNFINISHED),
    "boolean-exit-code": (Run(1.0, 0, 0, False, ()), False, False, _ROW_UNFINISHED),
    "missing-count": (Run(1.0, None, 0, 0, ()), False, False, _ROW_UNFINISHED),
    "missing-exit-code": (Run(1.0, 0, 0, None, ()), False, False, _ROW_UNFINISHED),
    "missing-rate": (Run(None, 0, 0, 0, ()), False, False, _ROW_UNFINISHED),
    "boolean-rate": (Run(True, 0, 0, 0, ()), False, False, _ROW_UNFINISHED),
}
UNMEASURED = (
    "boolean-failed-count",
    "boolean-errored-count",
    "boolean-exit-code",
    "missing-count",
    "missing-exit-code",
    "missing-rate",
    "boolean-rate",
)
RUN_TABLE = pytest.mark.parametrize(("run", "passed", "may_rerun", "row_class"), list(RUNS.values()), ids=list(RUNS))


@RUN_TABLE
def test_a_fresh_result_passes_only_as_a_completed_run_without_failures(run, passed, may_rerun, row_class):
    result = run.result()

    assert result.passed is passed
    assert _may_rerun(_result_facts(result)) is may_rerun
    assert result.complete_failure is (row_class == _ROW_FAILED)


@RUN_TABLE
def test_a_recorded_row_is_judged_like_the_fresh_result(run, passed, may_rerun, row_class):
    row = run.row()

    assert is_passing_row(row) is passed
    assert is_complete_failed_row(row) is may_rerun
    assert _row_class(row) == row_class


@pytest.mark.parametrize("name", list(RUNS))
def test_a_result_without_a_rate_or_plain_counts_is_no_measurement(name):
    assert RUNS[name][0].result().blocks is (name in UNMEASURED)


def test_the_sixty_failures_keep_only_the_recorded_names():
    assert len(Run(0.4, 60, 0, 1, SIXTY_IDS).parsed_ids()) == MAX_RECORDED_IDS == 50


def test_a_run_error_is_never_a_measurement():
    result = Run(1.0, 0, 0, 0, (), run_error="the test task timed out").result()

    assert result.blocks and not result.passed and not result.complete_failure


OLD_PASSED_COUNTS = {"test_pass_rate": 1.0, "tests_passed": 10, "tests_failed": 0, "tests_errored": 0}
OLD_FAILED_COUNTS = {"test_pass_rate": 0.9, "tests_passed": 9, "tests_failed": 1, "tests_errored": 0}


@pytest.mark.parametrize(
    ("row", "passed", "row_class"),
    [
        ({**OLD_PASSED_COUNTS, "test_exit_code": 0}, True, _ROW_PASSED),
        ({**OLD_FAILED_COUNTS, "test_exit_code": 1}, False, _ROW_FAILED),
        (OLD_PASSED_COUNTS, False, _ROW_UNFINISHED),
        ({"test_pass_rate": 1.0, "test_exit_code": 0}, False, _ROW_UNFINISHED),
        ({"test_pass_rate": None, "test_measurement": "background_pending"}, False, _ROW_UNFINISHED),
        ({}, False, _ROW_UNFINISHED),
    ],
    ids=["passed", "failed-without-names", "no-exit-code", "no-counts", "pending", "empty"],
)
def test_a_row_without_the_new_fields_is_never_judged_more_leniently(row, passed, row_class):
    assert is_passing_row(row) is passed
    assert is_complete_failed_row(row) is False
    assert _row_class(row) == row_class


def _every_id_passed(count: int, ids: tuple[str, ...] = (FAILING_ID,)) -> list[dict[str, bool]]:
    return [dict.fromkeys(ids, True) for _rerun in range(count)]


@pytest.mark.parametrize(
    ("run", "reruns", "passed"),
    [
        (Run(), _every_id_passed(REQUIRED_RERUNS), True),
        (Run(), _every_id_passed(REQUIRED_RERUNS + 1), True),
        (Run(), _every_id_passed(REQUIRED_RERUNS - 1), False),
        (Run(), [], False),
        (Run(), [*_every_id_passed(REQUIRED_RERUNS - 1), {FAILING_ID: False}], False),
        (Run(), [*_every_id_passed(REQUIRED_RERUNS - 1), {}], False),
        (Run(), [*_every_id_passed(REQUIRED_RERUNS - 1), {OTHER_ID: True}], False),
        (Run(0.8, 1, 1, 1, (FAILING_ID, OTHER_ID)), _every_id_passed(REQUIRED_RERUNS), False),
        (Run(0.4, 60, 0, 1, SIXTY_IDS), _every_id_passed(REQUIRED_RERUNS, SIXTY_IDS), False),
        (Run(named=()), _every_id_passed(REQUIRED_RERUNS, ()), False),
        (Run(exit_code=2), _every_id_passed(REQUIRED_RERUNS), False),
        (Run(exit_code=TIMEOUT_EXIT_CODE), _every_id_passed(REQUIRED_RERUNS), False),
        (Run(run_error="the suite was stopped"), _every_id_passed(REQUIRED_RERUNS), False),
    ],
    ids=[
        "every-rerun-passed",
        "more-reruns-than-required",
        "too-few-reruns",
        "no-rerun",
        "one-rerun-failed",
        "one-rerun-without-the-id",
        "one-rerun-of-another-id",
        "second-id-never-rerun",
        "more-failures-than-names",
        "no-name",
        "interrupted-run",
        "timed-out-run",
        "run-error",
    ],
)
def test_a_failing_run_passes_only_when_every_named_failure_passed_every_required_rerun(run, reruns, passed):
    facts = _result_facts(run.result(), reruns, REQUIRED_RERUNS)

    assert _passed(facts) is passed
    assert not (reruns and _may_rerun(facts))


def test_no_number_of_reruns_passes_without_a_required_count():
    assert _passed(_result_facts(Run().result(), _every_id_passed(REQUIRED_RERUNS))) is False


def test_the_gate_asks_the_verdict_for_a_background_result_and_ignores_the_pre_existing_exemption():
    failed_measurement = Run().result().measurement
    pre_existing = {COMMIT: (FAILING_ID,)}

    assert _measured_failed(None, failed_measurement, pre_existing, COMMIT) is False
    assert _measured_failed(None, failed_measurement, {}, COMMIT) is True
    assert _measured_failed(Run().result(), failed_measurement, pre_existing, COMMIT) is True
    assert pre_existing == {}
    assert _measured_failed(CLEAN_PASS.result(), failed_measurement, {}, COMMIT) is False


def _commit_all(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def test_a_source_file_moved_into_a_bookkeeping_directory_is_a_new_code_state(tmp_path):
    repo = tmp_path.resolve() / "repo"
    (repo / "src").mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "src" / "app.py").write_text("VALUE = 1\n" * 20, encoding="utf-8")
    measured = _commit_all(repo, "source")
    (repo / "plans").mkdir()
    _git(repo, "mv", "src/app.py", "plans/app.py")
    moved = _commit_all(repo, "move the source into the plans")
    (repo / "plans" / "notes.md").write_text("notes\n", encoding="utf-8")
    noted = _commit_all(repo, "notes")

    assert _git(repo, "diff", "--name-only", "--find-renames", measured, moved) == "plans/app.py"
    assert same_code_state(str(repo), measured, moved) is False
    assert same_code_state(str(repo), measured, noted) is False
    assert same_code_state(str(repo), moved, noted) is True


def _is_field_read(node: ast.AST) -> bool:
    key = None
    if isinstance(node, ast.Name):
        key = node.id
    elif isinstance(node, ast.Attribute):
        key = node.attr
    elif isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
        key = node.slice.value
    elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get" and node.args:
        key = node.args[0].value if isinstance(node.args[0], ast.Constant) else None
    return key in GUARDED_NAMES


def _truth_tested(node: ast.AST) -> list[ast.AST]:
    if isinstance(node, ast.Compare):
        return list(ast.walk(node))
    if isinstance(node, ast.BoolOp):
        return list(node.values)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return [node.operand]
    if isinstance(node, ast.If | ast.IfExp | ast.While | ast.Assert):
        return [node.test]
    return list(node.ifs) if isinstance(node, ast.comprehension) else []


def _decisions_on_measured_fields(source: str) -> list[int]:
    nodes = ast.walk(ast.parse(source))
    return [read.lineno for node in nodes for read in _truth_tested(node) if _is_field_read(read)]


@pytest.mark.parametrize(
    "source",
    [
        "passed = measured.rate == 1.0",
        "passed = recorded_rate(row.get('test_pass_rate')) == 1.0",
        "passed = row['test_exit_code'] in (0, 1)",
        "passed = not measured.failed and not measured.errored",
        "blocked = bool(error) or measured.rate is None",
        "label = 'failed' if row.get('tests_failed') else 'passed'",
        "rows = [row for row in rows if row.get('tests_errored')]",
        "if exit_code:\n    passed = False",
    ],
)
def test_the_guard_sees_a_decision_on_a_measured_field(source):
    assert _decisions_on_measured_fields(source)


@pytest.mark.parametrize(
    "source",
    [
        "passed = _passed(_result_facts(result))",
        "awaiting = not commit or _has_rate(payload.get('test_pass_rate'))",
        "fields = {'test_exit_code': measurement.exit_code, 'tests_failed': measurement.failed}",
        "label = 'passed' if result.passed else 'failed'",
        "added = git.returncode != 0",
    ],
)
def test_the_guard_ignores_a_copied_value_and_a_question_to_the_verdict(source):
    assert _decisions_on_measured_fields(source) == []


def _modules_deciding_on_measured_fields() -> set[str]:
    modules = sorted(VERDICT_MODULE.parent.glob("background_*.py"))
    return {module.name for module in modules if _decisions_on_measured_fields(module.read_text(encoding="utf-8"))}


def test_only_the_verdict_module_decides_on_the_rate_the_counts_and_the_exit_code():
    assert _modules_deciding_on_measured_fields() == {VERDICT_MODULE.name}


def test_the_verdict_module_is_a_private_leaf():
    tree = ast.parse(VERDICT_MODULE.read_text(encoding="utf-8"))
    imported = {node.module for node in tree.body if isinstance(node, ast.ImportFrom)}
    imported |= {alias.name for node in tree.body if isinstance(node, ast.Import) for alias in node.names}
    defined = {node.name for node in tree.body if isinstance(node, ast.FunctionDef | ast.ClassDef)}
    defined |= {target.id for node in tree.body if isinstance(node, ast.Assign) for target in node.targets}

    assert {str(name).split(".")[0] for name in imported} <= sys.stdlib_module_names
    assert defined and all(name.startswith("_") for name in defined)


UV_PYTHON = RERUN_COMMAND[: RERUN_COMMAND.index("python") + 1]
THREE_TESTS_FILE = "pkg/tests/test_three.py"
PASSING_TEST, SKIPPED_TEST, BROKEN_TEST = (
    f"{THREE_TESTS_FILE}::{name}" for name in ("test_ok", "test_skip", "test_bad")
)
THREE_TESTS = """import pytest
def test_ok(): pass
def test_skip(): pytest.skip("never run")
def test_bad(): raise AssertionError
"""
CLASS_ID = "tests/test_a.py::TestGroup::test_case[a-b]"
SKIPPED = '<skipped message="skipped"/>'
EXPECTED_FAILURE = '<skipped type="pytest.xfail" message="known"/>'
RECORDED_ERROR = '<error message="setup failed"/>'
OTHER_SOURCE_ROOTS = ("apps/one/src", "apps/two/src")


@pytest.fixture
def measured_repo(tmp_path, monkeypatch) -> Path:
    temp_root = tmp_path.resolve() / "temp root"
    temp_root.mkdir()
    # why: a temporary root with a space proves the quoting of the record option and keeps every checkout in the test.
    monkeypatch.setattr(tempfile, "tempdir", str(temp_root))
    repo = tmp_path.resolve() / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    for source_root in OTHER_SOURCE_ROOTS:
        (repo / source_root).mkdir(parents=True)
        (repo / source_root / "module.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / THREE_TESTS_FILE).parent.mkdir(parents=True)
    (repo / THREE_TESTS_FILE).write_text(THREE_TESTS, encoding="utf-8")
    (repo / "pkg" / "pyproject.toml").write_text('[tool.pytest.ini_options]\nminversion = "7.0"\n', encoding="utf-8")
    _commit_all(repo, "measured commit")
    return repo


def _record(path: str) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


@dataclass
class SessionCall:
    directory: str
    env: dict[str, str]
    record_written: bool = False
    tests_in_directory: bool = False
    checkout_record: dict[str, Any] = dataclasses.field(default_factory=dict)


def _nothing_left(repo: Path) -> bool:
    one_worktree = _git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1
    records = [suite_record_path(str(repo)), _rerun_record_path(str(repo))]
    return one_worktree and os.listdir(tempfile.gettempdir()) == [] and not any(map(os.path.lexists, records))


class Reruns:
    def __init__(self, repo: Path, session: Callable[..., Any] | None, commit: str = "") -> None:
        self.repo = repo
        self.calls: list[SessionCall] = []
        self.evidence: list[dict[str, bool]] = []
        self._session = session
        background = SimpleNamespace(repo_dir=str(repo), commit=commit or _git(repo, "rev-parse", "HEAD"))
        bound = partial(run_failing_ids, session=self._recorded) if session else run_failing_ids
        self.port = _CleanCheckoutReruns(partial(bound, cwd=str(repo)), background, self.evidence)

    def _recorded(self, argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]) -> Any:
        call = SessionCall(cwd, dict(env), tests_in_directory=Path(cwd, THREE_TESTS_FILE).is_file())
        call.checkout_record = _record(_rerun_record_path(str(self.repo)))
        self.calls.append(call)
        completed = self._session(argv, cwd, timeout, env)
        call.record_written = Path(runner_record_path(env) or "").is_file()
        return completed

    def nothing_left(self) -> bool:
        return _nothing_left(self.repo)


def _running_interpreter(argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]) -> Any:
    assert tuple(argv[: len(UV_PYTHON)]) == UV_PYTHON
    return run_in_process_group([sys.executable, *argv[len(UV_PYTHON) :]], cwd, timeout, env)


def test_an_id_rerun_child_runs_in_the_clean_checkout_and_writes_the_runner_record(measured_repo):
    (measured_repo / THREE_TESTS_FILE).unlink()
    _commit_all(measured_repo, "the flow worktree no longer has the tests")
    reruns = Reruns(measured_repo, _running_interpreter, commit=_git(measured_repo, "rev-parse", "HEAD~1"))
    env = {"PATH": os.environ.get("PATH", ""), "PYTEST_ADDOPTS": "--color=no"}

    passed_and_skipped = reruns.port((PASSING_TEST, SKIPPED_TEST), env)
    broken = reruns.port((BROKEN_TEST,), env)

    assert reruns.evidence == [{PASSING_TEST: True, SKIPPED_TEST: False}, {BROKEN_TEST: False}]
    assert (passed_and_skipped.ran, passed_and_skipped.passed, passed_and_skipped.exit_code) == (True, False, 0)
    assert (broken.ran, broken.passed, broken.exit_code) == (True, False, 1)
    assert not (measured_repo / THREE_TESTS_FILE).exists()
    assert [(call.tests_in_directory, call.record_written) for call in reruns.calls] == [(True, True)] * 2
    directories = [call.directory for call in reruns.calls]
    assert len(set(directories)) == 2 and str(measured_repo) not in directories
    assert all(directory == os.path.realpath(directory) for directory in directories)
    assert all(Path(directory).is_relative_to(tempfile.gettempdir()) for directory in directories)
    measured = _git(measured_repo, "rev-parse", "HEAD~1")
    recorded = [call.checkout_record for call in reruns.calls]
    assert recorded == [{"commit": measured, "checkout": directory} for directory in directories]
    assert env == {"PATH": os.environ.get("PATH", ""), "PYTEST_ADDOPTS": "--color=no"}
    assert reruns.nothing_left()


def _session_writing(
    cases: list[str] | str | None, returncode: int = 0, printed: str = "", **totals: int
) -> Callable[..., Any]:
    def session(argv: list[str], _cwd: str, _timeout: float, env: Mapping[str, str]) -> Any:
        record_path = runner_record_path(env) or ""
        if isinstance(cases, str):
            Path(record_path).write_text(cases, encoding="utf-8")
        elif cases is not None:
            write_runner_record(record_path, cases, **totals)
        return subprocess.CompletedProcess(argv, returncode, printed, "")

    return session


TWO_IDS = (FAILING_ID, OTHER_ID)
BOTH_PASSED = [runner_case(FAILING_ID), runner_case(OTHER_ID)]
NONE_PASSED = dict.fromkeys(TWO_IDS, False)
ONLY_THE_FIRST = {FAILING_ID: True, OTHER_ID: False}
BELOW_THE_RUNNER_ROOT = [case.replace('classname="tests.', 'classname="') for case in BOTH_PASSED]


def _first_passed_and_the_other(child: str) -> list[str]:
    return [runner_case(FAILING_ID), runner_case(OTHER_ID, child)]


RECORDS = {
    "both-passed": (_session_writing(BOTH_PASSED), dict.fromkeys(TWO_IDS, True)),
    "runner-root-below-the-repository": (_session_writing(BELOW_THE_RUNNER_ROOT), dict.fromkeys(TWO_IDS, True)),
    "skipped": (_session_writing(_first_passed_and_the_other(SKIPPED)), ONLY_THE_FIRST),
    "expected-failure": (_session_writing(_first_passed_and_the_other(EXPECTED_FAILURE)), ONLY_THE_FIRST),
    "unknown-child": (_session_writing(_first_passed_and_the_other("<rerun/>")), ONLY_THE_FIRST),
    "deselected": (_session_writing([runner_case(FAILING_ID)]), NONE_PASSED),
    "missing-id": (_session_writing([runner_case(FAILING_ID), runner_case(CLASS_ID)]), NONE_PASSED),
    "extra-test-case": (_session_writing([*BOTH_PASSED, runner_case(CLASS_ID)]), NONE_PASSED),
    "same-test-case-twice": (_session_writing([*BOTH_PASSED, runner_case(OTHER_ID)]), NONE_PASSED),
    "failure-with-exit-code-0": (_session_writing(_first_passed_and_the_other(RECORDED_FAILURE)), NONE_PASSED),
    "error-with-exit-code-0": (_session_writing(_first_passed_and_the_other(RECORDED_ERROR)), NONE_PASSED),
    "all-passed-with-exit-code-1": (_session_writing(BOTH_PASSED, returncode=1), NONE_PASSED),
    "all-passed-with-exit-code-5": (_session_writing(BOTH_PASSED, returncode=5), NONE_PASSED),
    "all-passed-killed": (_session_writing(BOTH_PASSED, returncode=KILLED_BY_SIGNAL), NONE_PASSED),
    "no-record": (_session_writing(None), NONE_PASSED),
    "no-record-and-printed-passed": (_session_writing(None, printed="2 passed in 0.01s"), NONE_PASSED),
    "empty-record": (_session_writing(""), NONE_PASSED),
    "unparseable-record": (_session_writing("<testsuites><testsuite"), NONE_PASSED),
    "no-test-suite": (_session_writing("<testsuites/>"), NONE_PASSED),
    "more-tests-than-test-cases": (_session_writing(BOTH_PASSED, tests=3), NONE_PASSED),
    "more-skipped-than-test-cases": (_session_writing(BOTH_PASSED, skipped=1), NONE_PASSED),
    "more-failures-than-test-cases": (_session_writing(BOTH_PASSED, failures=1), NONE_PASSED),
    "fewer-skipped-than-test-cases": (
        _session_writing(_first_passed_and_the_other(SKIPPED), skipped=0),
        NONE_PASSED,
    ),
}


@pytest.mark.parametrize(("session", "outcomes"), list(RECORDS.values()), ids=list(RECORDS))
def test_an_id_passes_a_rerun_only_by_the_exit_code_and_the_record_of_the_runner(measured_repo, session, outcomes):
    reruns = Reruns(measured_repo, session)

    result = reruns.port(TWO_IDS, {})

    assert reruns.evidence == [outcomes]
    assert result.passed is all(outcomes.values())
    assert reruns.nothing_left()


def test_a_class_and_parameters_are_part_of_the_name_of_a_test_case(measured_repo):
    named = Reruns(measured_repo, _session_writing([runner_case(CLASS_ID)]))
    other_parameters = Reruns(measured_repo, _session_writing([runner_case(CLASS_ID.replace("a-b", "a-c"))]))
    other_class = Reruns(measured_repo, _session_writing([runner_case(CLASS_ID.replace("TestGroup", "TestOther"))]))

    assert named.port((CLASS_ID,), {}).passed is True
    assert other_parameters.port((CLASS_ID,), {}).passed is False
    assert other_class.port((CLASS_ID,), {}).passed is False
    assert (named.evidence, other_parameters.evidence) == ([{CLASS_ID: True}], [{CLASS_ID: False}])


def test_ids_below_different_directories_never_match_a_record_without_the_directories(measured_repo):
    ids = ("one/tests/test_a.py::test_one", "two/tests/test_b.py::test_two")
    stripped = [runner_case(ids[0].removeprefix("one/")), runner_case(ids[1].removeprefix("two/"))]

    assert Reruns(measured_repo, _session_writing(stripped)).port(ids, {}).passed is False
    assert Reruns(measured_repo, _session_writing([runner_case(ids[0]), runner_case(ids[1])])).port(ids, {}).passed


def test_the_rerun_environment_keeps_the_given_options_and_points_at_the_checkout(measured_repo):
    reruns = Reruns(measured_repo, _session_writing(BOTH_PASSED))
    given = {"PYTEST_ADDOPTS": "-p no:randomly", "PYTHONPATH": str(measured_repo / "apps" / "one" / "src")}

    reruns.port(TWO_IDS, given)

    (call,) = reruns.calls
    kept, record_option = shlex.split(call.env["PYTEST_ADDOPTS"])[:2], shlex.split(call.env["PYTEST_ADDOPTS"])[2:]
    assert kept == ["-p", "no:randomly"] and len(record_option) == 1
    assert Path(runner_record_path(call.env) or "").parent.parent == Path(tempfile.gettempdir())
    assert not Path(runner_record_path(call.env) or "").is_relative_to(call.directory)
    source_roots = [os.path.join(call.directory, source_root) for source_root in OTHER_SOURCE_ROOTS]
    assert call.env["PYTHONPATH"] == os.pathsep.join(source_roots)
    assert call.env["UV_PROJECT_ENVIRONMENT"] == str(measured_repo / ".venv")
    assert given == {"PYTEST_ADDOPTS": "-p no:randomly", "PYTHONPATH": str(measured_repo / "apps" / "one" / "src")}


def test_a_given_project_environment_is_kept(tmp_path):
    env = _checkout_environment({"UV_PROJECT_ENVIRONMENT": "/given"}, str(tmp_path / "repo"), str(tmp_path / "other"))

    assert env == {"UV_PROJECT_ENVIRONMENT": "/given", "PYTHONPATH": ""}


def test_the_checkout_and_the_record_are_removed_when_the_rerun_raises(measured_repo):
    def raising(*_args: Any) -> Any:
        raise RuntimeError("the runner could not be reached")

    reruns = Reruns(measured_repo, raising)

    with pytest.raises(RuntimeError):
        reruns.port(TWO_IDS, {})

    assert reruns.evidence == [] and len(reruns.calls) == 1
    assert reruns.nothing_left()


@pytest.mark.parametrize("session", [None, _session_writing(BOTH_PASSED)], ids=["real-session", "stub-session"])
def test_a_rerun_without_a_checkout_is_not_run_and_never_touches_the_flow_worktree(measured_repo, session):
    reruns = Reruns(measured_repo, session, commit="f" * 40)

    result = reruns.port(TWO_IDS, {"PATH": os.environ.get("PATH", "")})

    assert (result.ran, result.passed) == (False, False)
    assert reruns.evidence == []
    assert all(not Path(call.directory).exists() for call in reruns.calls)
    assert reruns.nothing_left()


def test_a_rerun_without_a_writable_checkout_record_is_not_run(measured_repo):
    Path(_rerun_record_path(str(measured_repo))).mkdir()
    reruns = Reruns(measured_repo, _session_writing(BOTH_PASSED))

    result = reruns.port(TWO_IDS, {})

    assert (result.ran, result.passed) == (False, False)
    assert reruns.evidence == [] and all(not Path(call.directory).exists() for call in reruns.calls)
    assert _git(measured_repo, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert os.listdir(tempfile.gettempdir()) == []


def _linked_row(run: Run, **link: Any) -> dict[str, Any]:
    kept = {key: value for key, value in run.row().items() if key not in ("test_measurement_id", "test_failing_ids")}
    return {**kept, **link}


FLAKY_ROW = _linked_row(
    CLEAN_PASS, test_outcome="passed_with_flaky", flaky_test_ids=[FAILING_ID], flaky_of="m-1", tests_passed=10
)
FAILED_RERUN_ROW = _linked_row(
    Run(), test_outcome="failed_rerun", failed_rerun_test_ids=[FAILING_ID], failed_rerun_of="m-1"
)
NO_IDS_ROW = {**FAILED_RERUN_ROW, "failed_rerun_test_ids": None}
OTHER_IDS_ROW = {**FAILED_RERUN_ROW, "failed_rerun_test_ids": [OTHER_ID]}
OTHER_MEASUREMENT_ROW = {**FAILED_RERUN_ROW, "failed_rerun_of": "m-2"}
LINKED_ROWS = {
    "failed-row-alone": ([], False, True, ()),
    "flaky-row": ([FLAKY_ROW], True, False, ()),
    "failed-rerun-row": ([FAILED_RERUN_ROW], False, False, (FAILING_ID,)),
    "failed-rerun-row-then-flaky-row": ([FAILED_RERUN_ROW, FLAKY_ROW], False, False, (FAILING_ID,)),
    "flaky-row-then-failed-rerun-row": ([FLAKY_ROW, FAILED_RERUN_ROW], False, False, (FAILING_ID,)),
    "failed-rerun-row-without-ids": ([NO_IDS_ROW, FLAKY_ROW], False, False, (FAILING_ID,)),
    "failed-rerun-row-of-other-ids": ([OTHER_IDS_ROW, FLAKY_ROW], False, False, (OTHER_ID,)),
    "failed-rerun-row-of-another-measurement": ([OTHER_MEASUREMENT_ROW, FLAKY_ROW], True, False, ()),
    "failed-rerun-row-of-another-measurement-alone": ([OTHER_MEASUREMENT_ROW], False, True, ()),
}


@pytest.mark.parametrize(
    ("linked", "passed", "may_rerun", "failed_rerun_ids"), list(LINKED_ROWS.values()), ids=list(LINKED_ROWS)
)
def test_a_recorded_failed_rerun_blocks_its_failed_row_also_next_to_a_flaky_row(
    linked, passed, may_rerun, failed_rerun_ids
):
    failed_row = Run().row()
    rows = [failed_row, *linked]
    facts = _row_facts(failed_row, rows)

    assert (_passed(facts), _may_rerun(facts)) == (passed, may_rerun)
    assert _failed_rerun_ids(failed_row, rows) == failed_rerun_ids
    assert all(is_linked_flaky_row(rows, row) is passed for row in linked if "flaky_of" in row)
    for row in linked:
        assert _row_class(row) == _ROW_UNFINISHED and not is_passing_row(row) and not is_complete_failed_row(row)


def test_a_failed_row_from_before_the_links_is_judged_as_before():
    old_row = {**OLD_FAILED_COUNTS, "test_exit_code": 1, "head_sha": COMMIT, "test_measurement": "background"}
    rows = [old_row, FAILED_RERUN_ROW, FLAKY_ROW]
    facts = _row_facts(old_row, rows)

    assert _failed_rerun_ids(old_row, rows) == ()
    assert (_passed(facts), _may_rerun(facts), _row_class(old_row)) == (False, False, _ROW_FAILED)


def _ledger_text(repo: Path) -> str:
    ledger_files = sorted((repo / "holon-knowledge" / "ledger").rglob("*.jsonl"))
    return "".join(path.read_text(encoding="utf-8") for path in ledger_files)


@pytest.mark.parametrize(
    ("flaky_first", "linked_rows"), [(False, 1), (True, 2)], ids=["failed-rerun-only", "after-a-flaky-row"]
)
def test_a_failed_rerun_is_appended_once_as_a_linked_row_and_the_failed_row_is_never_edited(
    measured_repo, flaky_first, linked_rows
):
    context = deferred_review_context(measured_repo)
    head = _git(measured_repo, "rev-parse", "HEAD")
    failed = dataclasses.replace(Run().result(), commit=head)
    judged_flaky = dataclasses.replace(
        failed, measurement=judged_flaky_pass(failed.measurement), flaky_ids=failed.failing_ids
    )
    rerun_failed = dataclasses.replace(failed, rerun_failed_ids=(FAILING_ID,))
    record_background_result(context, failed)
    text_of_the_failed_run = _ledger_text(measured_repo)

    for result in ([judged_flaky] if flaky_first else []) + [rerun_failed, rerun_failed, judged_flaky]:
        record_background_result(context, result)

    appended = _ledger_text(measured_repo).removeprefix(text_of_the_failed_run)
    assert _ledger_text(measured_repo).startswith(text_of_the_failed_run) and appended.count("\n") == linked_rows
    failed_row, *linked = recorded_background_rows(context, head)
    failed_rerun_row = linked[-1]
    assert (failed_rerun_row["failed_rerun_of"], failed_rerun_row["failed_rerun_test_ids"]) == (
        failed_row["test_measurement_id"],
        [FAILING_ID],
    )
    assert (failed_rerun_row["test_outcome"], failed_rerun_row["test_exit_code"]) == ("failed_rerun", 1)
    assert not {"test_measurement_id", "test_failing_ids", "flaky_of", "flaky_test_ids"} & set(failed_rerun_row)
    reusable = reusable_row(context, head)
    assert reusable is not None
    assert (reusable.row, reusable.flaky_ids, reusable.rerun_failed_ids) == (failed_row, (), (FAILING_ID,))
    assert rerun_failed.outcome() == f"failed again on the re-run of {FAILING_ID}" and not rerun_failed.passed


WAIT_BOUND_SECONDS = 30.0


class SlotWait:
    def __init__(self, repo: Path, released: threading.Event | None = None) -> None:
        self.spawns = StubSuiteSpawns()
        self.spawns.measure = self._wait
        self.reached = threading.Event()
        self.released = released
        self.record_path = suite_record_path(str(repo))
        self.records_at_spawn: list[dict[str, Any]] = []
        self.commit = _git(repo, "rev-parse", "HEAD")
        suite = dataclasses.replace(self.spawns.suite(), session=self._session)
        self.measurement = BackgroundTestMeasurement(self.commit, suite, str(repo))

    def _wait(self, checkout: str, *, runner: Any, cancelled: threading.Event) -> TestMeasurement:
        self.reached.set()
        # why: without a release event the stub waits as the slot wait does, until the measurement is stopped.
        (self.released or cancelled).wait(WAIT_BOUND_SECONDS)
        return self.spawns.run_suite(checkout, runner=runner, cancelled=cancelled)

    def _session(self, *args: Any, on_spawn: Any) -> Any:
        def recorded_spawn(process: Any) -> None:
            on_spawn(process)
            self.records_at_spawn.append(_record(self.record_path))

        return self.spawns.session(*args, on_spawn=recorded_spawn)

    def start(self) -> dict[str, Any]:
        self.measurement.start()
        assert self.reached.wait(WAIT_BOUND_SECONDS)
        return _record(self.record_path)


def test_the_suite_record_names_the_checkout_before_the_slot_wait(measured_repo, monkeypatch):
    released = threading.Event()
    wait = SlotWait(measured_repo, released)
    before_the_checkout: list[tuple[dict[str, Any], bool]] = []

    def git_after_the_record(args: list[str], **options: Any) -> Any:
        if args[:2] == ["worktree", "add"]:
            record = _record(wait.record_path)
            before_the_checkout.append((record, os.path.exists(record["checkout"])))
        return run_git(args, **options)

    monkeypatch.setattr(background_test_measurement, "run_git", git_after_the_record)

    at_the_wait = wait.start()
    checkout = Path(at_the_wait["checkout"])
    checkout_head_at_the_wait = _git(checkout, "rev-parse", "HEAD")
    spawns_at_the_wait = list(wait.spawns.spawned())
    released.set()
    result = wait.measurement.result_for(wait.commit)
    after_the_process_ended = _record(wait.record_path)
    wait.measurement.close()

    assert before_the_checkout == [(at_the_wait, False)]
    assert at_the_wait == {"commit": wait.commit, "checkout": str(checkout)}
    assert checkout == checkout.resolve() and checkout.parent.parent == Path(tempfile.gettempdir())
    assert (checkout_head_at_the_wait, spawns_at_the_wait) == (wait.commit, [])
    assert wait.records_at_spawn == [{**at_the_wait, "pid": 4242, "process_start_time": "start-4242"}]
    assert after_the_process_ended == at_the_wait
    assert result is not None and result.passed and wait.spawns.checkouts == [str(checkout)]
    assert _nothing_left(measured_repo)


def _next_start(repo: Path, left_checkout: str) -> tuple[list[str], list[bool], Any]:
    context = deferred_review_context(repo)
    spawns = StubSuiteSpawns()
    left_at_the_run: list[bool] = []

    def measure(checkout: str, **run: Any) -> TestMeasurement:
        left_at_the_run.append(os.path.exists(os.path.dirname(left_checkout)))
        return spawns.run_suite(checkout, **run)

    spawns.measure = measure
    head = _git(repo, "rev-parse", "HEAD")
    started = _started(context, head, str(repo), spawns.suite())
    result = started.result_for(head)
    started.close()
    cleared = [line for line in context.logs if "left behind" in line]
    return cleared, left_at_the_run, result


def test_a_flow_abandoned_at_the_slot_wait_leaves_a_record_and_a_checkout_that_the_next_start_removes(measured_repo):
    abandoned = SlotWait(measured_repo)
    left = abandoned.start()
    left_names = sorted(os.listdir(tempfile.gettempdir()))

    cleared, left_at_the_run, result = _next_start(measured_repo, left["checkout"])
    abandoned.measurement.stop()

    assert left == {"commit": abandoned.commit, "checkout": left["checkout"]}
    assert left_names == [os.path.basename(os.path.dirname(left["checkout"]))]
    assert (len(cleared), left_at_the_run) == (1, [False])
    assert result is not None and result.passed and abandoned.spawns.spawned() == []
    assert _nothing_left(measured_repo)


def test_an_abandoned_rerun_checkout_is_removed_by_the_next_start(measured_repo):
    head = _git(measured_repo, "rev-parse", "HEAD")
    abandoned = _clean_checkout(str(measured_repo), head)
    checkout = abandoned.__enter__()
    left = _record(_rerun_record_path(str(measured_repo)))
    tests_in_the_checkout = Path(checkout, THREE_TESTS_FILE).is_file()

    cleared, left_at_the_run, result = _next_start(measured_repo, checkout)
    nothing_left = _nothing_left(measured_repo)
    abandoned.__exit__(None, None, None)

    assert left == {"commit": head, "checkout": checkout} and tests_in_the_checkout
    assert (len(cleared), left_at_the_run) == (1, [False])
    assert result is not None and result.passed
    assert nothing_left and _nothing_left(measured_repo)


@pytest.mark.parametrize("blocked_name", [SUITE_RECORD_FILE, f"{SUITE_RECORD_FILE}.unfinished"])
def test_an_unwritable_suite_record_starts_no_suite_and_blocks(measured_repo, blocked_name):
    record_path = Path(suite_record_path(str(measured_repo)))
    (record_path.parent / blocked_name).mkdir()
    spawns = StubSuiteSpawns()
    head = _git(measured_repo, "rev-parse", "HEAD")
    measurement = BackgroundTestMeasurement(head, spawns.suite(), str(measured_repo))

    measurement.start()
    result = measurement.result_for(head)
    measurement.close()

    assert result is not None and result.blocks and not result.passed
    assert "the background suite record could not be written" in result.outcome()
    assert spawns.spawned() == [] and spawns.checkouts == []
    assert _git(measured_repo, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert os.listdir(tempfile.gettempdir()) == []
    assert sorted(path.name for path in record_path.parent.glob(f"{SUITE_RECORD_FILE}*")) == [blocked_name]
