from __future__ import annotations

import string
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.agy_tool_arguments import COMMAND_KEYS
from sandbox_executor.redaction import REDACTION_MARKER
from sandbox_executor.review_ensemble import ReviewerStatus
from sandbox_executor.review_turn_trace import UNMEASURED_REFUSAL, full_suite_refusal
from sandbox_executor.turns import TurnResult

from tests import seeded_secrets
from tests.review_scoped_fixtures import agy_event, scoped_refusal
from tests.test_review_turn_trace import FULL_SUITE, TARGETED_TEST, ScriptedTurns, _hosted_turn, _review, _tool_run

REFUSAL = "scoped review ran the full test suite"


def _recorded(*calls: Any) -> list[TurnResult]:
    return [TurnResult(0, tool_calls=calls)]


def _test_run(command: str) -> dict[str, Any]:
    return {"kind": "test_run", "command": command, "duration_seconds": 1.0, "files": []}


@pytest.mark.parametrize(
    "command",
    [
        FULL_SUITE,
        "uv run pytest",
        "pytest -q -n auto",
        "uv run pytest -n auto --dist worksteal",
        "cd apps/x && uv run task test",
        "CI=1 python -m pytest -x",
        "git status; uv run --frozen pytest | tail -5",
        "bash -c 'uv run task test'",
        'pytest -n auto --dist worksteal -m "not integration_test and not stress"',
        "pytest tests/",
        "uv run pytest apps/sandbox-executor/tests",
        "uv run pytest > /tmp/out.txt 2>&1",
        "uv run task test > /tmp/log",
        "uv run pytest -c config/pytest.ini --rootdir src/app",
        "timeout -s KILL 600 uv run pytest",
        "uv run --with pytest-xdist pytest -n auto",
        "uv run pytest --deselect tests/a.py::t",
        "uv run pytest --deselect=tests/a.py::t",
        'uv run pytest -k "not stress"',
        'uv run pytest -k "not stress and not slow"',
        "uv run pytest -k'not stress'",
        "uv run pytest --lf",
        "uv run pytest --last-failed",
        "nohup uv run pytest &",
        "nice -n 10 pytest",
        "sudo -u ci uv run task test",
        "echo | xargs pytest",
        "uv run pytest -m 'not slow'",
        "make -C apps/x test",
        "task -d apps/x test",
        "bash -lc 'uv run task test'",
        "sh -ec 'pytest'",
        "bash --norc -c 'uv run task test'",
        "bash --login -c pytest",
        "bash -o pipefail -c 'uv run task test'",
        "make -d test",
        "make -t test",
        "make -j 4 test",
        "make -j test",
        "uvx pytest",
        "uvx --from pytest pytest -q",
        "uv tool run pytest",
    ],
)
def test_a_recorded_full_suite_command_is_named_and_refused(command: str) -> None:
    turns = _recorded({"kind": "read", "command": "", "files": ["src/app.py"]}, _test_run(command))
    assert full_suite_refusal(turns) == f"{REFUSAL}: {command}"


@pytest.mark.parametrize("command", ['bash -c "$CMD"', "eval $TARGETS", "npx jest", "stdbuf -o L uv run pytest"])
def test_a_command_the_text_check_cannot_read_is_left_to_the_pytest_guard(command: str) -> None:
    assert full_suite_refusal(_recorded(_test_run(command))) is None


def test_a_full_suite_run_under_env_unset_is_refused_as_removing_the_guard() -> None:
    command = "env -u X uv run pytest"
    assert full_suite_refusal(_recorded(_test_run(command))) == f"scoped review removed the test guard: {command}"


def test_targeted_test_commands_and_other_calls_are_not_refused() -> None:
    turns = _recorded(
        _test_run(TARGETED_TEST),
        _test_run("pytest tests/test_x.py::test_y"),
        _test_run("uv run pytest -k reviewer"),
        _test_run('uv run pytest -k "not stress and reviewer"'),
        _test_run("pytest -m smoke"),
        _test_run("uv run --frozen pytest -n auto tests/test_app.py > /tmp/log"),
        {"kind": "read", "command": "", "files": ["src/app.py"]},
        {"kind": "shell", "command": "git log"},
    )
    assert full_suite_refusal(turns) is None


@pytest.mark.parametrize(
    "command",
    [
        "grep -rn pytest src",
        "git log --grep pytest",
        "rg 'uv run task test' docs",
        "pytest --help",
        "uv run pytest --collect-only -q",
        "uv run pytest --co",
        "echo 'pytest; done'",
        "cat Makefile | grep 'make test'",
        "make -C apps/x lint",
        "bash --norc script.sh",
        "bash -o pipefail script.sh",
        "make -j 4 lint",
        "uv --directory apps/x sync",
    ],
)
def test_a_command_that_names_a_runner_without_running_the_whole_suite_is_not_refused(command: str) -> None:
    assert full_suite_refusal(_recorded(_test_run(command))) is None


