from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Mapping
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint.executor import outcome as executor_outcome
from sandbox_executor.entrypoint.executor import self_check
from sandbox_executor.entrypoint.executor import self_check_base_tests as base_tests
from sandbox_executor.entrypoint.executor import self_check_plan_tip as plan_tip_check
from sandbox_executor.entrypoint.executor import self_check_skipped_cases as skipped_cases
from sandbox_executor.entrypoint.executor.self_check_test_runs import (
    SELF_CHECK_BASE_TEST_SOURCE,
    TimedBaseTestSession,
    measured_and_self_check_fields,
)
from sandbox_executor.entrypoint.test_failure_classify import rerun_ids_command
from sandbox_executor.entrypoint.test_run_entries import run_entry
from sandbox_executor.resolver_result import TEST_RUN_ENTRY_SOURCES, TEST_RUNS_KEY

from tests.executor_fixtures import PlanTipRepo, RepairTurnFake, SessionFake, _git_without_command_trace
from tests.test_executor_self_check_verdict_misses import (
    WEAKENED_CHANGE_SET,
    interpreter_session,
    timing_out_outside,
    weakened_helper_repo,
)

SOURCE_FILE = "src/rules.py"
IMPORTER_FILE = "tests/test_rules_importer.py"
FLOW_BRANCH = "flow-branch"
BASE_SOURCE = "def accepts(rule):\n    return bool(rule)\n"
IMPORTER_TEST = "from src.rules import accepts\n\n\ndef test_accepts_a_named_rule():\n    assert accepts('named')\n"
BASE_RULE = "return bool(rule)"
CHANGED_RULE = "return rule == 'strict'"
PLAN_TIP_FILES = {SOURCE_FILE: BASE_SOURCE, IMPORTER_FILE: IMPORTER_TEST}
CUT_CASE = f"{IMPORTER_FILE}::test_rule_case[a - b]"
CUT_FAILED = f"FAILED {CUT_CASE} - AssertionError: assert False\n"
COLLECTED_CUT_CASE = f"{CUT_CASE}\n{IMPORTER_FILE}::test_rule_case[c]\n\n2 tests collected in 0.01s\n"
PASSED_AT_PLAN_TIP = "1 passed in 0.01s\n"
SELF_CHECK_FIELDS = ["self_check_hits_found", "self_check_hits_remaining", "self_check_seconds", "self_check_errors"]
BASE_TEST_RUN_LINE_PREFIX = "Test run: source self_check_base_test, test_mode=targeted, test_seconds="
ABSENT_TEST_GOAL = "Add `test_refuses_a_blank_rule`."
PASSING = subprocess.CompletedProcess(["pytest"], 0, PASSED_AT_PLAN_TIP, "")
ARGUMENTS = (["pytest", IMPORTER_FILE], "/worktree", 30.0, {})


class _SteppingClock:
    def __init__(self, *readings: float) -> None:
        self.monotonic = partial(list(readings).pop, 0)


class _ScriptedInnerSession:
    def __init__(self, outcome: subprocess.CompletedProcess[str] | Exception) -> None:
        self.outcome = outcome
        self.calls = 0

    def __call__(
        self, argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
    ) -> subprocess.CompletedProcess[str]:
        self.calls += 1
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> PlanTipRepo:
    monkeypatch.setattr(self_check, "_entrypoint_git_runner", _git_without_command_trace)
    monkeypatch.setattr(base_tests, "run_in_process_group", SessionFake())
    return PlanTipRepo(tmp_path, PLAN_TIP_FILES, FLOW_BRANCH)


def _base_test_run_lines(out: str) -> list[str]:
    return [line for line in out.splitlines() if line.startswith(BASE_TEST_RUN_LINE_PREFIX)]


def _assert_targeted_base_test_entries(entries: list[dict[str, Any]], count: int) -> None:
    base_test_entries = [entry for entry in entries if entry["source"] == SELF_CHECK_BASE_TEST_SOURCE]
    assert len(base_test_entries) == count
    assert all(entry["test_mode"] == "targeted" for entry in base_test_entries)
    assert all(isinstance(entry["test_seconds"], float) for entry in base_test_entries)


def test_the_new_source_is_on_the_closed_list() -> None:
    assert SELF_CHECK_BASE_TEST_SOURCE in TEST_RUN_ENTRY_SOURCES


