from __future__ import annotations

import contextlib
import dataclasses
import functools
import json
import subprocess
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint import (
    conflict_resolver,
    conflict_resolver_verify,
    executor_targeted_run,
    executor_test_run,
    review_loop_prompt,
    review_loop_verify,
)
from sandbox_executor.entrypoint.conflict_resolver_verify import RESOLVED, TESTS_FAILED, Verdict, verify_resolution
from sandbox_executor.entrypoint.execution_args import TARGETED_EXECUTE_TESTS_FLAG, ExecutionArgs
from sandbox_executor.entrypoint.executor import seams as executor_seams
from sandbox_executor.entrypoint.executor.pre_push import PrePushPublisher
from sandbox_executor.entrypoint.executor_impacted_tests import FULL_SUITE_COMMAND
from sandbox_executor.entrypoint.executor_targeted_run import (
    TargetedSelectionInputs,
    execute_tests_are_targeted,
    measure_targeted_executor_tests,
)
from sandbox_executor.entrypoint.review_loop_args import TARGETED_REVIEW_TESTS_FLAG, build_parser
from sandbox_executor.entrypoint.suite_budget import suite_budget_fields
from sandbox_executor.entrypoint.targeted_test_mode import (
    NO_TARGETED_TESTS_REASON,
    NOT_MEASURED,
    TEST_MODE_FULL,
    TEST_MODE_TARGETED,
    TEST_MODES,
    ReviewTestRun,
    named_test_modules,
    plan_named_tests,
    run_targeted_selection,
    select_targeted_tests,
    targeted_impacted_command,
)
from sandbox_executor.entrypoint.test_failure_classify import RerunResult, ShortSummaryRunner
from sandbox_executor.entrypoint.test_failure_loop import LoopPorts, TestFailureLoop, measure_selection
from sandbox_executor.entrypoint.test_failure_record import STAGE_3
from sandbox_executor.entrypoint.test_measurement import (
    TEST_COMMAND,
    TIMEOUT_EXIT_CODE,
    TestMeasurement,
    measure_command,
    run_in_process_group,
)
from sandbox_executor.flow import dispatch as flow_dispatch
from sandbox_executor.flow import test_evidence
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review import local_tests
from sandbox_executor.flow.stages import codemod_executor
from sandbox_executor.flow.stages.codemod_ops_ast import _Codemod
from sandbox_executor.flow.stages.targeted_codemod import _codemod_measurement_args

_ROLES = ("intent-creator", "planner", "executor", "review-loop", "conflict-resolver")
_TARGETED_PREFIX = ["uv", "run", "pytest", "-m", "not integration_test and not stress"]


class _RecordingDispatcher:
    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str]]] = []

    def __call__(self, role: str, _agent: str, _model: str, positional_args: list[str], **_options: Any) -> int:
        self.calls.append((role, positional_args))
        return 0


def _dispatched_arguments(role: str, given: list[str], **switches: bool) -> list[str]:
    dispatcher = _RecordingDispatcher()
    context = FlowContext(token_reduce=False, agent="codex", model="m", dispatcher=dispatcher, **switches)
    flow_dispatch._dispatch_role(context, role, given)
    assert [call_role for call_role, _ in dispatcher.calls] == [role]
    return dispatcher.calls[0][1]


@pytest.mark.parametrize("role", _ROLES)
def test_dispatch_with_both_switches_off_passes_the_given_arguments(role: str) -> None:
    given = ["branch", "codex", "m"]

    assert _dispatched_arguments(role, given) == ["branch", "codex", "m"]
    assert given == ["branch", "codex", "m"]


@pytest.mark.parametrize(
    ("role", "expected_flags"),
    [
        ("executor", ["--targeted-execute-tests"]),
        ("review-loop", ["--targeted-review-tests"]),
        ("intent-creator", []),
        ("planner", ["--targeted-execute-tests"]),
        ("conflict-resolver", []),
    ],
)
def test_dispatch_forwards_each_switch_only_to_its_own_role(role: str, expected_flags: list[str]) -> None:
    given = ["branch", "codex", "m"]

    dispatched = _dispatched_arguments(role, given, targeted_execute_tests=True, targeted_review_tests=True)

    assert dispatched == ["branch", "codex", "m", *expected_flags]
    assert given == ["branch", "codex", "m"]


def test_executor_role_does_not_receive_the_review_switch_and_the_reverse() -> None:
    assert _dispatched_arguments("executor", ["b"], targeted_review_tests=True) == ["b"]
    assert _dispatched_arguments("review-loop", ["b"], targeted_execute_tests=True) == ["b"]


def test_role_parsers_accept_exactly_the_flag_text_the_dispatcher_emits() -> None:
    planner_flag, planner_switch = flow_dispatch._TARGETED_TEST_FLAGS["planner"]
    executor_flag, executor_switch = flow_dispatch._TARGETED_TEST_FLAGS["executor"]
    review_flag, review_switch = flow_dispatch._TARGETED_TEST_FLAGS["review-loop"]

    assert set(flow_dispatch._TARGETED_TEST_FLAGS) == {"planner", "executor", "review-loop"}
    assert (planner_flag, executor_flag, review_flag) == (
        TARGETED_EXECUTE_TESTS_FLAG,
        TARGETED_EXECUTE_TESTS_FLAG,
        TARGETED_REVIEW_TESTS_FLAG,
    )
    assert (planner_switch, executor_switch, review_switch) == (
        "targeted_execute_tests",
        "targeted_execute_tests",
        "targeted_review_tests",
    )
    assert ExecutionArgs.from_argv(["executor", "plan/_", "codex", "m", executor_flag]).targeted_execute_tests is True
    assert build_parser().parse_args(["target", "codex", "m", review_flag]).targeted_review_tests is True


