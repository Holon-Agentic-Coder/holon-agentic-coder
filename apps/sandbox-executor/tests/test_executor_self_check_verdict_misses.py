from __future__ import annotations

import hashlib
import math
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint import test_failure_classify as failure_classify
from sandbox_executor.entrypoint.executor import self_check
from sandbox_executor.entrypoint.executor import self_check_base_tests as base_tests
from sandbox_executor.entrypoint.executor import self_check_plan_tip as plan_tip_check
from sandbox_executor.entrypoint.executor import self_check_skipped_cases as skipped_cases
from sandbox_executor.entrypoint.executor import self_check_test_reach as test_reach
from sandbox_executor.entrypoint.test_failure_classify import RerunResult, rerun_ids_command
from sandbox_executor.entrypoint.uv_lock import frozen_env

from tests.executor_fixtures import PlanTipRepo, PlanTipRunFake, RepairTurnFake, SessionFake, _git_without_command_trace

FLOW_BRANCH = "flow-branch"
SOURCE_FILE = "src/rules.py"
BASE_SOURCE = "def accepts(rule):\n    return bool(rule)\n"
BASE_RULE = "return bool(rule)"
NARROWED_RULE = "return rule == 'strict'"
HELPER_FILE = "tests/helpers.py"
HELPER = "from src.rules import accepts\n\n\ndef accepted(rule):\n    return accepts(rule)\n"
HELPER_TEST = "tests/test_rules_via_helper.py"
HELPER_TEST_TEXT = (
    "from tests.helpers import accepted\n\n\ndef test_accepts_a_named_rule():\n    assert accepted('named')\n"
)
HELPER_CASE = f"{HELPER_TEST}::test_accepts_a_named_rule"
IMPORTER_FILE = "tests/test_rules_importer.py"
IMPORTER_TEST = (
    "import pytest\nfrom src.rules import accepts\n\n\n"
    "def test_accepts_a_named_rule():\n    assert accepts('named')\n\n\n"
    "def test_refuses_an_empty_rule():\n    assert not accepts('')\n"
)
ACCEPTS_CASE = f"{IMPORTER_FILE}::test_accepts_a_named_rule"
REFUSES_CASE = f"{IMPORTER_FILE}::test_refuses_an_empty_rule"
FIXTURE_FILE = "tests/conftest.py"
FIXTURES = (
    "import pytest\nfrom src.rules import accepts\n\n\n"
    "@pytest.fixture\ndef accepted_rule():\n    return accepts('named')\n\n\n"
    "@pytest.fixture\ndef plain_rule():\n    return 'plain'\n"
)
FIXTURE_USER = "tests/test_fixture_user.py"
FIXTURE_USER_TEXT = "def test_named_rule_is_accepted(accepted_rule):\n    assert accepted_rule\n"
FIXTURE_CASE = f"{FIXTURE_USER}::test_named_rule_is_accepted"
PLAIN_USER = "tests/test_plain_user.py"
PLAIN_USER_TEXT = "def test_plain_rule(plain_rule):\n    assert plain_rule\n"
PLAN_TIP_FILES = {
    SOURCE_FILE: BASE_SOURCE,
    HELPER_FILE: HELPER,
    HELPER_TEST: HELPER_TEST_TEXT,
    IMPORTER_FILE: IMPORTER_TEST,
    FIXTURE_FILE: FIXTURES,
    FIXTURE_USER: FIXTURE_USER_TEXT,
    PLAIN_USER: PLAIN_USER_TEXT,
}
PASSING_AT_PLAN_TIP = RerunResult(passed=True)
JUNIT_HEADER = '<?xml version="1.0" encoding="utf-8"?><testsuites><testsuite name="pytest">'
JUNIT_FOOTER = "</testsuite></testsuites>"
SKIPPED_ELEMENT = '<skipped message="skipped" />'
IMPORTER_CLASSNAME = "tests.test_rules_importer"
EMPTY_PYTEST_CONFIG = {"pytest.ini": ""}
WORKTREE_STATUS = ["status", "--porcelain", "--untracked-files=all"]


def _junit(*cases: tuple[str, str, bool]) -> str:
    body = "".join(
        f'<testcase classname="{classname}" name="{name}">{SKIPPED_ELEMENT if skipped else ""}</testcase>'
        for classname, name, skipped in cases
    )
    return f"{JUNIT_HEADER}{body}{JUNIT_FOOTER}"


