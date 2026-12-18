from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import dispatch_retry
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.dispatch import _dispatch_role
from sandbox_executor.flow.dispatch_retry import _dispatch_with_transient_retry
from sandbox_executor.flow_limits import FlowLimits, flow_limits_scope

from tests.flow.sleep_patch import scoped_sleep_patch

_RETRY_MODULE = "sandbox_executor.flow.dispatch_retry"
# why: a commit dated long ago is older than any try's start, so only work done during a try looks new.
_PAST_DATE = "2020-01-01T00:00:00Z"

Step = tuple[int, Callable[[], None] | None]


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> None:
    subprocess.run(["git", *args], cwd=str(repo), check=True, capture_output=True, env=env)


def _make_past_repo(repo: Path) -> Path:
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Retry Test")
    _git(repo, "config", "user.email", "retry@test.local")
    (repo / "tracked.txt").write_text("original\n", encoding="utf-8")
    _git(repo, "add", "tracked.txt")
    past_env = {**os.environ, "GIT_AUTHOR_DATE": _PAST_DATE, "GIT_COMMITTER_DATE": _PAST_DATE}
    _git(repo, "commit", "-q", "-m", "Initial commit", env=past_env)
    return repo


@pytest.fixture
def past_repo(tmp_path: Path) -> Path:
    return _make_past_repo(tmp_path / "repo")


class _ScriptedDispatcher:
    def __init__(self, steps: list[Step]) -> None:
        self.steps = list(steps)
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def __call__(self, role: str, runner: str, model: str, positional_args: list[str], **kwargs: Any) -> int:
        self.calls.append(((role, runner, model, positional_args), kwargs))
        exit_code, side_effect = self.steps.pop(0)
        if side_effect is not None:
            side_effect()
        return exit_code


def _context(worktree: Path, dispatcher: _ScriptedDispatcher) -> FlowContext:
    return FlowContext(repo_dir=str(worktree), token_reduce=False, dispatcher=dispatcher)


def _transient_lines(context: FlowContext) -> list[str]:
    return [line for line in context.logs if "transient infrastructure" in line]


def _slept_seconds(sleep: Any) -> list[float]:
    return [args[0] for args, _ in sleep.calls]


def _dirty(repo: Path) -> Callable[[], None]:
    return lambda: (repo / "tracked.txt").write_text("changed\n", encoding="utf-8")


def _write_result(result_file: Path) -> Callable[[], None]:
    return lambda: result_file.write_text('{"verdict": "approve"}\n', encoding="utf-8")


def _commit_now(repo: Path) -> Callable[[], None]:
    return lambda: _git(repo, "commit", "-q", "--allow-empty", "-m", "Work done during the try")


def _dispatch_reviewer(context: FlowContext, result_file: Path, **extra: Any) -> int:
    return _dispatch_role(context, "reviewer", ["--review"], result_file=str(result_file), **extra)


def _fake_clock(*readings: float) -> Callable[[], float]:
    remaining = iter(readings)
    return lambda: next(remaining)


def _exit_lines(context: FlowContext) -> list[str]:
    return [line for line in context.logs if "checking its result file." in line]


def test_start_failures_that_changed_nothing_are_retried_to_success(past_repo: Path, tmp_path: Path) -> None:
    dispatcher = _ScriptedDispatcher([(125, None), (125, None), (0, None)])
    context = _context(past_repo, dispatcher)
    with scoped_sleep_patch(_RETRY_MODULE) as sleep:
        exit_code = _dispatch_reviewer(context, tmp_path / "review.json")
    assert exit_code == 0
    assert len(dispatcher.calls) == 3
    assert dispatcher.calls[0] == dispatcher.calls[2]
    assert _slept_seconds(sleep) == [5.0, 30.0]
    lines = _transient_lines(context)
    assert len(lines) == 2
    assert "reviewer container exited with code 125 and changed nothing (try 1 of 4); retrying in 5s." in lines[0]
    assert "(try 2 of 4); retrying in 30s." in lines[1]


def test_start_failure_with_dirty_worktree_is_not_retried(past_repo: Path, tmp_path: Path) -> None:
    dispatcher = _ScriptedDispatcher([(125, _dirty(past_repo))])
    context = _context(past_repo, dispatcher)
    with scoped_sleep_patch(_RETRY_MODULE) as sleep:
        exit_code = _dispatch_reviewer(context, tmp_path / "review.json")
    assert exit_code == 125
    assert len(dispatcher.calls) == 1
    sleep.assert_not_called()
    assert _transient_lines(context) == []


def test_dispatch_without_result_file_is_never_retried(past_repo: Path) -> None:
    dispatcher = _ScriptedDispatcher([(125, None)])
    context = _context(past_repo, dispatcher)
    with scoped_sleep_patch(_RETRY_MODULE) as sleep:
        exit_code = _dispatch_role(context, "planner", ["--plan"])
    assert exit_code == 125
    assert len(dispatcher.calls) == 1
    assert "result_file" not in dispatcher.calls[0][1]
    sleep.assert_not_called()
    assert _transient_lines(context) == []


