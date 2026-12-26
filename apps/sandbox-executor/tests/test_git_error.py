import subprocess

import pytest
from sandbox_executor import git as git_module
from sandbox_executor import git_object_retry
from sandbox_executor.git import GitCommandError, run_git
from sandbox_executor.git_repository import UnreadableObjectGitError

from tests.leak_assertions import assert_no_fragment, make_gh_probe, make_probe


def test_git_command_error_inherits_from_runtime_error(monkeypatch: pytest.MonkeyPatch) -> None:
    assert issubclass(GitCommandError, RuntimeError)
    completed = subprocess.CompletedProcess(
        args=["git", "status"],
        returncode=128,
        stdout="",
        stderr="fatal: not a git repository",
    )
    monkeypatch.setattr(git_module.subprocess, "run", lambda *_args, **_kwargs: completed)
    with pytest.raises(RuntimeError) as exc_info:
        run_git(["status"], check=True)

    err = exc_info.value
    assert isinstance(err, GitCommandError)
    assert err.returncode == 128
    assert err.cmd == "status"
    assert err.stderr == "fatal: not a git repository"
    assert str(err) == "Git command failed with exit code 128: git status\nfatal: not a git repository"


def test_git_command_error_redacts_secrets_in_cmd_stderr_and_message(monkeypatch: pytest.MonkeyPatch) -> None:
    # why: neutral names and runtime probes keep CodeQL from tracing test values into git.py's log sink.
    gh_probe = make_gh_probe()
    flag_probe = make_probe("f")
    url_probe = make_probe("u")
    remote_url = f"https://alice:{url_probe}@example.com/org/repo.git"
    args = ["push", remote_url, "--token", flag_probe]
    raw_stderr = f"fatal: authentication failed for {remote_url} using {gh_probe}\n"
    completed = subprocess.CompletedProcess(
        args=["git", *args],
        returncode=1,
        stdout="",
        stderr=raw_stderr,
    )

    monkeypatch.setattr(git_module.subprocess, "run", lambda *_args, **_kwargs: completed)
    with pytest.raises(GitCommandError) as exc_info:
        run_git(args, check=True)

    err = exc_info.value
    assert err.returncode == 1
    for probe in (gh_probe, flag_probe, url_probe):
        assert_no_fragment(err.cmd, probe)
        assert_no_fragment(err.stderr, probe)
        assert_no_fragment(str(err), probe)
    assert "*******" in err.cmd
    assert "*******" in err.stderr
    assert str(err) == f"Git command failed with exit code 1: git {err.cmd}\n{err.stderr}"


def test_git_command_error_falls_back_to_redacted_stdout_when_stderr_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    gh_probe = make_gh_probe()
    completed = subprocess.CompletedProcess(
        args=["git", "fetch", "origin"],
        returncode=2,
        stdout=f"remote error with {gh_probe}\n",
        stderr="   ",
    )

    monkeypatch.setattr(git_module.subprocess, "run", lambda *_args, **_kwargs: completed)
    with pytest.raises(GitCommandError) as exc_info:
        run_git(["fetch", "origin"], check=True)

    err = exc_info.value
    assert err.returncode == 2
    assert err.cmd == "fetch origin"
    assert err.stderr == "remote error with *******"
    assert_no_fragment(err.stderr, gh_probe)
    assert_no_fragment(str(err), gh_probe)


def test_run_git_check_false_returns_completed_process_without_raising(monkeypatch: pytest.MonkeyPatch) -> None:
    completed = subprocess.CompletedProcess(
        args=["git", "rev-parse", "--verify", "missing"],
        returncode=128,
        stdout="",
        stderr="fatal: Needed a single revision",
    )

    monkeypatch.setattr(git_module.subprocess, "run", lambda *_args, **_kwargs: completed)
    res = run_git(["rev-parse", "--verify", "missing"], check=False)

    assert res is completed
    assert res.returncode == 128


def test_unreadable_object_error_message_puts_the_note_before_the_output(monkeypatch: pytest.MonkeyPatch) -> None:
    object_id = "ce013625030ba8dba906f756967f9e9ca394464a"
    stderr = f"error: unable to open loose object {object_id}: Permission denied\n"
    completed = subprocess.CompletedProcess(args=["git", "fetch"], returncode=128, stdout="", stderr=stderr)
    monkeypatch.setattr(git_module.subprocess, "run", lambda *_args, **_kwargs: completed)
    monkeypatch.setattr(git_object_retry, "wait_before_retry", lambda _seconds: None)
    monkeypatch.setattr(git_object_retry, "retry_wait_budget", git_object_retry.WaitBudget())
    with pytest.raises(UnreadableObjectGitError) as exc_info:
        run_git(["log", "-1"], check=True)
    assert str(exc_info.value) == (
        f"git could not read object {object_id} after 7 attempts (waited 31.5s); "
        "the flow is resumable once the object is readable\n"
        "Git command failed with exit code 128: git log -1\n"
        f"error: unable to open loose object {object_id}: Permission denied"
    )