class JunitSession:
    def __init__(self, results: Sequence[tuple[int, str, str | None]]) -> None:
        self.results = list(results)
        self.argument_lists: list[list[str]] = []
        self.working_directories: list[str] = []

    def __call__(
        self, argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
    ) -> subprocess.CompletedProcess[str]:
        self.argument_lists.append(argv)
        self.working_directories.append(cwd)
        returncode, stdout, report = self.results[min(len(self.argument_lists), len(self.results)) - 1]
        report_paths = [arg.removeprefix("--junitxml=") for arg in argv if arg.startswith("--junitxml=")]
        if report is not None and report_paths:
            Path(report_paths[0]).write_text(report, encoding="utf-8")
        return subprocess.CompletedProcess(argv, returncode, stdout, "")


class SessionCallingSnapshot:
    def __init__(self) -> None:
        self.received_ids: list[tuple[str, ...]] = []

    def snapshot(self, worktree: str, plan_tip: str, session: Callable[..., Any]) -> Callable[..., RerunResult]:
        def run(failing_ids: tuple[str, ...]) -> RerunResult:
            self.received_ids.append(failing_ids)
            result = session(rerun_ids_command(failing_ids), worktree, math.inf, {})
            return RerunResult(passed=result.returncode == 0, exit_code=result.returncode)

        return run


class FailingFileSession(SessionFake):
    def __init__(self, failing: Mapping[str, str]) -> None:
        super().__init__()
        self.failing = dict(failing)

    def __call__(
        self, argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
    ) -> subprocess.CompletedProcess[str]:
        result = super().__call__(argv, cwd, timeout, env)
        output = self.failing.get(argv[-1].split("::")[0])
        return result if output is None else subprocess.CompletedProcess(argv, 1, output, "")


def interpreter_session(
    argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
) -> subprocess.CompletedProcess[str]:
    # why: a temporary project has no uv project, so the rerun command runs on this interpreter instead.
    command = [sys.executable, *argv[argv.index("-m") :]]
    return subprocess.run(command, cwd=cwd, env=dict(env), capture_output=True, text=True, check=False)


@pytest.fixture
def plan_tip_run(monkeypatch: pytest.MonkeyPatch) -> PlanTipRunFake:
    fake = PlanTipRunFake(PASSING_AT_PLAN_TIP)
    monkeypatch.setattr(plan_tip_check, "BaseSnapshot", fake.snapshot)
    return fake


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plan_tip_run: PlanTipRunFake) -> PlanTipRepo:
    monkeypatch.setattr(self_check, "_entrypoint_git_runner", _git_without_command_trace)
    monkeypatch.setattr(base_tests, "run_in_process_group", SessionFake())
    return PlanTipRepo(tmp_path, PLAN_TIP_FILES, FLOW_BRANCH)


@pytest.fixture
def calling_snapshot(monkeypatch: pytest.MonkeyPatch) -> SessionCallingSnapshot:
    snapshot = SessionCallingSnapshot()
    monkeypatch.setattr(skipped_cases, "BaseSnapshot", snapshot.snapshot)
    return snapshot


def test_test_reaching_the_source_through_a_helper_is_run_and_its_case_listed(repo: PlanTipRepo) -> None:
    repo.replace(SOURCE_FILE, BASE_RULE, NARROWED_RULE)
    session = FailingFileSession({HELPER_TEST: f"FAILED {HELPER_CASE} - assert False\n"})

    report = base_tests.changed_base_verdicts(str(repo.root), repo.plan_tip, [SOURCE_FILE], repo.git, session)

    assert report.changed_test_cases == (HELPER_CASE,)
    assert rerun_ids_command((HELPER_TEST,)) in session.argument_lists
    assert [argv[-1] for argv in session.argument_lists[:3]] == [IMPORTER_FILE, FIXTURE_USER, HELPER_TEST]


def test_test_reaching_the_source_through_another_source_module_is_run(repo: PlanTipRepo) -> None:
    policy_test = "tests/test_policy.py"
    repo.write("src/policy.py", "from src.rules import accepts\n\n\ndef allowed(rule):\n    return accepts(rule)\n")
    repo.write(
        policy_test,
        "from src.policy import allowed\n\n\ndef test_allows_a_named_rule():\n    assert allowed('named')\n",
    )
    repo.commit_as_plan_tip()
    repo.replace(SOURCE_FILE, BASE_RULE, NARROWED_RULE)
    policy_case = f"{policy_test}::test_allows_a_named_rule"
    session = FailingFileSession({policy_test: f"FAILED {policy_case} - assert False\n"})

    report = base_tests.changed_base_verdicts(str(repo.root), repo.plan_tip, [SOURCE_FILE], repo.git, session)

    assert report.changed_test_cases == (policy_case,)