def test_a_finished_process_records_its_seconds_and_returns_the_inner_result() -> None:
    runs: list[dict[str, Any]] = []
    session = TimedBaseTestSession(_ScriptedInnerSession(PASSING), _SteppingClock(10.0, 12.25).monotonic, runs)

    assert session(*ARGUMENTS) is PASSING
    assert runs == [{"source": SELF_CHECK_BASE_TEST_SOURCE, "test_mode": "targeted", "test_seconds": 2.25}]


def test_a_process_stopped_by_a_timeout_records_its_seconds_and_raises_the_same_timeout() -> None:
    timeout = subprocess.TimeoutExpired(["pytest"], 4.0)
    runs: list[dict[str, Any]] = []
    session = TimedBaseTestSession(_ScriptedInnerSession(timeout), _SteppingClock(1.0, 5.5).monotonic, runs)

    with pytest.raises(subprocess.TimeoutExpired) as raised:
        session(*ARGUMENTS)

    assert raised.value is timeout
    assert runs == [run_entry(SELF_CHECK_BASE_TEST_SOURCE, "targeted", 4.5)]


def test_a_runner_that_cannot_start_records_nothing() -> None:
    runs: list[dict[str, Any]] = []
    session = TimedBaseTestSession(_ScriptedInnerSession(OSError("no runner")), _SteppingClock(1.0).monotonic, runs)

    with pytest.raises(OSError, match="no runner"):
        session(*ARGUMENTS)

    assert runs == []


def test_a_budget_refusal_starts_no_process_and_records_nothing() -> None:
    inner = _ScriptedInnerSession(PASSING)
    runs: list[dict[str, Any]] = []
    timed = TimedBaseTestSession(inner, _SteppingClock().monotonic, runs)
    comparison = plan_tip_check.PlanTipComparison("/worktree", "a" * 40, timed, deadline=1.0, clock=lambda: 2.0)

    with pytest.raises(subprocess.TimeoutExpired):
        comparison.budgeted_session(*ARGUMENTS)

    assert (inner.calls, runs) == (0, [])


def test_each_process_of_the_base_test_check_records_one_entry_including_the_plan_tip_run(repo: PlanTipRepo) -> None:
    repo.replace(SOURCE_FILE, BASE_RULE, CHANGED_RULE)
    inner = SessionFake(results=[(1, CUT_FAILED), (0, COLLECTED_CUT_CASE), (1, CUT_FAILED), (0, PASSED_AT_PLAN_TIP)])
    runs: list[dict[str, Any]] = []
    timed = TimedBaseTestSession(inner, _SteppingClock(*range(8)).monotonic, runs)

    report = base_tests.changed_base_verdicts(str(repo.root), repo.plan_tip, [SOURCE_FILE], repo.git, timed)

    assert report == base_tests.BaseVerdictReport(changed_test_cases=(CUT_CASE,))
    assert inner.argument_lists == [
        rerun_ids_command((IMPORTER_FILE,)),
        [*rerun_ids_command(()), plan_tip_check.COLLECT_ONLY_FLAG, IMPORTER_FILE],
        rerun_ids_command((CUT_CASE,)),
        rerun_ids_command((CUT_CASE,)),
    ]
    assert inner.working_directories[:3] == [str(repo.root)] * 3
    assert inner.working_directories[3] != str(repo.root)
    assert runs == [run_entry(SELF_CHECK_BASE_TEST_SOURCE, "targeted", 1.0)] * 4


