from __future__ import annotations

import subprocess
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor import last_test_run
from sandbox_executor.entrypoint import executor_test_run
from sandbox_executor.entrypoint.executor_test_run import measure_executor_tests
from sandbox_executor.entrypoint.failed_test_names import failed_tests_of, run_failing_ids
from sandbox_executor.entrypoint.targeted_test_mode import NOT_MEASURED, PYTEST_NO_TESTS_COLLECTED_EXIT
from sandbox_executor.entrypoint.test_failure_classify import ShortSummaryRunner
from sandbox_executor.entrypoint.test_failure_loop import LoopOutcome, measure_selection
from sandbox_executor.entrypoint.test_measurement import (
    NO_COMMIT,
    TestMeasurement,
    checkout_identity,
    paths_needing_a_test,
)
from sandbox_executor.last_test_run import (
    KIND_BACKGROUND,
    KIND_CONSOLIDATED,
    KIND_LOCAL,
    KIND_STAGE_3,
    KIND_TRIAL,
    MAX_NAMED_FAILURES,
    NAMES_MAX_CHARS,
    NO_TEST_NAME_FOUND,
    SHORTENED_MARKER,
    FailedTests,
    SuiteRun,
    bounded_failed_tests,
    forget_test_runs,
    last_failed_tests,
    ran_tests,
    record_suite_run,
    suite_run_kind,
)

from tests.process_helpers import ProcessResult, checked_git

SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


@pytest.fixture(autouse=True)
def no_earlier_test_run() -> Iterator[None]:
    forget_test_runs()
    yield
    forget_test_runs()


FAILING = TestMeasurement(0.5, 1, 1, 0, 1, None, "")
PASSING = TestMeasurement(1.0, 4, 0, 0, 0, None, "")
TIMED_OUT = TestMeasurement(None, None, None, None, 124, "timed out", "")
CLEAN_REPO = SimpleNamespace(run=lambda *_args, **_kwargs: ProcessResult(stdout=""))


def failed_test_names_in(output: str) -> FailedTests:
    failed = failed_tests_of(FAILING, output)
    assert failed is not None
    return failed


def _measured_by_the_seam(workspace: str, returncode: int, stdout: str) -> None:
    test_process = ShortSummaryRunner(lambda argv, *_: subprocess.CompletedProcess(argv, returncode, stdout, ""))
    measure_selection(workspace, test_process)


def _failing_output(count: int) -> str:
    failures = [f"FAILED tests/test_a.py::test_{n} - AssertionError" for n in range(count)]
    return "\n".join(["=== short test summary info ===", *failures, f"{count} failed, 3 passed in 0.5s"])


def test_xdist_failed_and_error_lines_are_named() -> None:
    output = "\n".join(
        [
            "[gw0] FAILED tests/test_a.py::test_x - AssertionError",
            "ERROR tests/test_b.py::test_y - RuntimeError",
            "1 failed, 1 error, 3 passed in 0.5s",
        ]
    )

    failed = failed_test_names_in(output)

    assert failed == FailedTests(("tests/test_a.py::test_x", "tests/test_b.py::test_y"), 0)
    assert failed.log_text() == "failed tests: tests/test_a.py::test_x, tests/test_b.py::test_y"


def test_names_beyond_the_count_bound_are_counted_as_more() -> None:
    failed = failed_test_names_in(_failing_output(MAX_NAMED_FAILURES + 2))

    assert len(failed.names) == MAX_NAMED_FAILURES
    assert failed.omitted == 2
    assert failed.log_text().endswith(" (+2 more)")
    assert failed.record() == {"names": list(failed.names), "omitted": 2}


def test_names_beyond_the_character_bound_are_counted_as_more() -> None:
    long_ids = [f"tests/test_a.py::test_{n}_{'x' * 200}" for n in range(5)]

    failed = bounded_failed_tests(long_ids)

    assert sum(len(name) + 2 for name in failed.names) <= NAMES_MAX_CHARS
    assert len(failed.names) + failed.omitted == len(long_ids)
    assert failed.omitted > 0


def test_one_name_longer_than_the_character_bound_is_shortened() -> None:
    failed = bounded_failed_tests(["tests/test_a.py::test_" + "x" * 1000])
    assert failed.omitted == 0
    assert len(failed.names) == 1
    assert len(failed.names[0]) <= NAMES_MAX_CHARS
    assert failed.names[0].startswith("tests/test_a.py::test_x")
    assert failed.names[0].endswith(SHORTENED_MARKER)


def test_a_long_name_is_shortened_after_its_token_is_redacted() -> None:
    failed = bounded_failed_tests(["tests/test_a.py::test_" + "x" * (NAMES_MAX_CHARS - 30) + SECRET])
    assert SECRET[:8] not in failed.names[0]
    assert len(failed.names[0]) <= NAMES_MAX_CHARS