@pytest.mark.parametrize("call", [{"command": 7}, "uv run task test", None])
def test_a_malformed_call_never_counts_as_a_full_suite_run(call: Any) -> None:
    assert full_suite_refusal(_recorded(_test_run(TARGETED_TEST), call)) is None


@pytest.mark.parametrize(
    "call",
    [
        {"kind": "test_run", "command": None},
        {"kind": "shell", "command": "   "},
        {"kind": "test_run", "command": ["uv", "run", "task", "test"]},
    ],
)
def test_a_command_call_that_carried_no_command_is_refused_as_not_measured(call: Any) -> None:
    reason = full_suite_refusal(_recorded(_test_run(TARGETED_TEST), call))
    assert reason == f"{UNMEASURED_REFUSAL}: a command call carried no command"


def test_a_turn_without_tool_events_is_refused_as_not_measured() -> None:
    reason = full_suite_refusal([TurnResult(0), TurnResult(0)])
    assert reason == f"{UNMEASURED_REFUSAL}: the runner reported no tool events"


def test_a_turn_with_tool_events_and_no_command_calls_is_not_refused() -> None:
    assert full_suite_refusal(_recorded({"kind": "read", "command": "", "files": ["src/app.py"]})) is None


def test_several_full_suite_runs_across_turns_are_counted_in_the_refusal() -> None:
    turns = [*_recorded(_test_run(FULL_SUITE)), *_recorded(_test_run(TARGETED_TEST), _test_run("uv run pytest"))]
    assert full_suite_refusal(turns) == f"{REFUSAL}: {FULL_SUITE} (and 1 more)"


def test_a_secret_in_a_refused_command_is_masked() -> None:
    rng = seeded_secrets.generator("scoped-review-suite-refusal:command")
    secret = "".join(rng.choice(string.ascii_letters) for _ in range(24))
    reason = full_suite_refusal(_recorded(_test_run(f"API_TOKEN={secret} {FULL_SUITE}")))
    assert reason is not None and reason.startswith(REFUSAL)
    assert secret not in reason
    assert REDACTION_MARKER in reason


def test_scoped_reviewer_whose_trace_ran_the_full_suite_is_refused(tmp_path: Path) -> None:
    turn = _hosted_turn(
        tmp_path,
        _tool_run(1, 2, "Bash", {"command": TARGETED_TEST}),
        _tool_run(3, 40, "Bash", {"command": FULL_SUITE}),
    )
    result = _review(tmp_path, ScriptedTurns([turn]))
    assert result.status is ReviewerStatus.FAILED
    assert result.reason == f"{REFUSAL}: {FULL_SUITE}"


@pytest.mark.parametrize(
    "command", ["uv run --frozen task test", "uv run --with x task test", "bash -c 'uv run task test'"]
)
def test_scoped_reviewer_whose_wrapped_suite_run_is_classified_shell_is_refused(tmp_path: Path, command: str) -> None:
    turn = _hosted_turn(tmp_path, _tool_run(1, 40, "Bash", {"command": command}))
    result = _review(tmp_path, ScriptedTurns([turn]))
    assert result.status is ReviewerStatus.FAILED
    assert result.reason == f"{REFUSAL}: {command}"


def test_a_shell_call_that_runs_the_full_suite_is_refused() -> None:
    command = "bash -c 'uv run task test'"
    assert full_suite_refusal(_recorded({"kind": "shell", "command": command})) == f"{REFUSAL}: {command}"


def test_scoped_reviewer_whose_trace_ran_only_targeted_tests_completes(tmp_path: Path) -> None:
    turn = _hosted_turn(
        tmp_path,
        _tool_run(1, 1.5, "Read", {"file_path": "src/app.py"}),
        _tool_run(2, 9, "Bash", {"command": TARGETED_TEST}),
    )
    assert _review(tmp_path, ScriptedTurns([turn])).status is ReviewerStatus.COMPLETED


def test_full_reviewer_that_ran_the_suite_is_not_refused(tmp_path: Path) -> None:
    turn = _hosted_turn(tmp_path, _tool_run(1, 40, "Bash", {"command": FULL_SUITE}))
    assert _review(tmp_path, ScriptedTurns([turn]), inputs=None).status is ReviewerStatus.COMPLETED


@pytest.mark.parametrize("spelling", COMMAND_KEYS)
def test_agy_full_suite_command_under_each_spelling_is_refused(spelling: str) -> None:
    assert scoped_refusal(agy_event(1, "run_command", **{spelling: FULL_SUITE})) == f"{REFUSAL}: {FULL_SUITE}"