def test_reach_stops_after_the_source_hop_limit(repo: PlanTipRepo) -> None:
    repo.write("src/policy.py", "from src.rules import accepts\n\n\ndef allowed(rule):\n    return accepts(rule)\n")
    repo.write("src/gate.py", "from src.policy import allowed\n\n\ndef opened(rule):\n    return allowed(rule)\n")
    repo.write(
        "tests/test_policy.py", "from src.policy import allowed\n\n\ndef test_allows():\n    assert allowed('x')\n"
    )
    repo.write("tests/test_gate.py", "from src.gate import opened\n\n\ndef test_opens():\n    assert opened('x')\n")

    reached, past_limit = test_reach.import_graph(str(repo.root), math.inf, lambda: 0.0, None).reach([SOURCE_FILE])

    assert test_reach.SOURCE_HOP_LIMIT == 1
    assert "tests/test_policy.py" in reached
    assert "tests/test_gate.py" not in reached
    assert past_limit == ("tests/test_gate.py",)
    assert reached.index(IMPORTER_FILE) < reached.index("tests/test_policy.py")


def test_unparseable_helper_under_tests_is_an_unreadable_file(repo: PlanTipRepo) -> None:
    repo.write("tests/broken_helper.py", "def broken(:\n")

    graph = test_reach.import_graph(str(repo.root), math.inf, lambda: 0.0, None)

    assert "tests/broken_helper.py" in graph.unreadable


def test_stopped_reach_lists_a_read_test_importing_an_unread_helper(repo: PlanTipRepo) -> None:
    late_test = "tests/test_aa_late.py"
    repo.write(late_test, "from tests.zz_late_helper import accepted\n\n\ndef test_late():\n    assert accepted('x')\n")
    repo.write("tests/zz_late_helper.py", HELPER)
    readings = iter([*([0.0] * 7), 10.0])

    graph = test_reach.import_graph(str(repo.root), 5.0, partial(next, readings), None)

    assert graph.left_out == ()
    assert late_test in graph.stopped_importers
    assert PLAIN_USER not in graph.stopped_importers


def test_test_using_a_conftest_fixture_built_on_the_source_is_run_and_a_plain_fixture_user_is_not(
    repo: PlanTipRepo,
) -> None:
    repo.replace(SOURCE_FILE, BASE_RULE, NARROWED_RULE)
    session = FailingFileSession({FIXTURE_USER: f"FAILED {FIXTURE_CASE} - assert False\n"})

    report = base_tests.changed_base_verdicts(str(repo.root), repo.plan_tip, [SOURCE_FILE], repo.git, session)

    assert report.changed_test_cases == (FIXTURE_CASE,)
    assert [argv[-1] for argv in session.argument_lists].count(PLAIN_USER) == 0


def test_changed_conftest_reaches_only_tests_naming_its_changed_fixture(repo: PlanTipRepo) -> None:
    repo.replace(FIXTURE_FILE, "return accepts('named')", "return True")

    reached = test_reach.import_graph(str(repo.root), math.inf, lambda: 0.0, lambda path: FIXTURES).reach(
        [FIXTURE_FILE]
    )[0]

    assert reached == (FIXTURE_USER,)


@pytest.mark.parametrize(
    "edit", [("@pytest.fixture\ndef plain", "@pytest.fixture(autouse=True)\ndef plain"), ("import pytest\n", "")]
)
def test_changed_autouse_fixture_or_module_statement_reaches_every_test_below_the_conftest(
    repo: PlanTipRepo, edit: tuple[str, str]
) -> None:
    repo.replace(FIXTURE_FILE, *edit)

    reached = test_reach.import_graph(str(repo.root), math.inf, lambda: 0.0, lambda path: FIXTURES).reach(
        [FIXTURE_FILE]
    )[0]

    assert set(reached) == {HELPER_TEST, IMPORTER_FILE, FIXTURE_USER, PLAIN_USER}


def test_removed_autouse_reaches_every_test_below_the_conftest(repo: PlanTipRepo) -> None:
    plan_tip_fixtures = FIXTURES.replace("@pytest.fixture\ndef plain", "@pytest.fixture(autouse=True)\ndef plain")

    graph = test_reach.import_graph(str(repo.root), math.inf, lambda: 0.0, lambda path: plan_tip_fixtures)

    assert set(graph.reach([FIXTURE_FILE])[0]) == {HELPER_TEST, IMPORTER_FILE, FIXTURE_USER, PLAIN_USER}