def test_a_token_in_a_test_id_is_redacted() -> None:
    failed = failed_test_names_in(f"FAILED tests/test_a.py::test_x[{SECRET}] - AssertionError\n1 failed in 0.1s")

    assert failed.names
    assert SECRET not in failed.log_text()
    assert SECRET not in str(failed.record())


def test_a_failing_run_naming_no_test_says_so() -> None:
    failed = failed_tests_of(TIMED_OUT, "Killed\n")

    assert failed is not None
    assert failed.log_text() == NO_TEST_NAME_FOUND
    assert failed.record() == {"names": [], "omitted": 0, "no_test_name_found": True}


def test_a_passing_run_names_nothing() -> None:
    assert failed_tests_of(PASSING, _failing_output(1)) is None


def test_a_targeted_selection_that_selected_no_test_is_not_a_failing_run() -> None:
    no_exit = PYTEST_NO_TESTS_COLLECTED_EXIT
    collected_nothing = TestMeasurement(None, None, None, None, no_exit, None, "", mode="targeted")

    assert failed_tests_of(NOT_MEASURED, "") is None
    assert failed_tests_of(collected_nothing, "no tests ran") is None


def test_a_full_suite_that_collected_nothing_still_says_no_test_name_was_found() -> None:
    collected_nothing = TestMeasurement(None, None, None, None, PYTEST_NO_TESTS_COLLECTED_EXIT, None, "")

    failed = failed_tests_of(collected_nothing, "no tests ran")

    assert failed is not None and failed.log_text() == NO_TEST_NAME_FOUND


A, B = "tests/test_a.py::test_0", "tests/test_b.py::test_1"


@pytest.mark.parametrize("passing", [(KIND_CONSOLIDATED, "c1"), (KIND_LOCAL, "c2")])
def test_a_passing_run_of_another_kind_or_commit_keeps_the_failing_names(passing) -> None:
    record_suite_run(SuiteRun(KIND_LOCAL, "c1", "base", False, (A,)))
    record_suite_run(SuiteRun(*passing, "base", True, full_suite=True))

    assert last_failed_tests() == FailedTests((A,))
    assert ran_tests()


@pytest.mark.parametrize(
    "coverage", [{"full_suite": True}, {"selected_tests": (A, B)}, {"selected_tests": ("tests/test_a.py", B)}]
)
def test_a_passing_run_that_ran_every_named_test_clears_the_record(coverage) -> None:
    record_suite_run(SuiteRun(KIND_LOCAL, "c1", "base", False, (A, B)))
    record_suite_run(SuiteRun(KIND_LOCAL, "c1", "base", True, **coverage))

    assert last_failed_tests() is None
    assert ran_tests()


@pytest.mark.parametrize("selected", [(A,), ("tests/test_a.py",), ("tests/test_a.py::test_00", B), ()])
def test_a_passing_run_of_fewer_tests_keeps_every_name(selected) -> None:
    record_suite_run(SuiteRun(KIND_LOCAL, "c1", "base", False, (A, B)))
    record_suite_run(SuiteRun(KIND_LOCAL, "c1", "base", True, selected_tests=selected))

    assert last_failed_tests() == FailedTests((A, B))


def test_a_record_without_names_is_cleared_by_a_full_run_only() -> None:
    record_suite_run(SuiteRun(KIND_LOCAL, "c1", "base", False))
    record_suite_run(SuiteRun(KIND_LOCAL, "c1", "base", False, (A,)))
    record_suite_run(SuiteRun(KIND_LOCAL, "c1", "base", True, selected_tests=(A,)))
    assert last_failed_tests() == FailedTests((A,))

    record_suite_run(SuiteRun(KIND_LOCAL, "c1", "base", True, full_suite=True))
    assert last_failed_tests() is None


def test_two_failing_runs_of_one_commit_join_their_names_in_order_and_once() -> None:
    record_suite_run(SuiteRun(KIND_LOCAL, "c1", "base", False, (B, A)))
    record_suite_run(SuiteRun(KIND_LOCAL, "c1", "base", False, (A, "tests/test_c.py::test_2")))

    assert last_failed_tests() == FailedTests((B, A, "tests/test_c.py::test_2"))


def test_failing_runs_of_two_commits_join_only_with_the_same_kind_and_base() -> None:
    record_suite_run(SuiteRun(KIND_LOCAL, "c0", "base", False, ("tests/test_old.py::test_old",)))
    record_suite_run(SuiteRun(KIND_BACKGROUND, "c1", "base", False, (A,)))
    record_suite_run(SuiteRun(KIND_BACKGROUND, "c2", "base", False, (B,)))
    record_suite_run(SuiteRun(KIND_LOCAL, "c3", "later", False, ("tests/test_c.py::test_2",)))
    assert last_failed_tests() == FailedTests(("tests/test_c.py::test_2",))

    assert last_failed_tests(lambda base, _branch: base != "later") == FailedTests((A, B))


