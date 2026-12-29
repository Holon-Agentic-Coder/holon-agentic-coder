from __future__ import annotations

import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint import execution_workspace
from sandbox_executor.entrypoint.execution_workspace import start_branch_from_host_fetch, validate_mounted_workspace
from sandbox_executor.git import GitRepository

from tests.flow.sleep_patch import scoped_sleep_patch

_BRANCH = "I-1798000000-start-check/P-1-x/_"
_FETCHED = f"refs/remotes/origin/{_BRANCH}^{{commit}}"
_LOCAL = f"refs/heads/{_BRANCH}^{{commit}}"
_FETCHED_TIP = "a" * 40
_LOCAL_TIP = "b" * 40
_CONFIGURATION_ERROR = "fatal: unknown error occurred while reading the configuration files"
_MISSING = "fatal: Needed a single revision"
_FIRST_ROUND = ["--global", "HEAD^{commit}", "status", _FETCHED]


class _FakeGit:
    def __init__(self, unreadable: dict[str, int], missing: tuple[str, ...] = ()) -> None:
        self.unreadable = dict(unreadable)
        self.missing = missing
        self.steps: list[str] = []

    def __call__(self, cmd: list[str], **_options: Any) -> subprocess.CompletedProcess[str]:
        known = ("--global", "HEAD^{commit}", "status", _FETCHED, _LOCAL, "checkout")
        step = next(name for name in known if name in cmd)
        self.steps.append(step)
        if self.unreadable.get(step, 0) > 0:
            self.unreadable[step] -= 1
            return subprocess.CompletedProcess(cmd, 128, "", f"{_CONFIGURATION_ERROR}\n")
        if step in self.missing:
            return subprocess.CompletedProcess(cmd, 128, "", f"{_MISSING}\n")
        answers = {_FETCHED: _FETCHED_TIP, _LOCAL: _LOCAL_TIP, "HEAD^{commit}": _LOCAL_TIP}
        return subprocess.CompletedProcess(cmd, 0, answers.get(step, ""), "")


@pytest.fixture
def waits() -> Iterator[list[float]]:
    recorded: list[float] = []
    with scoped_sleep_patch("sandbox_executor.entrypoint.execution_workspace", recorded.append):
        yield recorded


@pytest.mark.parametrize("step", _FIRST_ROUND)
def test_one_unreadable_configuration_answer_is_tried_again(step: str, waits: list[float]) -> None:
    git = _FakeGit({step: 1})

    assert validate_mounted_workspace(GitRepository("/repo", runner=git), "/repo", _BRANCH) == _FETCHED_TIP

    assert git.steps == [*_FIRST_ROUND[: _FIRST_ROUND.index(step) + 1], *_FIRST_ROUND]
    assert waits == [5.0]


def test_a_role_starts_its_branch_from_the_fetched_tip_after_a_retry(
    tmp_path: Path, waits: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(execution_workspace, "workspace_mounted", lambda _mount: True)
    git = _FakeGit({_FETCHED: 1})

    start_branch_from_host_fetch(GitRepository(tmp_path, runner=git), str(tmp_path), _BRANCH, "next/_")

    assert git.steps == [*_FIRST_ROUND, *_FIRST_ROUND, "checkout"]
    assert waits == [5.0]


def test_an_error_that_stays_fails_after_three_attempts_with_the_text_of_git(waits: list[float]) -> None:
    git = _FakeGit({_FETCHED: 1000})

    with pytest.raises(RuntimeError) as failure:
        validate_mounted_workspace(GitRepository("/repo", runner=git), "/repo", _BRANCH)

    assert f"branch '{_BRANCH}' does not resolve in the mounted workspace" in str(failure.value)
    assert f"{_CONFIGURATION_ERROR} (3 attempts, waited 20s between them)" in str(failure.value)
    assert git.steps == _FIRST_ROUND * 3
    assert waits == [5.0, 15.0]


def test_a_missing_branch_fails_at_the_first_answer(waits: list[float]) -> None:
    git = _FakeGit({}, missing=(_FETCHED, _LOCAL))

    with pytest.raises(RuntimeError, match=f"does not resolve in the mounted workspace.*{_MISSING}$"):
        validate_mounted_workspace(GitRepository("/repo", runner=git), "/repo", _BRANCH)

    assert git.steps == [*_FIRST_ROUND, _LOCAL]
    assert waits == []


def test_a_branch_found_missing_on_the_second_attempt_is_not_tried_a_third_time(waits: list[float]) -> None:
    git = _FakeGit({_FETCHED: 1}, missing=(_FETCHED, _LOCAL))

    with pytest.raises(RuntimeError, match=f"{_MISSING}$"):
        validate_mounted_workspace(GitRepository("/repo", runner=git), "/repo", _BRANCH)

    assert git.steps == [*_FIRST_ROUND, *_FIRST_ROUND, _LOCAL]
    assert waits == [5.0]