def test_guard_inspects_extra_target_worktree_when_it_is_clean(past_repo: Path, tmp_path: Path) -> None:
    other = _make_past_repo(tmp_path / "other")
    (past_repo / "tracked.txt").write_text("dirty context worktree\n", encoding="utf-8")
    dispatcher = _ScriptedDispatcher([(125, None), (0, None)])
    context = _context(past_repo, dispatcher)
    with scoped_sleep_patch(_RETRY_MODULE) as sleep:
        exit_code = _dispatch_reviewer(context, tmp_path / "result.json", target_worktree=str(other))
    assert exit_code == 0
    assert len(dispatcher.calls) == 2
    assert dispatcher.calls[0][1]["target_worktree"] == str(other)
    assert _slept_seconds(sleep) == [5.0]


def test_guard_inspects_extra_target_worktree_when_it_is_dirty(past_repo: Path, tmp_path: Path) -> None:
    other = _make_past_repo(tmp_path / "other")
    (other / "tracked.txt").write_text("dirty extra worktree\n", encoding="utf-8")
    dispatcher = _ScriptedDispatcher([(125, None)])
    context = _context(past_repo, dispatcher)
    with scoped_sleep_patch(_RETRY_MODULE) as sleep:
        exit_code = _dispatch_reviewer(context, tmp_path / "result.json", target_worktree=str(other))
    assert exit_code == 125
    assert len(dispatcher.calls) == 1
    sleep.assert_not_called()


def test_resolver_result_file_left_unchanged_is_retried(past_repo: Path, tmp_path: Path) -> None:
    result_file = tmp_path / "resolution.json"
    result_file.write_text('{"request": "resolve"}\n', encoding="utf-8")
    dispatcher = _ScriptedDispatcher([(125, None), (0, None)])
    context = _context(past_repo, dispatcher)
    with scoped_sleep_patch(_RETRY_MODULE) as sleep:
        exit_code = _dispatch_role(context, "resolver", [], result_file=str(result_file))
    assert exit_code == 0
    assert len(dispatcher.calls) == 2
    assert _slept_seconds(sleep) == [5.0]


def test_resolver_result_file_written_is_not_retried(past_repo: Path, tmp_path: Path) -> None:
    result_file = tmp_path / "resolution.json"
    result_file.write_text('{"request": "resolve"}\n', encoding="utf-8")
    dispatcher = _ScriptedDispatcher([(125, _write_result(result_file))])
    context = _context(past_repo, dispatcher)
    with scoped_sleep_patch(_RETRY_MODULE) as sleep:
        exit_code = _dispatch_role(context, "resolver", [], result_file=str(result_file))
    assert exit_code == 125
    assert len(dispatcher.calls) == 1
    sleep.assert_not_called()


def test_result_file_created_by_the_try_is_not_retried(past_repo: Path, tmp_path: Path) -> None:
    result_file = tmp_path / "review.json"
    dispatcher = _ScriptedDispatcher([(125, _write_result(result_file))])
    context = _context(past_repo, dispatcher)
    with scoped_sleep_patch(_RETRY_MODULE) as sleep:
        exit_code = _dispatch_reviewer(context, result_file)
    assert exit_code == 125
    assert len(dispatcher.calls) == 1
    sleep.assert_not_called()


def _halt_lines(context: FlowContext) -> list[str]:
    return [line for line in _transient_lines(context) if "halting this stage" in line]


def test_exhausted_default_retries_halt_with_a_readable_report(past_repo: Path, tmp_path: Path) -> None:
    dispatcher = _ScriptedDispatcher([(125, None)] * 4)
    context = _context(past_repo, dispatcher)
    with scoped_sleep_patch(_RETRY_MODULE) as sleep:
        exit_code = _dispatch_reviewer(context, tmp_path / "review.json")
    assert exit_code == 125
    assert len(dispatcher.calls) == 4
    assert _slept_seconds(sleep) == [5.0, 30.0, 30.0]
    halt = _halt_lines(context)
    assert len(halt) == 1
    assert "reviewer container failed to start (exit code 125) and changed nothing on all 4 tries" in halt[0]
    assert "(--max-transient-retries 3)" in halt[0]
    assert "holon flow --checkpoint" in halt[0]


