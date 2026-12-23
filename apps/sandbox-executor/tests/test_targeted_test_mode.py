from __future__ import annotations

import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint import review_loop_prompt, review_loop_verify
from sandbox_executor.entrypoint.execution_args import TARGETED_EXECUTE_TESTS_FLAG, ExecutionArgs
from sandbox_executor.entrypoint.executor_impacted_tests import FULL_SUITE_COMMAND
from sandbox_executor.entrypoint.executor_targeted_run import execute_tests_are_targeted
from sandbox_executor.entrypoint.review_loop_args import TARGETED_REVIEW_TESTS_FLAG, build_parser
from sandbox_executor.entrypoint.targeted_test_mode import (
    NO_TARGETED_TESTS_REASON,
    TEST_MODE_FULL,
    TEST_MODE_TARGETED,
    TEST_MODES,
    ReviewTestRun,
    named_test_modules,
    plan_named_tests,
    replace_full_suite_steps,
    run_targeted_selection,
    select_targeted_tests,
    targeted_impacted_command,
)
from sandbox_executor.entrypoint.test_failure_classify import ShortSummaryRunner
from sandbox_executor.entrypoint.test_failure_loop import measure_selection
from sandbox_executor.entrypoint.test_measurement import (
    TEST_COMMAND,
    TIMEOUT_EXIT_CODE,
    TestMeasurement,
    measure_command,
    run_in_process_group,
)
from sandbox_executor.flow import dispatch as flow_dispatch
from sandbox_executor.flow.context import FlowContext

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
        ("planner", []),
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
    executor_flag, executor_switch = flow_dispatch._TARGETED_TEST_FLAGS["executor"]
    review_flag, review_switch = flow_dispatch._TARGETED_TEST_FLAGS["review-loop"]

    assert set(flow_dispatch._TARGETED_TEST_FLAGS) == {"executor", "review-loop"}
    assert (executor_flag, review_flag) == (TARGETED_EXECUTE_TESTS_FLAG, TARGETED_REVIEW_TESTS_FLAG)
    assert (executor_switch, review_switch) == ("targeted_execute_tests", "targeted_review_tests")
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


_WRAPPED_TEMPLATE = """Directives:

1. Implement the plan.
2. Do not summarise.
3. Verify from the repository root: run the affected tests first, then the full suite once
   with `uv run task
   test`, and ensure all tests pass. Never background
   a command.
4. Record every run.

- Keep the lint clean.
- Run the Full Test Suite before you finish.
  It must pass.

Closing paragraph that mentions nothing.
"""


def test_a_wrapped_numbered_step_and_a_bullet_are_replaced_as_whole_blocks() -> None:
    rewritten = replace_full_suite_steps(_WRAPPED_TEMPLATE, "Run only the targeted tests.")

    assert rewritten == (
        "Directives:\n\n1. Implement the plan.\n2. Do not summarise.\n3. Run only the targeted tests.\n"
        "4. Record every run.\n\n- Keep the lint clean.\n- Run only the targeted tests.\n\n"
        "Closing paragraph that mentions nothing.\n"
    )


def test_replacement_keeps_the_indentation_and_the_marker() -> None:
    text = "  * first\n  * then `uv run task test`\n    wrapped\n  * last"

    assert replace_full_suite_steps(text, "targeted") == "  * first\n  * targeted\n  * last"


@pytest.mark.parametrize(
    "text",
    ["", "No list here.\n", "1. Run `uv run pytest tests/test_a.py`.\n2. Lint.\n", "Prose with uv run task test.\n"],
)
def test_text_without_a_full_suite_step_comes_back_identical(text: str) -> None:
    assert replace_full_suite_steps(text, "targeted") == text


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