def test_review_loop_container_receives_the_review_flag_from_the_host_dispatch() -> None:
    dispatched = _dispatched_arguments(
        "review-loop", ["42", "--agent", "codex", "--model", "m", "--resolve"], targeted_review_tests=True
    )

    parsed = build_parser().parse_args(dispatched)

    assert parsed.targeted_review_tests is True
    assert (parsed.target, parsed.agent, parsed.model, parsed.resolve) == ("42", "codex", "m", True)


def test_review_loop_parser_defaults_the_switch_to_off() -> None:
    assert build_parser().parse_args(["42", "codex", "m"]).targeted_review_tests is False


@pytest.mark.parametrize(
    "argv",
    [
        ["executor", "plan/_", "codex", "m", "--targeted-execute-tests"],
        ["executor", "plan/_", "--targeted-execute-tests", "codex", "m"],
        ["executor", "plan/_", "codex", "m", "partial/_", "--targeted-execute-tests"],
    ],
)
def test_executor_arguments_strip_the_exact_flag_before_positional_parsing(argv: list[str]) -> None:
    parsed = ExecutionArgs.from_argv(argv)

    assert parsed.targeted_execute_tests is True
    assert (parsed.plan_branch, parsed.agent_name, parsed.model_name) == ("plan/_", "codex", "m")
    assert parsed.partial_branch == ("partial/_" if "partial/_" in argv else None)


@pytest.mark.parametrize(
    ("arguments", "targeted"),
    [
        (SimpleNamespace(), False),
        (SimpleNamespace(targeted_execute_tests=False), False),
        (SimpleNamespace(targeted_execute_tests="yes"), False),
        (SimpleNamespace(targeted_execute_tests=1), False),
        (SimpleNamespace(targeted_execute_tests=True), True),
    ],
)
def test_only_an_exact_true_switch_makes_the_execute_tests_targeted(arguments: Any, targeted: bool) -> None:
    assert execute_tests_are_targeted(arguments) is targeted
    assert execute_tests_are_targeted(ExecutionArgs.from_argv(["executor", "plan/_", "codex", "m"])) is False


def test_executor_arguments_keep_every_other_token_positional() -> None:
    parsed = ExecutionArgs.from_argv(["executor", "plan/_", "codex", "m", "--targeted-execute-tests=1"])

    assert parsed.targeted_execute_tests is False
    assert parsed.partial_branch == "--targeted-execute-tests=1"
    assert ExecutionArgs.from_argv(["executor", "plan/_", "codex", "m"]).targeted_execute_tests is False


def _write(path: Path, content: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path) -> str:
    _write(tmp_path / "src" / "pkg" / "alpha.py", "VALUE = 1\n")
    _write(tmp_path / "src" / "pkg" / "lonely.py", "VALUE = 2\n")
    _write(tmp_path / "tests" / "test_alpha.py", "from pkg.alpha import VALUE\n")
    _write(tmp_path / "tests" / "test_beta.py", "def test_beta(): assert True\n")
    _write(tmp_path / "docs" / "guide.md", "# guide\n")
    return str(tmp_path)


class _FakeRunner:
    def __init__(self, stdout: str = "3 passed in 0.10s", returncode: int = 0) -> None:
        self.stdout = stdout
        self.returncode = returncode
        self.commands: list[list[str]] = []

    def __call__(self, argv: list[str], cwd: str, timeout: float) -> subprocess.CompletedProcess[str]:
        self.commands.append(argv)
        return subprocess.CompletedProcess(argv, self.returncode, stdout=self.stdout, stderr="")


def test_the_two_test_modes_are_a_closed_allow_list() -> None:
    assert TEST_MODES == (TEST_MODE_TARGETED, TEST_MODE_FULL) == ("targeted", "full")
    assert test_evidence._TEST_MODES == TEST_MODES
    assert TestMeasurement(1.0, 1, 0, 0, 0, None, "").mode == TEST_MODE_FULL


def test_the_moved_command_helpers_still_resolve_from_their_old_importers() -> None:
    assert review_loop_prompt.targeted_impacted_command is targeted_impacted_command
    assert review_loop_verify.targeted_impacted_command is targeted_impacted_command
    assert review_loop_prompt.UNIT_TEST_MARKER_SELECTION == ("-m", "not integration_test and not stress")


def test_selection_takes_the_tests_that_import_a_changed_module(repo: str) -> None:
    assert select_targeted_tests(repo, ["src/pkg/alpha.py"], []) == ["tests/test_alpha.py"]


def test_selection_includes_the_named_tests(repo: str) -> None:
    selected = select_targeted_tests(repo, ["src/pkg/alpha.py"], ["tests/test_beta.py"])

    assert selected == ["tests/test_alpha.py", "tests/test_beta.py"]


def test_selection_with_no_impacted_test_keeps_only_the_named_modules(repo: str) -> None:
    assert select_targeted_tests(repo, ["docs/guide.md"], ["./tests/test_beta.py"]) == ["tests/test_beta.py"]


def test_selection_over_the_cap_keeps_only_the_named_modules(repo: str) -> None:
    selected = select_targeted_tests(repo, ["src/pkg/alpha.py"], ["tests/test_beta.py"], cap=1)

    assert selected == ["tests/test_beta.py"]