def test_retry_cap_of_one_halts_after_two_tries(past_repo: Path, tmp_path: Path) -> None:
    dispatcher = _ScriptedDispatcher([(125, None)] * 2)
    context = _context(past_repo, dispatcher)
    with flow_limits_scope(FlowLimits(max_transient_retries=1)), scoped_sleep_patch(_RETRY_MODULE) as sleep:
        exit_code = _dispatch_reviewer(context, tmp_path / "review.json")
    assert exit_code == 125
    assert len(dispatcher.calls) == 2
    assert _slept_seconds(sleep) == [5.0]
    assert "(--max-transient-retries 1)" in _halt_lines(context)[0]


def test_retry_cap_of_zero_never_retries(past_repo: Path, tmp_path: Path) -> None:
    dispatcher = _ScriptedDispatcher([(125, None)])
    context = _context(past_repo, dispatcher)
    with flow_limits_scope(FlowLimits(max_transient_retries=0)), scoped_sleep_patch(_RETRY_MODULE) as sleep:
        exit_code = _dispatch_reviewer(context, tmp_path / "review.json")
    assert exit_code == 125
    assert len(dispatcher.calls) == 1
    sleep.assert_not_called()
    halt = _halt_lines(context)
    assert len(halt) == 1
    assert "changed nothing on its only try (--max-transient-retries 0)" in halt[0]


def test_commit_made_during_the_try_is_never_retried(past_repo: Path, tmp_path: Path) -> None:
    dispatcher = _ScriptedDispatcher([(125, _commit_now(past_repo))])
    context = _context(past_repo, dispatcher)
    with scoped_sleep_patch(_RETRY_MODULE) as sleep:
        exit_code = _dispatch_reviewer(context, tmp_path / "review.json")
    assert exit_code == 125
    assert len(dispatcher.calls) == 1
    sleep.assert_not_called()


def test_other_exit_codes_return_at_once(past_repo: Path, tmp_path: Path) -> None:
    dispatcher = _ScriptedDispatcher([(1, None)])
    context = _context(past_repo, dispatcher)
    with scoped_sleep_patch(_RETRY_MODULE) as sleep:
        exit_code = _dispatch_reviewer(context, tmp_path / "review.json")
    assert exit_code == 1
    assert len(dispatcher.calls) == 1
    sleep.assert_not_called()


def test_worktree_that_is_not_a_repository_is_not_retried(tmp_path: Path) -> None:
    calls: list[int] = []
    lines: list[str] = []

    def dispatch() -> int:
        calls.append(125)
        return 125

    with scoped_sleep_patch(_RETRY_MODULE) as sleep:
        exit_code = _dispatch_with_transient_retry(
            dispatch, "reviewer", str(tmp_path / "review.json"), str(tmp_path), lines.append
        )
    assert exit_code == 125
    assert calls == [125]
    sleep.assert_not_called()
    assert len(lines) == 1
    assert "checking its result file." in lines[0]


def test_every_try_logs_its_container_exit_code_and_seconds(
    past_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatcher = _ScriptedDispatcher([(125, None), (0, None)])
    context = _context(past_repo, dispatcher)
    monkeypatch.setattr(dispatch_retry, "_clock", _fake_clock(1000.0, 1002.5, 2000.0, 2001.0))
    with scoped_sleep_patch(_RETRY_MODULE) as sleep:
        exit_code = _dispatch_reviewer(context, tmp_path / "review.json")
    assert exit_code == 0
    assert _slept_seconds(sleep) == [5.0]
    exit_lines = _exit_lines(context)
    assert len(exit_lines) == 2
    assert "reviewer container exited with code 125 after 2.5s; checking its result file." in exit_lines[0]
    assert "reviewer container exited with code 0 after 1.0s; checking its result file." in exit_lines[1]
    retry_lines = _transient_lines(context)
    assert len(retry_lines) == 1
    assert context.logs.index(retry_lines[0]) == context.logs.index(exit_lines[0]) + 1


def test_exit_line_names_the_role_and_a_non_start_failure_exit_code(
    past_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatcher = _ScriptedDispatcher([(1, None)])
    context = _context(past_repo, dispatcher)
    monkeypatch.setattr(dispatch_retry, "_clock", _fake_clock(10.0, 11.5))
    with scoped_sleep_patch(_RETRY_MODULE) as sleep:
        exit_code = _dispatch_reviewer(context, tmp_path / "review.json")
    assert exit_code == 1
    sleep.assert_not_called()
    exit_lines = _exit_lines(context)
    assert len(exit_lines) == 1
    assert "reviewer container exited with code 1 after 1.5s; checking its result file." in exit_lines[0]


def test_exit_line_is_not_a_transient_infrastructure_line(past_repo: Path, tmp_path: Path) -> None:
    dispatcher = _ScriptedDispatcher([(125, None), (0, None)])
    context = _context(past_repo, dispatcher)
    with scoped_sleep_patch(_RETRY_MODULE):
        _dispatch_reviewer(context, tmp_path / "review.json")
    assert _exit_lines(context)
    assert not [line for line in _exit_lines(context) if "transient infrastructure" in line]