def test_reach_stopped_by_the_budget_lists_every_unread_test_file(repo: PlanTipRepo) -> None:
    readings = iter([0.0, 0.0, 10.0])
    graph = test_reach.import_graph(str(repo.root), 5.0, partial(next, readings), None)

    assert graph.left_out == (FIXTURE_USER, PLAIN_USER, IMPORTER_FILE, HELPER_TEST)
    assert sorted(graph.imports) == [FIXTURE_FILE, HELPER_FILE]


def test_stopped_reach_and_an_unreadable_test_file_are_unrun_files(
    repo: PlanTipRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.write("tests/test_broken.py", "def test_broken(:\n")
    repo.replace(SOURCE_FILE, BASE_RULE, NARROWED_RULE)
    readings = iter([0.0, *([0.0] * 4), *([700.0] * 20)])
    monkeypatch.setattr(base_tests, "time", type("Clock", (), {"monotonic": staticmethod(partial(next, readings))}))

    report = base_tests.changed_base_verdicts(str(repo.root), repo.plan_tip, [SOURCE_FILE], repo.git, SessionFake())

    assert (("tests/test_broken.py", test_reach.UNREADABLE_FILE)) in report.unrun_test_files
    stopped = [path for path, reason in report.unrun_test_files if reason == test_reach.STOPPED_REACH]
    assert stopped == [PLAIN_USER, IMPORTER_FILE, HELPER_TEST]
    assert (FIXTURE_USER, base_tests.BUDGET_USED) in report.unrun_test_files


def test_case_that_passed_at_the_plan_tip_and_now_skips_is_a_changed_verdict(
    repo: PlanTipRepo, calling_snapshot: SessionCallingSnapshot
) -> None:
    head = _junit(
        (IMPORTER_CLASSNAME, "test_accepts_a_named_rule", True),
        (IMPORTER_CLASSNAME, "test_refuses_an_empty_rule", False),
    )
    plan_tip = _junit((IMPORTER_CLASSNAME, "test_accepts_a_named_rule", False))
    session = JunitSession([(0, "1 passed, 1 skipped in 0.01s\n", None), (0, "", head), (0, "", plan_tip)])

    report = base_tests.changed_base_verdicts(str(repo.root), repo.plan_tip, [SOURCE_FILE], repo.git, session)

    assert ((ACCEPTS_CASE, skipped_cases.CASE_NOW_SKIPS)) in report.changed_with_detail
    assert calling_snapshot.received_ids[0] == (ACCEPTS_CASE,)
    recording = session.argument_lists[1]
    assert recording[-1] == IMPORTER_FILE
    assert skipped_cases.SHOWN_SKIPS_FLAG in recording
    report_path = next(arg for arg in recording if arg.startswith("--junitxml=")).removeprefix("--junitxml=")
    assert not Path(report_path).exists()


def test_module_that_passed_at_the_plan_tip_and_now_skips_as_a_whole_is_a_changed_verdict(
    repo: PlanTipRepo, calling_snapshot: SessionCallingSnapshot
) -> None:
    head = _junit(("", IMPORTER_CLASSNAME, True))
    plan_tip = _junit((IMPORTER_CLASSNAME, "test_accepts_a_named_rule", False))
    session = JunitSession([(5, "1 skipped in 0.01s\n", None), (5, "", head), (0, "", plan_tip)])

    report = base_tests.changed_base_verdicts(str(repo.root), repo.plan_tip, [SOURCE_FILE], repo.git, session)

    assert ((IMPORTER_FILE, skipped_cases.MODULE_NOW_SKIPS)) in report.changed_with_detail
    assert calling_snapshot.received_ids[0] == (IMPORTER_FILE,)


def test_case_skipped_on_both_trees_is_not_listed(repo: PlanTipRepo, calling_snapshot: SessionCallingSnapshot) -> None:
    skipping = _junit((IMPORTER_CLASSNAME, "test_accepts_a_named_rule", True))
    session = JunitSession([(0, "1 skipped in 0.01s\n", None), (0, "", skipping), (0, "", skipping)])

    report = base_tests.changed_base_verdicts(str(repo.root), repo.plan_tip, [SOURCE_FILE], repo.git, session)

    assert report.changed_with_detail == ()
    assert report.uncomparable_test_cases == ()


def test_skip_with_no_head_report_is_an_uncompared_file(
    repo: PlanTipRepo, calling_snapshot: SessionCallingSnapshot
) -> None:
    session = JunitSession([(0, "1 skipped in 0.01s\n", None)])

    report = base_tests.changed_base_verdicts(str(repo.root), repo.plan_tip, [SOURCE_FILE], repo.git, session)

    assert ((IMPORTER_FILE, skipped_cases.SKIP_COMPARISON_NOT_POSSIBLE)) in report.uncomparable_test_cases
    assert calling_snapshot.received_ids == []


def test_skip_with_no_plan_tip_report_lists_each_skipped_case_as_uncompared(
    repo: PlanTipRepo, calling_snapshot: SessionCallingSnapshot
) -> None:
    head = _junit((IMPORTER_CLASSNAME, "test_accepts_a_named_rule", True))
    session = JunitSession([(0, "1 skipped in 0.01s\n", None), (0, "", head), (0, "", None)])

    report = base_tests.changed_base_verdicts(str(repo.root), repo.plan_tip, [SOURCE_FILE], repo.git, session)

    assert ((ACCEPTS_CASE, skipped_cases.SKIP_COMPARISON_NOT_POSSIBLE)) in report.uncomparable_test_cases


def test_skip_with_a_plan_tip_snapshot_that_did_not_run_lists_each_skipped_case_as_uncompared(
    repo: PlanTipRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(failure_classify, "_extract_snapshot", lambda worktree, commit, root: False)
    head = _junit((IMPORTER_CLASSNAME, "test_accepts_a_named_rule", True))
    session = JunitSession([(0, "1 skipped in 0.01s\n", None), (0, "", head)])

    report = base_tests.changed_base_verdicts(str(repo.root), repo.plan_tip, [SOURCE_FILE], repo.git, session)

    assert ((ACCEPTS_CASE, skipped_cases.SKIP_COMPARISON_NOT_POSSIBLE)) in report.uncomparable_test_cases
    assert report.changed_with_detail == ()


def test_skip_comparison_stopped_by_the_budget_is_an_uncompared_file(repo: PlanTipRepo) -> None:
    class SkipThenTimeout(JunitSession):
        def __call__(self, argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]) -> Any:
            if any(arg.startswith("--junitxml=") for arg in argv):
                raise subprocess.TimeoutExpired(argv, timeout)
            return super().__call__(argv, cwd, timeout, env)

    report = base_tests.changed_base_verdicts(
        str(repo.root), repo.plan_tip, [SOURCE_FILE], repo.git, SkipThenTimeout([(0, "1 skipped in 0.01s\n", None)])
    )

    assert ((IMPORTER_FILE, base_tests.STOPPED_BY_BUDGET)) in report.uncomparable_test_cases


def test_outcome_report_maps_class_cases_and_module_skips_back_to_run_path_ids(tmp_path: Path) -> None:
    report = tmp_path / "outcomes.xml"
    cases = [
        ("tests.test_rules", "test_ok", False),
        ("tests.test_rules.TestRules", "test_long[a-b]", True),
        ("", "tests.test_rules", True),
        ("other.test_x", "test_y", False),
    ]
    report.write_text(_junit(*cases), encoding="utf-8")

    outcomes = skipped_cases.recorded_outcomes(str(report), "apps/app/tests/test_rules.py")

    assert outcomes == {
        "apps/app/tests/test_rules.py::test_ok": skipped_cases.PASSED,
        "apps/app/tests/test_rules.py::TestRules::test_long[a-b]": skipped_cases.SKIPPED,
        "apps/app/tests/test_rules.py": skipped_cases.SKIPPED,
    }
    assert skipped_cases.recorded_outcomes(str(tmp_path / "absent.xml"), "tests/test_rules.py") == {}


def test_real_pytest_child_reports_a_runtime_skip_and_a_module_skip_through_the_outcome_session(
    tmp_path: Path,
) -> None:
    project = Path(os.path.realpath(tmp_path))
    (project / "pytest.ini").write_text("", encoding="utf-8")
    (project / "tests").mkdir()
    (project / "tests/test_runtime.py").write_text(
        "import pytest\n\n\ndef test_ok():\n    pass\n\n\ndef test_skip():\n    pytest.skip('now')\n", encoding="utf-8"
    )
    (project / "tests/test_module.py").write_text(
        "import pytest\n\nmissing = pytest.importorskip('no_such_module_here')\n\n\ndef test_x():\n    pass\n",
        encoding="utf-8",
    )

    with tempfile.TemporaryDirectory() as directory:
        report_path = os.path.join(directory, skipped_cases.JUNIT_REPORT_NAME)
        recording = skipped_cases.OutcomeRecordingSession(interpreter_session, report_path)
        for run_path in ("tests/test_runtime.py", "tests/test_module.py"):
            result = recording(rerun_ids_command((run_path,)), str(project), math.inf, frozen_env(cwd=str(project)))
            assert skipped_cases.reports_skips(result)
            outcomes = skipped_cases.recorded_outcomes(report_path, run_path)
            assert outcomes == (
                {"tests/test_runtime.py::test_ok": "passed", "tests/test_runtime.py::test_skip": "skipped"}
                if run_path.endswith("runtime.py")
                else {"tests/test_module.py": "skipped"}
            )


def _status_and_hashes(repo: PlanTipRepo) -> tuple[str, dict[str, str]]:
    files = (
        path for path in repo.root.rglob("*") if path.is_file() and ".git" not in path.relative_to(repo.root).parts
    )
    hashes = {str(path.relative_to(repo.root)): hashlib.sha256(path.read_bytes()).hexdigest() for path in files}
    return repo.git(WORKTREE_STATUS), hashes


def weakened_helper_repo(tmp_path: Path) -> PlanTipRepo:
    files = {
        **EMPTY_PYTEST_CONFIG,
        SOURCE_FILE: BASE_SOURCE,
        "tests/checks.py": "def check_accepted(value):\n    assert value\n",
        "tests/test_rules_checked.py": (
            "from src.rules import accepts\nfrom tests.checks import check_accepted\n\n\n"
            "def test_named_rule_is_accepted():\n    check_accepted(accepts('named'))\n"
        ),
    }
    root = Path(os.path.realpath(tmp_path))
    root.mkdir(exist_ok=True)
    repo = PlanTipRepo(root, files, FLOW_BRANCH)
    repo.replace(SOURCE_FILE, BASE_RULE, NARROWED_RULE)
    repo.replace("tests/checks.py", "assert value", "return value")
    return repo


WEAKENED_CHANGE_SET = [SOURCE_FILE, "tests/checks.py"]
CHECKED_CASE = "tests/test_rules_checked.py::test_named_rule_is_accepted"


def test_weakened_helper_runs_base_cases_with_plan_tip_helpers(tmp_path: Path) -> None:
    repo = weakened_helper_repo(tmp_path)

    report = base_tests.changed_base_verdicts(
        str(repo.root), repo.plan_tip, WEAKENED_CHANGE_SET, repo.git, interpreter_session
    )

    assert report.changed_test_cases == ()
    assert report.changed_with_detail == ((CHECKED_CASE, skipped_cases.FAILS_WITH_PLAN_TIP_HELPERS),)
    assert report.unrun_test_files == report.uncomparable_test_cases == ()


def timing_out_outside(worktree: str) -> Callable[..., subprocess.CompletedProcess[str]]:
    def session(argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]) -> subprocess.CompletedProcess[str]:
        if cwd != worktree:
            raise subprocess.TimeoutExpired(argv, timeout)
        return interpreter_session(argv, cwd, timeout, env)

    return session