@pytest.mark.parametrize("changed", [["docs/guide.md"], ["src/pkg/lonely.py"], []])
def test_selection_with_nothing_impacted_and_nothing_named_is_empty(repo: str, changed: list[str]) -> None:
    assert select_targeted_tests(repo, changed, []) == []
    assert select_targeted_tests(repo, changed, ["tests/test_missing.py", "docs/guide.md"]) == []


def test_named_modules_pass_an_allow_list(repo: str, tmp_path: Path) -> None:
    outside = tmp_path.parent / "test_outside.py"
    _write(tmp_path / "--rootdir=x" / "test_option.py")
    named = [
        "tests/test_beta.py",
        "tests/test_beta.py",
        "tests\\test_alpha.py",
        "../test_outside.py",
        f"tests/../../{outside.name}",
        str(tmp_path / "tests" / "test_alpha.py"),
        "--rootdir=x/test_option.py",
        "src/pkg/alpha.py",
        "tests/test_missing.py",
        "",
    ]

    assert named_test_modules(repo, named) == ["tests/test_alpha.py", "tests/test_beta.py"]
    assert select_targeted_tests(repo, [], named[3:7]) == []


def test_plan_named_tests_come_from_the_touch_set_and_backticked_paths(repo: str) -> None:
    plan = (
        "# Plan\n\n## Touch Set\n\n- `tests/test_alpha.py`\n- `src/pkg/alpha.py`\n\n## Steps\n\n"
        "Extend `tests/test_beta.py` and `tests/test_missing.py`; see `../test_outside.py`.\n"
    )

    assert plan_named_tests(repo, plan) == ["tests/test_alpha.py", "tests/test_beta.py"]


def test_a_selection_never_becomes_the_full_suite_command(repo: str) -> None:
    for changed, named in ((["src/pkg/alpha.py"], []), (["docs/guide.md"], ["tests/test_beta.py"])):
        command = targeted_impacted_command(select_targeted_tests(repo, changed, named))
        assert list(command[:5]) == _TARGETED_PREFIX
        assert command != FULL_SUITE_COMMAND
        assert "task" not in command


@pytest.mark.parametrize(
    ("stdout", "returncode", "rate"),
    [("3 passed in 0.10s", 0, 1.0), ("1 failed, 3 passed in 0.10s", 1, 0.75)],
)
def test_targeted_run_reports_its_mode_and_seconds(repo: str, stdout: str, returncode: int, rate: float) -> None:
    runner = _FakeRunner(stdout, returncode)

    measurement = run_targeted_selection(repo, ["tests/test_alpha.py", "tests/test_beta.py"], runner)

    assert runner.commands == [[*_TARGETED_PREFIX, "tests/test_alpha.py", "tests/test_beta.py"]]
    assert (measurement.rate, measurement.exit_code, measurement.run_error) == (rate, returncode, None)
    assert measurement.mode == TEST_MODE_TARGETED
    assert measurement.seconds is not None and measurement.seconds >= 0.0


def test_empty_selection_starts_no_process_and_is_not_measured(repo: str) -> None:
    runner = _FakeRunner()

    measurement = run_targeted_selection(repo, [], runner)

    assert runner.commands == []
    assert (measurement.rate, measurement.exit_code) == (None, 0)
    assert measurement.run_error == NO_TARGETED_TESTS_REASON == "no targeted tests selected; tests not measured"
    assert (measurement.mode, measurement.seconds) == (TEST_MODE_TARGETED, 0.0)


@pytest.mark.parametrize("stdout", ["no tests ran in 0.01s", "4 deselected in 0.02s"])
def test_a_run_that_collects_no_test_is_not_measured(repo: str, stdout: str) -> None:
    measurement = run_targeted_selection(repo, ["tests/test_beta.py"], _FakeRunner(stdout, 5))

    assert (measurement.rate, measurement.exit_code, measurement.run_error) == (None, 0, NO_TARGETED_TESTS_REASON)
    assert measurement.mode == TEST_MODE_TARGETED


def test_targeted_timeout_keeps_the_unmeasured_error_text(repo: str) -> None:
    def timing_out(argv: list[str], cwd: str, timeout: float) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(argv, timeout)

    measurement = run_targeted_selection(repo, ["tests/test_beta.py"], timing_out, timeout=7)

    assert (measurement.rate, measurement.exit_code) == (None, TIMEOUT_EXIT_CODE)
    assert measurement.run_error == "the test task timed out after 7 seconds"
    assert measurement.mode == TEST_MODE_TARGETED


class _RecordingSession:
    def __init__(self, stdout: str = "2 passed in 0.10s") -> None:
        self.stdout = stdout
        self.commands: list[list[str]] = []

    def __call__(
        self, argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
    ) -> subprocess.CompletedProcess[str]:
        self.commands.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=self.stdout, stderr="")


def test_measure_selection_without_the_keyword_issues_the_full_suite_command(repo: str) -> None:
    session = _RecordingSession()

    measurement, output = measure_selection(repo, ShortSummaryRunner(session))

    assert session.commands == [TEST_COMMAND] == [list(FULL_SUITE_COMMAND)]
    assert (measurement.mode, measurement.rate, output) == (TEST_MODE_FULL, 1.0, "2 passed in 0.10s")


def test_measure_selection_with_a_pair_issues_only_the_targeted_command(repo: str) -> None:
    session = _RecordingSession()

    measurement, output = measure_selection(
        repo, ShortSummaryRunner(session), targeted=(["src/pkg/alpha.py"], ["tests/test_beta.py"])
    )

    assert session.commands == [[*_TARGETED_PREFIX, "tests/test_alpha.py", "tests/test_beta.py"]]
    assert (measurement.mode, measurement.rate, output) == (TEST_MODE_TARGETED, 1.0, "2 passed in 0.10s")


