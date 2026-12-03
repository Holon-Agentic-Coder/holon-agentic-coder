import subprocess
from unittest.mock import patch

import pytest
from sandbox_executor.git import GitCommandError, run_git


def test_git_command_error_inherits_from_runtime_error() -> None:
    assert issubclass(GitCommandError, RuntimeError)
    completed = subprocess.CompletedProcess(
        args=["git", "status"],
        returncode=128,
        stdout="",
        stderr="fatal: not a git repository",
    )
    with (
        patch("sandbox_executor.git.subprocess.run", return_value=completed),
        pytest.raises(RuntimeError) as exc_info,
    ):
        run_git(["status"], check=True)

    err = exc_info.value
    assert isinstance(err, GitCommandError)
    assert err.returncode == 128
    assert err.cmd == "status"
    assert err.stderr == "fatal: not a git repository"
    assert str(err) == "Git command failed with exit code 128: git status\nfatal: not a git repository"


def test_git_command_error_redacts_secrets_in_cmd_stderr_and_message() -> None:
    provider_token = "ghp_" + "X" * 36
    flag_secret = "super-secret-flag-value"
    url_password = "embedded-url-password"
    remote_url = f"https://alice:{url_password}@example.com/org/repo.git"
    args = ["push", remote_url, "--token", flag_secret]
    raw_stderr = f"fatal: authentication failed for {remote_url} using {provider_token}\n"
    completed = subprocess.CompletedProcess(
        args=["git", *args],
        returncode=1,
        stdout="",
        stderr=raw_stderr,
    )

    with (
        patch("sandbox_executor.git.subprocess.run", return_value=completed),
        pytest.raises(GitCommandError) as exc_info,
    ):
        run_git(args, check=True)

    err = exc_info.value
    assert err.returncode == 1
    for secret in (provider_token, flag_secret, url_password):
        assert secret not in err.cmd
        assert secret not in err.stderr
        assert secret not in str(err)
    assert "*******" in err.cmd
    assert "*******" in err.stderr
    assert str(err) == f"Git command failed with exit code 1: git {err.cmd}\n{err.stderr}"


def test_git_command_error_falls_back_to_redacted_stdout_when_stderr_empty() -> None:
    provider_token = "ghp_" + "Y" * 36
    completed = subprocess.CompletedProcess(
        args=["git", "fetch", "origin"],
        returncode=2,
        stdout=f"remote error with {provider_token}\n",
        stderr="   ",
    )

    with (
        patch("sandbox_executor.git.subprocess.run", return_value=completed),
        pytest.raises(GitCommandError) as exc_info,
    ):
        run_git(["fetch", "origin"], check=True)

    err = exc_info.value
    assert err.returncode == 2
    assert err.cmd == "fetch origin"
    assert err.stderr == "remote error with *******"
    assert provider_token not in err.stderr
    assert provider_token not in str(err)


def test_run_git_check_false_returns_completed_process_without_raising() -> None:
    completed = subprocess.CompletedProcess(
        args=["git", "rev-parse", "--verify", "missing"],
        returncode=128,
        stdout="",
        stderr="fatal: Needed a single revision",
    )

    with patch("sandbox_executor.git.subprocess.run", return_value=completed):
        res = run_git(["rev-parse", "--verify", "missing"], check=False)

    assert res is completed
    assert res.returncode == 128