@pytest.mark.parametrize("stopped_by_the_budget", [False, True])
def test_worktree_status_is_unchanged_after_a_helper_comparison(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stopped_by_the_budget: bool
) -> None:
    repo = weakened_helper_repo(tmp_path / "repo")
    temporary = tmp_path / "temporary"
    temporary.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temporary))
    before = _status_and_hashes(repo)
    session = timing_out_outside(str(repo.root)) if stopped_by_the_budget else interpreter_session

    report = base_tests.changed_base_verdicts(str(repo.root), repo.plan_tip, WEAKENED_CHANGE_SET, repo.git, session)

    assert _status_and_hashes(repo) == before
    assert list(temporary.iterdir()) == []
    stopped = ("tests/test_rules_checked.py", base_tests.STOPPED_BY_BUDGET) in report.uncomparable_test_cases
    assert stopped == stopped_by_the_budget


def test_helper_comparison_without_a_plan_tip_tree_is_an_uncompared_file(
    repo: PlanTipRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(skipped_cases, "_extract_snapshot", lambda worktree, commit, root: False)
    repo.replace(SOURCE_FILE, BASE_RULE, NARROWED_RULE)
    repo.replace(HELPER_FILE, "return accepts(rule)", "return True")

    report = base_tests.changed_base_verdicts(
        str(repo.root), repo.plan_tip, [SOURCE_FILE, HELPER_FILE], repo.git, SessionFake()
    )

    assert report.uncomparable_test_cases == ((HELPER_TEST, skipped_cases.HELPER_COMPARISON_NOT_POSSIBLE),)


def test_helper_change_with_no_source_change_runs_nothing(repo: PlanTipRepo) -> None:
    repo.replace(HELPER_FILE, "return accepts(rule)", "return True")

    assert base_tests.changed_source_and_tests(str(repo.root), [HELPER_FILE], repo.plan_tip, repo.git) == (
        base_tests.ChangeSelection()
    )


@pytest.mark.parametrize(
    ("rule_file", "content", "narrowed"),
    [
        ("scripts/check_rule", '#!/bin/sh\ntest -n "$1"\n', '#!/bin/sh\ntest "$1" = strict\n'),
        ("config/rules.toml", "strict = false\n", "strict = true\n"),
    ],
)
def test_extensionless_script_and_toml_rule_narrowed_list_the_case_of_the_test_naming_them(
    repo: PlanTipRepo, rule_file: str, content: str, narrowed: str
) -> None:
    rule_test = "tests/test_rule_file.py"
    rule_case = f"{rule_test}::test_rule_file_is_strict_enough"
    repo.write(rule_file, content)
    repo.write(
        rule_test,
        f"RULE = '{os.path.basename(rule_file)}'\n\n\ndef test_rule_file_is_strict_enough():\n    assert RULE\n",
    )
    repo.commit_as_plan_tip()
    repo.write(rule_file, narrowed)
    session = SessionFake(1, f"FAILED {rule_case} - AssertionError\n")

    report = base_tests.changed_base_verdicts(str(repo.root), repo.plan_tip, [rule_file], repo.git, session)

    assert report.changed_test_cases == (rule_case,)
    assert session.argument_lists[0] == rerun_ids_command((rule_test,))


def test_deleted_extensionless_script_is_a_rule_file_from_its_plan_tip_shebang(repo: PlanTipRepo) -> None:
    repo.write("scripts/check_rule", "#!/bin/sh\n")
    repo.commit_as_plan_tip()
    (repo.root / "scripts/check_rule").unlink()

    selection = base_tests.changed_source_and_tests(str(repo.root), ["scripts/check_rule"], repo.plan_tip, repo.git)

    assert selection.named_sources == ("scripts/check_rule",)


def test_new_test_importing_a_changed_helper_is_not_compared_with_plan_tip_helpers(repo: PlanTipRepo) -> None:
    new_test = "tests/test_rules_via_helper_new.py"
    repo.replace(SOURCE_FILE, BASE_RULE, NARROWED_RULE)
    repo.replace(HELPER_FILE, "return accepts(rule)", "return True")
    repo.write(new_test, HELPER_TEST_TEXT)
    change_set = [SOURCE_FILE, HELPER_FILE, new_test]
    selection = base_tests.changed_source_and_tests(str(repo.root), change_set, repo.plan_tip, repo.git)
    graph = test_reach.import_graph(str(repo.root), math.inf, lambda: 0.0, None)

    discovery = base_tests.with_helper_tests(base_tests.SelectedTests(), selection, graph, repo.plan_tip, repo.git)

    assert discovery.helper_reached == (HELPER_TEST,)


def test_extensionless_file_without_a_shebang_is_not_a_rule_file(repo: PlanTipRepo) -> None:
    repo.write("docs/NOTICE", "plain text\n")
    repo.write("scripts/run_checks", "#!/usr/bin/env python3\n")

    assert not test_reach.is_rule_file(str(repo.root), "docs/NOTICE")
    assert test_reach.is_rule_file(str(repo.root), "scripts/run_checks")


def test_now_skipping_case_is_a_changed_verdict_hit_and_the_result_keys_are_unchanged(
    repo: PlanTipRepo, monkeypatch: pytest.MonkeyPatch, calling_snapshot: SessionCallingSnapshot
) -> None:
    head = _junit((IMPORTER_CLASSNAME, "test_accepts_a_named_rule", True))
    plan_tip = _junit((IMPORTER_CLASSNAME, "test_accepts_a_named_rule", False))
    results = [(0, "1 skipped in 0.01s\n", None), (0, "", head), (0, "", plan_tip)]
    monkeypatch.setattr(base_tests, "run_in_process_group", JunitSession(results * 2))
    monkeypatch.setattr(self_check, "run_agent_turn", RepairTurnFake())
    repo.replace(SOURCE_FILE, BASE_RULE, NARROWED_RULE)
    hits = self_check.collect_findings(repo.execution()).hits

    fields = self_check.run_self_check(repo.execution())

    expected_hit = (self_check.CHANGED_VERDICT_CHECK, ACCEPTS_CASE, skipped_cases.CASE_NOW_SKIPS)
    assert expected_hit in [(hit.check, hit.location, hit.detail) for hit in hits]
    assert list(fields) == [
        self_check.HITS_FOUND_FIELD,
        self_check.HITS_REMAINING_FIELD,
        self_check.SECONDS_FIELD,
        self_check.ERRORS_FIELD,
    ]
    assert "now skips" in self_check.REPAIR_PROMPT


def test_passing_case_that_now_ends_in_runtime_xfail_is_listed(tmp_path: Path) -> None:
    files = {
        **EMPTY_PYTEST_CONFIG,
        SOURCE_FILE: f"{BASE_SOURCE}\n\nSTRICT = False\n",
        "tests/test_runtime_xfail.py": (
            "import pytest\nfrom src import rules\n\n\n"
            "def test_accepts_named():\n"
            "    if rules.STRICT:\n"
            "        pytest.xfail('strict mode')\n"
            "    assert rules.accepts('named')\n"
        ),
    }
    repo = PlanTipRepo(Path(os.path.realpath(tmp_path)), files, FLOW_BRANCH)
    repo.replace(SOURCE_FILE, "STRICT = False", "STRICT = True")

    report = base_tests.changed_base_verdicts(
        str(repo.root), repo.plan_tip, [SOURCE_FILE], repo.git, interpreter_session
    )

    case = "tests/test_runtime_xfail.py::test_accepts_named"
    assert report.changed_with_detail == ((case, skipped_cases.CASE_NOW_SKIPS),)


def test_collection_failure_on_both_trees_is_reported_as_uncomparable(
    repo: PlanTipRepo, plan_tip_run: PlanTipRunFake
) -> None:
    plan_tip_run.result = RerunResult(passed=False, exit_code=2)
    repo.replace(SOURCE_FILE, BASE_RULE, NARROWED_RULE)
    session = FailingFileSession({IMPORTER_FILE: f"ERROR {IMPORTER_FILE} - ImportError: broken\n"})

    report = base_tests.changed_base_verdicts(str(repo.root), repo.plan_tip, [SOURCE_FILE], repo.git, session)

    assert (IMPORTER_FILE, base_tests.COLLECTION_ERROR_ON_BOTH_TREES) in report.uncomparable_test_cases


def test_unreached_changed_rule_file_is_reported(repo: PlanTipRepo) -> None:
    rule_file = "config/orphan.toml"
    repo.write(rule_file, "strict = false\n")
    repo.commit_as_plan_tip()
    repo.write(rule_file, "strict = true\n")

    report = base_tests.changed_base_verdicts(str(repo.root), repo.plan_tip, [rule_file], repo.git, SessionFake())

    assert (rule_file, test_reach.UNREACHED_RULE_FILE) in report.unrun_test_files


def test_no_op_repair_turn_skips_the_second_pass(repo: PlanTipRepo, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0
    real_collect = self_check.collect_findings

    def counting_collect(*args: Any, **kwargs: Any) -> self_check.SelfCheckFindings:
        nonlocal calls
        calls += 1
        return real_collect(*args, **kwargs)

    turn = RepairTurnFake()
    monkeypatch.setattr(self_check, "run_agent_turn", turn)
    monkeypatch.setattr(self_check, "collect_findings", counting_collect)
    repo.append(SOURCE_FILE, "LIMIT = 3\n")

    fields = self_check.run_self_check(repo.execution(goal="Add `test_refuses_a_blank_rule`."))

    assert len(turn.prompts) == 1
    assert calls == 1
    assert (fields[self_check.HITS_FOUND_FIELD], fields[self_check.HITS_REMAINING_FIELD]) == (1, 1)


def test_adding_one_constant_to_a_widely_imported_module_starts_zero_repair_turns(
    repo: PlanTipRepo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    importers = tuple(
        f"tests/test_importer_{number:03d}.py" for number in range(base_tests.DEFAULT_IMPACTED_TEST_CAP + 3)
    )
    graph = SimpleNamespace(reach=lambda changed: (importers, ()), left_out=(), unreadable=(), stopped_importers=())
    turn = RepairTurnFake()
    monkeypatch.setattr(self_check, "run_agent_turn", turn)
    monkeypatch.setattr(base_tests, "import_graph", lambda worktree, deadline, clock, plan_tip_text: graph)
    monkeypatch.setattr(
        base_tests,
        "run_in_process_group",
        lambda argv, cwd, timeout, env: subprocess.CompletedProcess(argv, 0, "", ""),
    )
    repo.append(SOURCE_FILE, "NEW_CONSTANT = 1\n")

    fields = self_check.run_self_check(repo.execution())

    assert turn.prompts == []
    assert (fields[self_check.HITS_FOUND_FIELD], fields[self_check.HITS_REMAINING_FIELD]) == (0, 0)
    assert fields[self_check.ERRORS_FIELD] == 0
    out = capsys.readouterr().out
    assert "Self-check: 0 hit(s) found, 0 remaining" in out
    assert base_tests.OVER_DISCOVERY_LIMIT in out
