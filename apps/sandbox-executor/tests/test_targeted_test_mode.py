from __future__ import annotations

from typing import Any

import pytest
from sandbox_executor.entrypoint.execution_args import TARGETED_EXECUTE_TESTS_FLAG, ExecutionArgs
from sandbox_executor.entrypoint.review_loop_args import TARGETED_REVIEW_TESTS_FLAG, build_parser
from sandbox_executor.flow import dispatch as flow_dispatch
from sandbox_executor.flow.context import FlowContext

_ROLES = ("intent-creator", "planner", "executor", "review-loop", "conflict-resolver")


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


def test_executor_arguments_keep_every_other_token_positional() -> None:
    parsed = ExecutionArgs.from_argv(["executor", "plan/_", "codex", "m", "--targeted-execute-tests=1"])

    assert parsed.targeted_execute_tests is False
    assert parsed.partial_branch == "--targeted-execute-tests=1"
    assert ExecutionArgs.from_argv(["executor", "plan/_", "codex", "m"]).targeted_execute_tests is False