def test_both_self_check_passes_keep_one_list_and_print_each_entry_once(
    repo: PlanTipRepo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo.replace(SOURCE_FILE, BASE_RULE, CHANGED_RULE)
    turn = RepairTurnFake(lambda: repo.append(SOURCE_FILE, "LIMIT = 3\n"))
    monkeypatch.setattr(self_check, "run_agent_turn", turn)

    fields = self_check.run_self_check(repo.execution(goal=ABSENT_TEST_GOAL), record_base_test_runs=True)

    assert len(turn.prompts) == 1
    assert list(fields) == [*SELF_CHECK_FIELDS, TEST_RUNS_KEY]
    _assert_targeted_base_test_entries(fields[TEST_RUNS_KEY], 2)
    printed = _base_test_run_lines(capsys.readouterr().out)
    assert printed == [f"{BASE_TEST_RUN_LINE_PREFIX}{entry['test_seconds']:.3f}" for entry in fields[TEST_RUNS_KEY]]


def _raising_parse(*arguments: Any) -> tuple[str, ...]:
    raise ValueError("unreadable pytest output")


def test_an_entry_recorded_before_a_step_raises_is_kept(
    repo: PlanTipRepo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo.replace(SOURCE_FILE, BASE_RULE, CHANGED_RULE)
    monkeypatch.setattr(base_tests, "run_in_process_group", SessionFake(1, CUT_FAILED))
    monkeypatch.setattr(base_tests, "failing_run_ids", _raising_parse)

    fields = self_check.run_self_check(repo.execution(), record_base_test_runs=True)

    assert fields[self_check.ERRORS_FIELD] == 1
    _assert_targeted_base_test_entries(fields[TEST_RUNS_KEY], 1)
    assert "ValueError: unreadable pytest output" in capsys.readouterr().err


def test_a_self_check_that_starts_no_process_keeps_its_four_fields_and_prints_no_run_line(
    repo: PlanTipRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    repo.write("docs/notes.txt", "a note\n")

    fields = self_check.run_self_check(repo.execution(), record_base_test_runs=True)

    assert list(fields) == SELF_CHECK_FIELDS
    assert _base_test_run_lines(capsys.readouterr().out) == []


PRECHECK_ENTRY = run_entry("impacted_precheck", "targeted", 1.25)
BASE_TEST_ENTRY = run_entry(SELF_CHECK_BASE_TEST_SOURCE, "targeted", 0.5)


def test_merge_keeps_the_measured_fields_and_concatenates_measured_entries_first() -> None:
    measured = {"test_mode": "full", "test_seconds": 9.0, "test_run_error": "boom", TEST_RUNS_KEY: [PRECHECK_ENTRY]}
    self_check_fields = {"self_check_errors": 0, "test_mode": "targeted", TEST_RUNS_KEY: [BASE_TEST_ENTRY]}

    merged = measured_and_self_check_fields(measured, self_check_fields)

    assert merged == {
        "test_mode": "full",
        "test_seconds": 9.0,
        "test_run_error": "boom",
        TEST_RUNS_KEY: [PRECHECK_ENTRY, BASE_TEST_ENTRY],
        "self_check_errors": 0,
    }


@pytest.mark.parametrize(
    ("measured", "self_check_fields", "expected_keys"),
    [
        ({"test_mode": "full"}, {"self_check_errors": 0}, ["test_mode", "self_check_errors"]),
        ({"test_mode": "full"}, {TEST_RUNS_KEY: [BASE_TEST_ENTRY]}, ["test_mode", TEST_RUNS_KEY]),
        ({TEST_RUNS_KEY: [PRECHECK_ENTRY], "tests_passed": 1}, {}, [TEST_RUNS_KEY, "tests_passed"]),
    ],
    ids=["no-entries", "base-test-only", "measured-only"],
)
def test_merge_adds_the_entries_key_only_when_a_side_has_entries(
    measured: dict[str, Any], self_check_fields: dict[str, Any], expected_keys: list[str]
) -> None:
    assert list(measured_and_self_check_fields(measured, self_check_fields)) == expected_keys


class _StageTimerStub:
    def elapsed(self) -> float:
        return 3.0

    def ledger_fields(self) -> dict[str, Any]:
        return {}


def _work_checked_summary_row(
    repo: PlanTipRepo, monkeypatch: pytest.MonkeyPatch, measured: Callable[..., dict[str, Any]]
) -> dict[str, Any]:
    monkeypatch.setattr(executor_outcome.seams, "measure_run_tests", measured)
    monkeypatch.setattr(executor_outcome, "finalise_execution_notes", lambda notes_path, report: True)
    monkeypatch.setattr(executor_outcome, "_probe_git_repo", lambda repo_dir: (True, ""))
    monkeypatch.setattr(executor_outcome, "_entrypoint_git_runner", _git_without_command_trace)
    monkeypatch.setattr(executor_outcome.WorkChecker, "_converge_markdown", lambda checker: None)
    run = repo.execution()
    vars(run).update(
        plan_branch=FLOW_BRANCH,
        failure_reason="",
        summary="",
        notes_path="",
        notes_report=None,
        _stage_timer=None,
        agent_output_text="",
        agent_output_bytes=0,
    )
    executor_outcome.WorkChecker(run).check_work()
    vars(run).update(
        exec_id="E-1",
        runner=SimpleNamespace(get_version=lambda: "1.0.0"),
        timestamp_str="2026-01-01T00:00:00Z",
        agent_output_truncated=False,
        notes_rel="",
        stage_timer=_StageTimerStub(),
        salvaged_head="",
    )
    return executor_outcome.OutcomeRecorder(run)._summary_row()


@pytest.mark.parametrize(
    ("test_mode", "test_seconds", "measured_entry"),
    [("full", 42.0, PRECHECK_ENTRY), ("targeted", 6.5, run_entry("selection_rerun", "targeted", 2.0))],
    ids=["full", "targeted"],
)
def test_full_and_targeted_executions_leave_a_row_with_base_test_mode_and_seconds(
    repo: PlanTipRepo,
    monkeypatch: pytest.MonkeyPatch,
    test_mode: str,
    test_seconds: float,
    measured_entry: dict[str, Any],
) -> None:
    repo.replace(SOURCE_FILE, BASE_RULE, CHANGED_RULE)
    measured = {"test_pass_rate": 1.0, "test_mode": test_mode, "test_seconds": test_seconds}

    row = _work_checked_summary_row(repo, monkeypatch, lambda run, fixer: {**measured, TEST_RUNS_KEY: [measured_entry]})

    assert {name: row[name] for name in measured} == measured
    assert row[TEST_RUNS_KEY][0] == measured_entry
    _assert_targeted_base_test_entries(row[TEST_RUNS_KEY], 1)
    assert [entry["source"] for entry in row[TEST_RUNS_KEY]] == [measured_entry["source"], SELF_CHECK_BASE_TEST_SOURCE]


SKIPPING_FILES = {
    "pytest.ini": "",
    SOURCE_FILE: f"{BASE_SOURCE}\n\nSTRICT = False\n",
    "tests/test_rules_gate.py": (
        "import pytest\nfrom src import rules\n\n\ndef test_named_rule_is_accepted():\n"
        "    if rules.STRICT:\n        pytest.skip('strict rules')\n    assert rules.accepts('named')\n"
    ),
}


def test_skip_comparison_records_one_entry_per_process_and_lists_the_case_that_now_skips(tmp_path: Path) -> None:
    repo = PlanTipRepo(Path(os.path.realpath(tmp_path)), SKIPPING_FILES, FLOW_BRANCH)
    repo.replace(SOURCE_FILE, "STRICT = False", "STRICT = True")
    runs: list[dict[str, Any]] = []
    timed = TimedBaseTestSession(interpreter_session, _SteppingClock(*range(8)).monotonic, runs)

    report = base_tests.changed_base_verdicts(str(repo.root), repo.plan_tip, [SOURCE_FILE], repo.git, timed)

    case = "tests/test_rules_gate.py::test_named_rule_is_accepted"
    assert report.changed_with_detail == ((case, skipped_cases.CASE_NOW_SKIPS),)
    assert runs == [run_entry(SELF_CHECK_BASE_TEST_SOURCE, "targeted", 1.0)] * 3


@pytest.mark.parametrize("stopped_by_the_budget", [False, True])
def test_plan_tip_helper_runs_record_one_entry_each_including_a_timed_out_run(
    tmp_path: Path, stopped_by_the_budget: bool
) -> None:
    repo = weakened_helper_repo(tmp_path)
    inner = timing_out_outside(str(repo.root)) if stopped_by_the_budget else interpreter_session
    runs: list[dict[str, Any]] = []
    timed = TimedBaseTestSession(inner, _SteppingClock(*range(8)).monotonic, runs)

    base_tests.changed_base_verdicts(str(repo.root), repo.plan_tip, WEAKENED_CHANGE_SET, repo.git, timed)

    process_count = 2 if stopped_by_the_budget else 3
    assert runs == [run_entry(SELF_CHECK_BASE_TEST_SOURCE, "targeted", 1.0)] * process_count