def test_measure_selection_with_a_pair_that_selects_nothing_issues_no_command(repo: str) -> None:
    session = _RecordingSession()

    measurement, output = measure_selection(repo, ShortSummaryRunner(session), targeted=(["docs/guide.md"], ()))

    assert session.commands == []
    assert (measurement.rate, measurement.run_error, output) == (None, NO_TARGETED_TESTS_REASON, "")


def test_measure_command_runs_a_real_child_under_the_unchanged_environment(tmp_path: Path) -> None:
    command = [sys.executable, "-c", "print('1 failed, 3 passed in 0.10s'); raise SystemExit(1)"]

    measurement = measure_command(command, str(tmp_path), 60.0, run_in_process_group)

    assert (measurement.passed, measurement.failed, measurement.errored) == (3, 1, 0)
    assert (measurement.exit_code, measurement.mode) == (1, TEST_MODE_FULL)
    assert measurement.seconds is not None and measurement.seconds > 0.0


def test_review_test_run_sums_the_seconds_of_its_recorded_runs() -> None:
    run = ReviewTestRun(targeted=True, named_paths=("tests/test_beta.py",))
    assert (run.mode, run.seconds) == (None, None)

    run.record(TEST_MODE_TARGETED, 1.5)
    run.record(TEST_MODE_TARGETED, None)
    run.record(TEST_MODE_TARGETED, 2.0)

    assert (run.mode, run.seconds) == (TEST_MODE_TARGETED, 3.5)


_ALPHA_PLAN = "# Plan\n\n## Touch Set\n\n- `src/pkg/alpha.py`\n\n## Steps\n\nExtend `tests/test_beta.py`.\n"
_DOCS_PLAN = "# Plan\n\n## Touch Set\n\n- `docs/guide.md`\n"
_ALPHA_AND_BETA = [*_TARGETED_PREFIX, "tests/test_alpha.py", "tests/test_beta.py"]
_FAILING_OUTPUT = (
    "E   assert 1 == 2\nFAILED tests/test_alpha.py::test_value - assert 1 == 2\n1 failed, 2 passed in 0.1s"
)
_FAILURE_KEYS = {
    "test_failure_classification",
    "test_failure_status",
    "test_failure_blocked_reason",
    "test_failure_rows",
    "test_fix_tier",
    "test_pre_existing_failures",
}


class _ScriptedSession:
    def __init__(self, *runs: tuple[str, int]) -> None:
        self._runs = list(runs)
        self.commands: list[list[str]] = []
        self.merge_base_reads: list[tuple[str, str]] = []

    def __call__(
        self, argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
    ) -> subprocess.CompletedProcess[str]:
        self.commands.append(argv)
        stdout, returncode = self._runs.pop(0)
        return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr="")


_CLEAN_REPOSITORY = SimpleNamespace(
    run=lambda args, check=False: subprocess.CompletedProcess(args, 0, stdout="", stderr="")
)


def _fixing_loop(_workspace: str, _repo: Any, run_selection: Any = None, **_options: Any) -> TestFailureLoop:
    still_failing = RerunResult(passed=False, failing_ids=("tests/test_alpha.py::test_value",), exit_code=1)
    ports = LoopPorts(
        run_selection=run_selection,
        rerun_ids=lambda _ids, _env: still_failing,
        base_rerun=lambda _ids: RerunResult(passed=True),
        record=lambda _evidence: None,
        stage=STAGE_3,
        fix_turn=lambda _request: True,
        ladder=("small", "large"),
        start_tier="small",
    )
    return TestFailureLoop(ports)


def _targeted_fields(repo: str, plan_content: str, status: str = "success", target_ref: str = "main") -> dict[str, Any]:
    inputs = TargetedSelectionInputs(plan_content, target_ref)
    return measure_targeted_executor_tests(repo, _CLEAN_REPOSITORY, status, inputs=inputs)


@pytest.fixture
def scripted_execute_runs(monkeypatch: pytest.MonkeyPatch) -> Any:
    def install(*runs: tuple[str, int], changed: frozenset[str] | None = None) -> _ScriptedSession:
        session = _ScriptedSession(*runs)

        def changed_paths(workspace: str, target_ref: str) -> frozenset[str] | None:
            session.merge_base_reads.append((workspace, target_ref))
            return changed

        monkeypatch.setattr(executor_targeted_run, "ShortSummaryRunner", lambda: ShortSummaryRunner(session))
        monkeypatch.setattr(executor_targeted_run, "default_failure_loop", _fixing_loop)
        monkeypatch.setattr(executor_targeted_run, "changed_paths_since_merge_base", changed_paths)
        return session

    return install


def test_targeted_execute_measurement_runs_the_selection_once_and_no_full_suite(
    repo: str, scripted_execute_runs: Any
) -> None:
    session = scripted_execute_runs(("3 passed in 0.1s", 0))

    fields = _targeted_fields(repo, _ALPHA_PLAN)

    assert session.commands == [_ALPHA_AND_BETA]
    assert (fields["test_pass_rate"], fields["test_exit_code"], fields["test_mode"]) == (1.0, 0, "targeted")
    assert fields["test_seconds"] >= 0.0
    assert not _FAILURE_KEYS & set(fields)
    assert not set(suite_budget_fields(1.0, 1.0, 0.5)) & set(fields)