def test_the_newest_failing_commit_is_the_one_named_and_a_repeated_failure_makes_it_the_newest() -> None:
    record_suite_run(SuiteRun(KIND_LOCAL, "c1", "c1", False, (A,)))
    record_suite_run(SuiteRun(KIND_LOCAL, "c2", "c2", False, (B,)))
    assert last_failed_tests() == FailedTests((B,))

    record_suite_run(SuiteRun(KIND_LOCAL, "c1", "c1", False, (A,)))
    assert last_failed_tests() == FailedTests((A,))


def test_a_record_whose_base_is_no_longer_current_names_nothing() -> None:
    record_suite_run(SuiteRun(KIND_LOCAL, "c1", "base", False, (A,)))

    assert last_failed_tests(lambda _base, _branch: False) is None
    assert ran_tests()


def test_a_trial_run_is_never_read() -> None:
    record_suite_run(SuiteRun(KIND_TRIAL, "c1", "base", False, (A,)))

    assert last_failed_tests() is None
    assert not ran_tests()


def test_a_recorder_that_raises_is_logged_and_changes_no_result(tmp_path, monkeypatch, caplog) -> None:
    def broken(*_args) -> None:
        raise KeyError("record")

    monkeypatch.setattr(last_test_run, "_kept_after", broken)

    _measured_by_the_seam(str(tmp_path), 1, _failing_output(1))

    assert "The tests of a local run could not be recorded: KeyError: 'record'" in caplog.text
    assert not ran_tests()


@pytest.fixture
def app_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "app"
    repo.mkdir()
    (repo / "app.py").write_text("VALUE = 1\n")
    checked_git(repo, "init", "-q", "-b", "main")
    checked_git(repo, "add", "-A")
    checked_git(repo, "commit", "-q", "-m", "init")
    return repo


def _changed(repo: Path, value: int) -> None:
    (repo / "app.py").write_text(f"VALUE = {value}\n")
    checked_git(repo, "add", "-A")


def test_a_run_is_keyed_by_the_commit_or_the_staged_tree_and_never_by_a_path(app_repo) -> None:
    clean = checkout_identity(str(app_repo))
    assert (clean.kind, clean.target, clean.base) == (
        KIND_LOCAL,
        checked_git(app_repo, "rev-parse", "HEAD"),
        checked_git(app_repo, "rev-parse", "HEAD"),
    )

    _changed(app_repo, 2)
    staged = checkout_identity(str(app_repo))
    assert (staged.target, staged.base) == (
        checked_git(app_repo, "write-tree"),
        checked_git(app_repo, "rev-parse", "HEAD"),
    )

    outside = checkout_identity(str(app_repo.parent))
    assert (outside.kind, outside.target, outside.base) == (KIND_LOCAL, NO_COMMIT, NO_COMMIT)


def test_a_declared_kind_holds_for_the_runs_inside_it_only(app_repo) -> None:
    with suite_run_kind(KIND_STAGE_3):
        assert checkout_identity(str(app_repo)).kind == KIND_STAGE_3
    assert checkout_identity(str(app_repo)).kind == KIND_LOCAL


def test_a_detached_tree_is_the_merged_check_until_it_is_reset_for_a_try(app_repo) -> None:
    base = checked_git(app_repo, "rev-parse", "HEAD")
    merged = app_repo.parent / "merged"
    checked_git(app_repo, "worktree", "add", "-q", "--detach", str(merged), base)
    assert checkout_identity(str(merged)).kind == KIND_TRIAL

    _changed(merged, 2)
    checked_git(merged, "commit", "-q", "-m", "merged fixes")
    consolidated = checkout_identity(str(merged))
    assert (consolidated.kind, consolidated.target, consolidated.base) == (
        KIND_CONSOLIDATED,
        checked_git(merged, "rev-parse", "HEAD"),
        base,
    )

    checked_git(merged, "reset", "-q", "--hard", base)
    _changed(merged, 3)
    checked_git(merged, "commit", "-q", "-m", "one fix")
    assert checkout_identity(str(merged)).kind == KIND_TRIAL


def _session(returncode: int, stdout: str):
    return lambda argv, *_: subprocess.CompletedProcess(argv, returncode, stdout, "")


