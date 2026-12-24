from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.github_token import GhCli

ARGV = ["gh", "api", "user"]


def _recording_run(calls: list[dict[str, Any]], returncode: int = 0, stdout: str = "out") -> Any:
    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append({"argv": argv, **kwargs})
        return subprocess.CompletedProcess(argv, returncode, stdout, "")

    return fake_run


def _raising_run(error: BaseException) -> Any:
    def fake_run(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise error

    return fake_run


def test_gh_runs_in_the_repo_with_the_proxy_overlay_and_docker_hints_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setenv("HOLON_GH_CLI_CARRIED", "kept")
    monkeypatch.setattr(subprocess, "run", _recording_run(calls))

    output = GhCli(7.5).stdout(ARGV, str(tmp_path), {"HTTPS_PROXY": "http://proxy:3128"})

    assert output == "out"
    [call] = calls
    assert call["argv"] == ARGV
    assert call["cwd"] == str(tmp_path)
    assert call["timeout"] == 7.5
    assert call["capture_output"] is True
    assert call["text"] is True
    assert call["check"] is False
    assert call["env"]["HTTPS_PROXY"] == "http://proxy:3128"
    assert call["env"]["DOCKER_CLI_HINTS"] == "false"
    assert call["env"]["HOLON_GH_CLI_CARRIED"] == "kept"


def test_gh_without_a_repo_or_proxy_runs_in_the_current_directory(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(subprocess, "run", _recording_run(calls))

    GhCli(1.0)(ARGV)

    [call] = calls
    assert call["cwd"] is None
    assert call["env"]["DOCKER_CLI_HINTS"] == "false"


def test_a_non_zero_gh_exit_gives_no_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", _recording_run([], returncode=1))

    assert GhCli(1.0).stdout(ARGV) is None


@pytest.mark.parametrize(
    "error",
    [
        FileNotFoundError("gh"),
        subprocess.TimeoutExpired(ARGV, 1.0),
        ValueError("embedded null byte"),
    ],
    ids=["missing", "timed-out", "unencodable"],
)
def test_a_gh_that_cannot_run_gives_no_answer(error: BaseException, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", _raising_run(error))

    assert GhCli(1.0).stdout(ARGV) is None


def test_a_real_child_process_runs_under_the_composed_gh_environment(tmp_path: Path) -> None:
    report = "import os; print(os.environ['HTTPS_PROXY'], os.environ['DOCKER_CLI_HINTS'], os.getcwd())"

    output = GhCli(30.0).stdout([sys.executable, "-c", report], str(tmp_path), {"HTTPS_PROXY": "http://proxy:3128"})

    assert output is not None
    proxy, hints, cwd = output.split()
    assert proxy == "http://proxy:3128"
    assert hints == "false"
    assert Path(cwd).resolve() == tmp_path.resolve()


def test_the_shared_runner_waits_out_a_rate_limit_refusal_and_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    from sandbox_executor import github_rate_limit_wait

    now, reset = 1_800_000_000.0, 1_800_000_100
    slept: list[float] = []
    monkeypatch.setattr(
        github_rate_limit_wait, "default_clock", github_rate_limit_wait.RateLimitClock(lambda: now, slept.append)
    )
    refusal = "gh: API rate limit exceeded for user ID 1. (HTTP 403)"
    headers = f"X-Ratelimit-Remaining: 0\r\nX-Ratelimit-Reset: {reset}\r\nX-Ratelimit-Resource: core\r\n"
    answers = [(1, "", refusal), (1, headers, refusal), (0, "out", "")]
    calls: list[list[str]] = []

    def scripted_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        returncode, stdout, stderr = answers.pop(0)
        return subprocess.CompletedProcess(argv, returncode, stdout, stderr)

    monkeypatch.setattr(subprocess, "run", scripted_run)

    assert GhCli(1.0).stdout(ARGV) == "out"
    assert calls == [ARGV, ["gh", "api", "--include", "user"], ARGV]
    assert slept == [102.0]