def test_targeted_execute_failure_reruns_only_the_selection_and_reports_the_full_run_keys(
    repo: str, scripted_execute_runs: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = scripted_execute_runs((_FAILING_OUTPUT, 1), (_FAILING_OUTPUT, 1), ("3 passed in 0.1s", 0))

    fields = _targeted_fields(repo, _ALPHA_PLAN)

    assert session.commands == [_ALPHA_AND_BETA] * 3
    assert (fields["test_pass_rate"], fields["test_mode"]) == (1.0, "targeted")
    assert (fields["test_failure_classification"], fields["test_failure_status"]) == ("introduced", "passed")
    full_session = _ScriptedSession((_FAILING_OUTPUT, 1), (_FAILING_OUTPUT, 1), ("3 passed in 0.1s", 0))
    full_run = functools.partial(measure_selection, repo, ShortSummaryRunner(full_session))
    monkeypatch.setattr(executor_test_run, "peak_memory_fraction", lambda: None)
    monkeypatch.setattr(executor_test_run, "run_test_task", lambda _workspace, runner=None: full_run()[0])
    full_fields = executor_test_run.measure_executor_tests(
        repo, _CLEAN_REPOSITORY, "success", failure_loop=lambda workspace, git: _fixing_loop(workspace, git, full_run)
    )
    assert full_session.commands == [list(FULL_SUITE_COMMAND)] * 3
    assert set(fields) == set(full_fields) - set(suite_budget_fields(1.0, 1.0, None))
    assert {key: fields[key] for key in _FAILURE_KEYS} == {key: full_fields[key] for key in _FAILURE_KEYS}


@pytest.mark.parametrize("plan_content", [_DOCS_PLAN, "A plan without a touch set.", ""])
def test_targeted_execute_measurement_without_a_selection_is_not_measured(
    repo: str, scripted_execute_runs: Any, plan_content: str, capsys: pytest.CaptureFixture[str]
) -> None:
    session = scripted_execute_runs()

    fields = _targeted_fields(repo, plan_content)

    assert session.commands == []
    assert fields == {
        "test_pass_rate": None,
        "tests_passed": None,
        "tests_failed": None,
        "tests_errored": None,
        "test_exit_code": 0,
        "test_source": "stage_3",
        "test_mode": "targeted",
        "test_run_error": NO_TARGETED_TESTS_REASON,
        "test_seconds": 0.0,
    }
    assert f"not measured ({NO_TARGETED_TESTS_REASON})" in capsys.readouterr().out
    assert test_evidence._effective_exit_code({"exit_code": 0, **fields}) == 0
    assert test_evidence._test_results_package(fields, None, 0)["passed"] is None


@pytest.mark.parametrize("stdout", ["no tests ran in 0.01s", "4 deselected in 0.02s"])
def test_targeted_execute_selection_that_collects_no_test_is_not_measured_and_records_no_failure(
    repo: str, scripted_execute_runs: Any, monkeypatch: pytest.MonkeyPatch, stdout: str
) -> None:
    session = scripted_execute_runs((stdout, 5))
    rows: list[Any] = []

    def recording_loop(workspace: str, git: Any, **options: Any) -> TestFailureLoop:
        ports = _fixing_loop(workspace, git, **options).ports
        return TestFailureLoop(dataclasses.replace(ports, record=rows.append))

    monkeypatch.setattr(executor_targeted_run, "default_failure_loop", recording_loop)

    fields = _targeted_fields(repo, _ALPHA_PLAN)

    assert session.commands == [_ALPHA_AND_BETA]
    assert rows == []
    assert not _FAILURE_KEYS & set(fields)
    assert (fields["test_pass_rate"], fields["test_exit_code"], fields["test_mode"]) == (None, 0, "targeted")
    assert fields["test_run_error"] == NO_TARGETED_TESTS_REASON
    assert fields["test_seconds"] >= 0.0


@pytest.mark.parametrize(
    ("intent_data", "target_ref"), [({"target_branch": "release"}, "release"), ({}, "main"), (None, "main")]
)
def test_targeted_execute_measurement_selects_from_the_paths_the_run_changed_since_the_intent_target(
    repo: str, scripted_execute_runs: Any, monkeypatch: pytest.MonkeyPatch, intent_data: Any, target_ref: str
) -> None:
    monkeypatch.delenv("HOLON_TARGET_BRANCH", raising=False)
    session = scripted_execute_runs(("1 passed in 0.1s", 0), changed=frozenset({"src/pkg/alpha.py", "docs/guide.md"}))
    run = SimpleNamespace(
        args=SimpleNamespace(targeted_execute_tests=True),
        repo_dir=repo,
        repo=_CLEAN_REPOSITORY,
        exec_status="success",
        plan_content=_DOCS_PLAN,
        intent_data=intent_data,
    )
    run.pre_push = PrePushPublisher(run)

    fields = executor_seams.measure_run_tests(run, None)

    assert session.merge_base_reads == [(repo, target_ref)]
    assert session.commands == [[*_TARGETED_PREFIX, "tests/test_alpha.py"]]
    assert (fields["test_pass_rate"], fields["test_mode"]) == (1.0, "targeted")


def test_targeted_execute_measurement_over_the_cap_runs_only_the_plan_named_modules(
    repo: str, scripted_execute_runs: Any
) -> None:
    for index in range(101):
        _write(Path(repo) / "tests" / f"test_many_{index:03d}.py", "from pkg.alpha import VALUE\n")
    session = scripted_execute_runs(("1 passed in 0.1s", 0))

    _targeted_fields(repo, _ALPHA_PLAN)

    assert session.commands == [[*_TARGETED_PREFIX, "tests/test_beta.py"]]


def test_targeted_execute_measurement_of_a_failed_agent_run_starts_no_test(
    repo: str, scripted_execute_runs: Any
) -> None:
    session = scripted_execute_runs()

    assert _targeted_fields(repo, _ALPHA_PLAN, status="failure") == {}
    assert session.commands == []


@pytest.mark.parametrize(
    ("row", "mode", "seconds"),
    [
        ({"test_mode": "targeted", "test_seconds": 12.5}, "targeted", 12.5),
        ({"test_mode": "full", "test_seconds": 3}, "full", 3.0),
        ({"test_mode": "partial", "test_seconds": -1.0}, None, None),
        ({"test_mode": True, "test_seconds": True}, None, None),
        ({"test_mode": ["targeted"], "test_seconds": "12.5"}, None, None),
        ({"test_seconds": float("nan")}, None, None),
        ({}, None, None),
    ],
)
def test_recorded_fields_carry_only_an_allowed_mode_and_valid_seconds(
    row: dict[str, Any], mode: str | None, seconds: float | None
) -> None:
    carried = test_evidence._recorded_test_fields(row)

    assert (carried["test_mode"], carried["test_seconds"]) == (mode, seconds)
    assert {"test_mode", "test_seconds"} <= set(test_evidence.TEST_MEASUREMENT_KEYS)


def test_review_package_gains_the_mode_and_seconds_only_when_recorded() -> None:
    older = test_evidence._recorded_test_fields({"test_pass_rate": 1.0, "test_exit_code": 0})
    recorded = test_evidence._recorded_test_fields({"test_pass_rate": 1.0, "test_mode": "targeted", "test_seconds": 2})

    older_package = test_evidence._test_results_package(older, 1.0, 0)
    package = test_evidence._test_results_package(recorded, 1.0, 0)

    assert not {"mode", "seconds"} & set(older_package)
    assert (package["mode"], package["seconds"]) == ("targeted", 2.0)
    assert {key: package[key] for key in older_package} == older_package


class _MeasurementSeam:
    def __init__(self, measurement: TestMeasurement) -> None:
        self.measurement = measurement
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def __call__(self, *args: Any, **request: Any) -> TestMeasurement:
        self.calls.append((args, request))
        return self.measurement


_CODEMOD_CONTEXT: dict[str, Any] = {
    "token_reduce": False,
    "agent": "codex",
    "model": "m",
    "plan_branch": "I-1-x/P-2-codex-m/_",
}


def test_codemod_measurement_without_the_flag_calls_the_seam_with_the_repository_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seam = _MeasurementSeam(TestMeasurement(1.0, 2, 0, 0, 0, None, ""))
    monkeypatch.setattr(local_tests, "run_measurement", seam)
    request = _codemod_measurement_args(
        FlowContext(**_CODEMOD_CONTEXT, targeted_review_tests=True), ["src/a.py"], ["src/a.py"]
    )

    failure, measurement = codemod_executor._verification_measurement("/w", lambda *_: 0, request)

    assert (request, failure, measurement) == ({}, None, seam.measurement)
    assert seam.calls == [(("/w",), {})]
    note = codemod_executor._execution_notes_markdown(FlowContext(**_CODEMOD_CONTEXT), "E-1", "b", [], seam.measurement)
    assert (
        "- `uv run task test`: passed, test_pass_rate 1.000 (2 passed, 0 failed, 0 errored) "
        "(verification gate run by the codemod fast path)\n"
    ) in note
    row = codemod_executor._summary_row(FlowContext(**_CODEMOD_CONTEXT), "E-1", [], seam.measurement)
    assert row["test_mode"] == "full"
    assert not {"test_seconds", "test_run_error"} & set(row)


def test_codemod_measurement_with_the_flag_requests_the_targeted_pair(monkeypatch: pytest.MonkeyPatch) -> None:
    targeted = TestMeasurement(1.0, 2, 0, 0, 0, None, "", mode="targeted", seconds=1.2345)
    seam = _MeasurementSeam(targeted)
    monkeypatch.setattr(local_tests, "run_measurement", seam)
    context = FlowContext(**_CODEMOD_CONTEXT, targeted_execute_tests=True)
    request = _codemod_measurement_args(context, ["src/a.py"], ["src/a.py", "tests/test_a.py"])

    failure, measurement = codemod_executor._verification_measurement("/w", lambda *_: 0, request)

    assert (failure, measurement) == (None, targeted)
    assert seam.calls == [(("/w",), {"targeted": (["src/a.py"], ["src/a.py", "tests/test_a.py"])})]
    note = codemod_executor._execution_notes_markdown(context, "E-1", "b", [], targeted)
    assert "- targeted tests (`uv run pytest` on the selected test files): passed, test_pass_rate 1.000" in note
    assert "uv run task test" not in note
    row = codemod_executor._summary_row(context, "E-1", [], targeted)
    assert (row["test_mode"], row["test_seconds"], row["test_pass_rate"]) == ("targeted", 1.234, 1.0)


def test_codemod_targeted_run_without_a_selection_is_recorded_as_not_measured() -> None:
    context = FlowContext(**_CODEMOD_CONTEXT, targeted_execute_tests=True)
    ops = [_Codemod(op="delete_file", path="docs/guide.md")]

    note = codemod_executor._execution_notes_markdown(context, "E-1", "b", ops, NOT_MEASURED)
    row = codemod_executor._summary_row(context, "E-1", ops, NOT_MEASURED)

    assert "- targeted tests: not measured (no tests selected)" in note
    assert "uv run task test" not in note
    assert (row["test_mode"], row["test_pass_rate"], row["test_run_error"]) == (
        "targeted",
        None,
        NO_TARGETED_TESTS_REASON,
    )
    assert test_evidence._test_results_package(row, None, 0)["passed"] is None


def test_codemod_targeted_request_reaches_the_shared_selection_rule(repo: str) -> None:
    session = _RecordingSession()
    request = _codemod_measurement_args(
        FlowContext(**_CODEMOD_CONTEXT, targeted_execute_tests=True), ["src/pkg/alpha.py"], ["tests/test_beta.py"]
    )

    measurement, _output = measure_selection(repo, ShortSummaryRunner(session), **request)

    assert session.commands == [_ALPHA_AND_BETA]
    assert measurement.mode == TEST_MODE_TARGETED


_CONFLICT_TEMPLATE = Path(__file__).resolve().parents[3] / conflict_resolver.TEMPLATE_PATH
_CONFLICT_INPUT = {"paths": ["src/pkg/alpha.py"], "merge_base": "", "tier": "claude-haiku-4-5"}
_LINT, _EDITED = ["uv", "run", "task", "lint"], ["git", "diff", "--name-only"]
_NOT_MEASURED_VERDICT = Verdict(RESOLVED, reason=f"lint passed; {NO_TARGETED_TESTS_REASON}", lint_exit=0)


class _ConflictCommands:
    def __init__(self, test_exit: int = 0, test_output: str = "", edited: str = "", edited_exit: int = 0) -> None:
        self.results = {"git": (edited_exit, edited), "lint": (0, ""), "tests": (test_exit, test_output)}
        self.calls: list[list[str]] = []
        self.slots: list[str] = []

    def __call__(self, args: list[str], cwd: str, env: Any = None) -> subprocess.CompletedProcess[str]:
        self.calls.append([part for part in args if part != "-c" and not part.startswith("safe.directory=")])
        kind = "git" if args[0] == "git" else ("lint" if args[-1] == "lint" else "tests")
        returncode, stdout = self.results[kind]
        return subprocess.CompletedProcess(args, returncode, stdout=stdout, stderr="")

    @contextlib.contextmanager
    def slot(self, _repo_dir: str) -> Iterator[None]:
        self.slots.append("held")
        yield
        self.slots.append("released")


@pytest.fixture
def conflict_commands(monkeypatch: pytest.MonkeyPatch) -> Any:
    def scripted(**results: Any) -> _ConflictCommands:
        commands = _ConflictCommands(**results)
        monkeypatch.setattr(conflict_resolver_verify, "run_cmd", commands)
        monkeypatch.setattr(conflict_resolver_verify, "full_suite_slot", commands.slot)
        return commands

    return scripted


@pytest.mark.parametrize(
    ("payload", "targeted"),
    [
        ({"targeted_tests": True}, True),
        ({}, False),
        ({"targeted_tests": "true"}, False),
        ({"targeted_tests": 1}, False),
    ],
)
def test_conflict_resolver_input_turns_targeted_on_only_for_an_exact_true(
    tmp_path: Path, payload: dict[str, Any], targeted: bool
) -> None:
    _write(tmp_path / "input.json", json.dumps({**_CONFLICT_INPUT, **payload}))

    assert conflict_resolver.ResolverInput.from_file(str(tmp_path / "input.json")).targeted_tests is targeted


def test_conflict_resolver_prompt_replaces_only_the_full_suite_step_when_targeted(repo: str) -> None:
    template = _CONFLICT_TEMPLATE.read_text(encoding="utf-8")
    full_suite_step = template[template.index("3. Verify") : template.index("4. Run tests repeatedly")]
    _write(Path(repo) / conflict_resolver.TEMPLATE_PATH, template)
    _write(Path(repo) / "input.json", json.dumps(_CONFLICT_INPUT))
    _write(Path(repo) / "targeted.json", json.dumps({**_CONFLICT_INPUT, "targeted_tests": True}))
    full_request = conflict_resolver.ResolverInput.from_file(str(Path(repo) / "input.json"))
    targeted_request = conflict_resolver.ResolverInput.from_file(str(Path(repo) / "targeted.json"))

    full_prompt = conflict_resolver.build_prompt(repo, full_request, "decision.txt")
    targeted_prompt = conflict_resolver.build_prompt(repo, targeted_request, "decision.txt")

    targeted_step = conflict_resolver_verify.targeted_verification_step(repo, ["src/pkg/alpha.py"])
    assert "the full suite once with `uv run task test`" in full_suite_step
    assert full_suite_step in full_prompt
    assert targeted_prompt == full_prompt.replace(full_suite_step, f"3. {targeted_step}\n")
    assert "`uv run pytest -m 'not integration_test and not stress' tests/test_alpha.py`" in targeted_step
    assert "uv run task test" not in targeted_prompt
    assert "full suite" not in targeted_prompt


def test_conflict_resolver_prompt_without_a_targeted_test_names_no_full_suite_command(repo: str) -> None:
    step = conflict_resolver_verify.targeted_verification_step(repo, ["docs/guide.md"])

    assert "no targeted test was found for the conflicted files" in step
    assert "uv run task test" not in step
    assert "merge-request CI runs every test" in step


def test_targeted_conflict_verification_runs_lint_and_only_the_selection(repo: str, conflict_commands: Any) -> None:
    commands = conflict_commands(edited="tests/test_beta.py\n")

    verdict = verify_resolution(repo, str(Path(repo) / "decision.txt"), ("src/pkg/alpha.py",))

    assert verdict == Verdict(RESOLVED, reason="lint and targeted tests passed", lint_exit=0, test_exit=0)
    assert commands.calls == [_LINT, _EDITED, _ALPHA_AND_BETA]
    assert commands.slots == []


def test_targeted_conflict_verification_reports_a_failing_selection(repo: str, conflict_commands: Any) -> None:
    commands = conflict_commands(
        test_exit=1, test_output="FAILED tests/test_alpha.py::test_value - boom", edited_exit=128
    )

    verdict = verify_resolution(repo, str(Path(repo) / "decision.txt"), ("src/pkg/alpha.py",))

    assert (verdict.verdict, verdict.reason, verdict.lint_exit, verdict.test_exit) == (
        TESTS_FAILED,
        "targeted tests failed",
        0,
        1,
    )
    assert verdict.failing_tests == ["tests/test_alpha.py::test_value"]
    assert commands.calls == [_LINT, _EDITED, [*_TARGETED_PREFIX, "tests/test_alpha.py"]]


@pytest.mark.parametrize(
    ("conflict_paths", "test_exit", "test_commands"),
    [(("docs/guide.md",), 0, 0), (("src/pkg/alpha.py",), 5, 1)],
)
def test_targeted_conflict_verification_that_runs_no_test_is_not_measured_and_never_the_full_suite(
    repo: str, conflict_commands: Any, conflict_paths: tuple[str, ...], test_exit: int, test_commands: int
) -> None:
    commands = conflict_commands(test_exit=test_exit)

    verdict = verify_resolution(repo, str(Path(repo) / "decision.txt"), conflict_paths)

    assert verdict == _NOT_MEASURED_VERDICT
    assert verdict.test_exit is None
    assert len(commands.calls) == 2 + test_commands
    assert list(FULL_SUITE_COMMAND) not in commands.calls
    assert commands.slots == []


def test_conflict_verification_without_targeted_paths_keeps_the_full_suite(repo: str, conflict_commands: Any) -> None:
    commands = conflict_commands()

    verdict = verify_resolution(repo, str(Path(repo) / "decision.txt"))

    assert verdict == Verdict(RESOLVED, reason="lint and tests passed", lint_exit=0, test_exit=0)
    assert commands.calls == [_LINT, list(FULL_SUITE_COMMAND)]
    assert commands.slots == ["held", "released"]


@pytest.mark.parametrize(
    ("payload", "verification_arguments"),
    [({}, 2), ({"targeted_tests": True}, 3)],
)
def test_conflict_resolve_hands_every_conflicted_path_to_the_targeted_verification(
    repo: str, monkeypatch: pytest.MonkeyPatch, payload: dict[str, Any], verification_arguments: int
) -> None:
    verifications: list[tuple[Any, ...]] = []
    _write(Path(repo) / "input.json", json.dumps({**_CONFLICT_INPUT, "paths": ["b.py", "a.py"], **payload}))
    request = conflict_resolver.ResolverInput.from_file(str(Path(repo) / "input.json"))
    monkeypatch.setattr(conflict_resolver, "resolve_mechanical_paths", lambda *_a: ((), ()))
    monkeypatch.setattr(conflict_resolver, "verify_resolution", lambda *given: verifications.append(given))

    conflict_resolver.resolve(repo, request, "claude-agent", "claude-haiku-4-5")

    decision_file = str(Path(repo) / conflict_resolver.DECISION_PATH)
    assert verifications == [(repo, decision_file, ("b.py", "a.py"))[:verification_arguments]]


@pytest.mark.parametrize(
    "step_line",
    [
        "1. Run the full suite with `uv run task test`.",
        "1. Run the complete unit test suite before committing.",
        "1. Run the entire test suite and ensure it passes.",
        "1. Run the whole suite once.",
        "1. Run the complete test run for the repo.",
    ],
)
@pytest.mark.parametrize("with_template", [True, False], ids=["template", "built-in"])
def test_targeted_executor_prompt_rewrites_legacy_and_amended_plan_full_suite_steps(
    tmp_path: Path, step_line: str, with_template: bool
) -> None:
    from sandbox_executor.entrypoint.executor import ExecutionPromptInputs, build_execution_prompt
    from sandbox_executor.entrypoint.executor.targeted import TARGETED_VERIFICATION_STEP

    _write(tmp_path / "src/pkg/alpha.py", "VALUE = 1\n")
    _write(tmp_path / "tests/test_alpha.py", "from pkg.alpha import VALUE\n")
    _write(tmp_path / "tests/test_beta.py", "def test_beta():\n    assert True\n")
    if with_template:
        _write(tmp_path / "holon-config/prompts/executor.template.md", "Plan:\n{plan_content}\n")
    plan = (
        "# Plan\n\n## Touch Set\n\n- `src/pkg/alpha.py`\n\n## Step 1\n\n"
        f"- Run `uv run pytest tests/test_alpha.py`.\n{step_line} Also check `tests/test_beta.py`.\n"
    )
    inputs = ExecutionPromptInputs({"plan_id": "P-1"}, plan, {"intent_id": "I-1"}, targeted_tests=True)

    prompt = build_execution_prompt(str(tmp_path), "P-1", inputs, "E-1")

    assert "uv run task test" not in prompt
    assert f"1. {TARGETED_VERIFICATION_STEP}" in prompt
    assert "- Run `uv run pytest tests/test_alpha.py`." in prompt
    assert "- tests/test_alpha.py" in prompt
    assert "- tests/test_beta.py" in prompt