def test_a_passing_rerun_clears_the_names_it_ran_and_returns_the_plain_result(app_repo, monkeypatch) -> None:
    monkeypatch.setenv("HOME", "/home/tester")
    _measured_by_the_seam(str(app_repo), 1, _failing_output(1))

    partial = run_failing_ids(("-m", "not stress", B), {"HOME": "/home/tester"}, str(app_repo), _session(0, "1 passed"))
    assert partial.ran and partial.passed
    assert last_failed_tests() == FailedTests((A,))

    run_failing_ids((A,), {"HOME": "/tmp/scrubbed"}, str(app_repo), _session(0, "1 passed"))
    assert last_failed_tests() == FailedTests((A,))

    run_failing_ids((A,), {"HOME": "/home/tester"}, str(app_repo), _session(0, "1 passed"))
    assert last_failed_tests() is None


@pytest.mark.parametrize("exit_code", [4, 5])
def test_a_rerun_that_collected_nothing_is_not_recorded(app_repo, exit_code) -> None:
    rerun = run_failing_ids((A,), {}, str(app_repo), _session(exit_code, "no tests ran"))

    assert rerun.exit_code == exit_code and not rerun.passed
    assert not ran_tests()


def test_only_documentation_and_record_files_are_accepted_as_untested() -> None:
    accepted = ["NOTES.md", "executions/E-1.md", "holon-knowledge/ledger/runs.jsonl"]
    refused = ["README.md", "docs/guide.md", "plans/I-1/P-2.md", "app.py", "tests/data.json", "pyproject.toml"]

    assert paths_needing_a_test([*accepted, *refused]) == tuple(refused)


def test_the_measurement_seam_records_a_failing_run_and_a_later_passing_run_clears_it(tmp_path) -> None:
    _measured_by_the_seam(str(tmp_path), 1, _failing_output(1))
    assert last_failed_tests() == FailedTests(("tests/test_a.py::test_0",), 0)

    _measured_by_the_seam(str(tmp_path), 0, "4 passed in 0.1s")

    assert last_failed_tests() is None


def test_forgetting_test_runs_clears_the_record(tmp_path) -> None:
    _measured_by_the_seam(str(tmp_path), 1, _failing_output(3))

    forget_test_runs()

    assert last_failed_tests() is None


def _executor_run(monkeypatch: pytest.MonkeyPatch, stdout: str, returncode: int) -> None:
    test_process = (lambda argv, *_: subprocess.CompletedProcess(argv, returncode, stdout, ""),)
    monkeypatch.setattr(ShortSummaryRunner.__init__, "__defaults__", test_process)
    monkeypatch.setattr(executor_test_run, "peak_memory_fraction", lambda: None)


def test_the_executor_row_names_the_failed_tests_of_a_run_the_loop_did_not_take(tmp_path, monkeypatch) -> None:
    _executor_run(monkeypatch, _failing_output(MAX_NAMED_FAILURES + 1), 1)

    row = measure_executor_tests(str(tmp_path), CLEAN_REPO, "success", failure_loop=lambda *_: None)

    assert row["test_failed_names"]["omitted"] == 1
    assert row["test_failed_names"]["names"][0] == "tests/test_a.py::test_0"


def test_the_executor_row_names_the_failing_ids_of_the_failure_loop_redacted(tmp_path, monkeypatch) -> None:
    _executor_run(monkeypatch, _failing_output(1), 1)

    row = measure_executor_tests(
        "/w",
        CLEAN_REPO,
        "success",
        failure_loop=lambda *_: SimpleNamespace(
            run=lambda measurement, _output: LoopOutcome("blocked", measurement, failing_ids=(f"t.py::x[{SECRET}]",))
        ),
    )

    assert len(row["test_failed_names"]["names"]) == 1
    assert SECRET not in str(row)


def test_the_executor_row_of_a_timed_out_run_says_no_test_name_was_found(tmp_path, monkeypatch) -> None:
    _executor_run(monkeypatch, "Killed", 124)

    row = measure_executor_tests(str(tmp_path), CLEAN_REPO, "success", failure_loop=lambda *_: None)

    assert row["test_failed_names"] == {"names": [], "omitted": 0, "no_test_name_found": True}


def test_the_executor_row_of_a_fix_rerun_that_timed_out_names_no_stale_test(tmp_path, monkeypatch) -> None:
    _executor_run(monkeypatch, _failing_output(1), 1)

    row = measure_executor_tests(
        str(tmp_path),
        CLEAN_REPO,
        "success",
        failure_loop=lambda *_: SimpleNamespace(run=lambda *_: LoopOutcome("blocked", TIMED_OUT)),
    )

    assert row["test_failed_names"] == {"names": [], "omitted": 0, "no_test_name_found": True}


def test_the_executor_row_of_a_passing_run_names_no_test(tmp_path, monkeypatch) -> None:
    _executor_run(monkeypatch, "5 passed in 1s", 0)

    assert "test_failed_names" not in measure_executor_tests(str(tmp_path), CLEAN_REPO, "success")
