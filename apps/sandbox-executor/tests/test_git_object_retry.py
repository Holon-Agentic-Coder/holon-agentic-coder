from __future__ import annotations

import logging
import os
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import git_object_retry
from sandbox_executor.entrypoint import conflict_resolver_verify, review_loop_prepare
from sandbox_executor.git import GitCommandError, GitRepository, run_git
from sandbox_executor.git_object_retry import (
    UnreadableObjectCalledProcessError,
    git_subcommand,
    is_retry_safe,
    lasting_failure_note,
    unreadable_loose_object,
)
from sandbox_executor.git_repository import UnreadableObjectGitError

from tests.flow.helpers import _git

OBJECT_ID = "ce013625030ba8dba906f756967f9e9ca394464a"
SHA256_ID = "a" * 64
UNREADABLE = f"error: unable to open loose object {OBJECT_ID}: Permission denied\nfatal: unable to read {OBJECT_ID}\n"
NOTE = lasting_failure_note(OBJECT_ID, 4)
UNREADABLE_READ = subprocess.CompletedProcess(["git"], 128, "", UNREADABLE)
SUCCEEDED = subprocess.CompletedProcess(["git"], 0, "", "")


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []
    monkeypatch.setattr(git_object_retry, "wait_before_retry", recorded.append)
    return recorded


class ScriptedGit:
    def __init__(self, *outcomes: subprocess.CompletedProcess[str] | BaseException) -> None:
        self._outcomes = list(outcomes)
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(cmd), kwargs))
        outcome = self._outcomes.pop(0) if len(self._outcomes) > 1 else self._outcomes[0]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


@pytest.mark.parametrize(
    "stderr",
    [
        f"error: unable to open loose object {OBJECT_ID}: Permission denied",
        f"remote: error: unable to open loose object {OBJECT_ID}: Permission denied        ",
        f"error: unable to open loose object {SHA256_ID}: Permission denied",
        f"Cloning into 'tree'...\nerror: unable to open loose object {OBJECT_ID}: Permission denied\nfatal: bad",
    ],
)
def test_the_recorded_error_lines_name_the_object(stderr: str) -> None:
    assert unreadable_loose_object(128, stderr) in {OBJECT_ID, SHA256_ID}


@pytest.mark.parametrize(
    ("returncode", "stderr"),
    [
        (0, UNREADABLE),
        (128, f"error: unable to open loose object {OBJECT_ID}: No such file or directory"),
        (128, f"error: unable to open loose object {OBJECT_ID[:-1]}: Permission denied"),
        (128, f"error: unable to open loose object {OBJECT_ID}a: Permission denied"),
        (128, f"error: unable to open loose object {'b' * 63}: Permission denied"),
        (128, "error: open(.git/index.lock): Permission denied"),
        (128, "fatal: not a git repository (or any of the parent directories): .git"),
        (128, f"fatal: bad object {OBJECT_ID}"),
        (128, "fatal: Unable to create '.git/index.lock': File exists."),
        (1, "CONFLICT (content): Merge conflict in a.txt"),
        (128, "fatal: unable to access 'https://example.com/': Operation timed out"),
        (128, f"{UNREADABLE}{NOTE}"),
    ],
)
def test_every_other_git_failure_runs_once(
    returncode: int, stderr: str, waits: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert unreadable_loose_object(returncode, stderr) is None
    git = ScriptedGit(subprocess.CompletedProcess(["git"], returncode, "", stderr))
    monkeypatch.setattr(subprocess, "run", git)
    run_git(["fetch", "origin"], check=False)
    assert len(git.calls) == 1
    assert waits == []


@pytest.mark.parametrize(
    "command",
    [
        ["git", "clone", "--shared", "src", "dst"],
        ["git", "fetch", "origin"],
        ["git", "commit", "-m", "x"],
        ["git", "add", "-A"],
        ["git", "diff", "--name-only"],
        ["git", "log", "-1"],
        ["git", "show", "HEAD"],
        ["git", "status", "--porcelain"],
        ["git", "rev-parse", "HEAD"],
        ["git", "rev-list", "HEAD"],
        ["git", "cat-file", "-p", "HEAD"],
        ["git", "ls-tree", "HEAD"],
        ["git", "ls-files", "-z"],
        ["git", "merge-base", "a", "b"],
        ["git", "checkout", "--quiet", "--detach", "HEAD"],
        ["git", "-C", "repo", "-c", "safe.directory=/repo", "--no-pager", "show", "HEAD"],
        ["git", "--git-dir=/repo/.git", "--work-tree=/repo", "status"],
        ["git", "--git-dir", "/repo/.git", "--no-optional-locks", "rev-parse", "HEAD"],
    ],
)
def test_retry_safe_commands_are_listed(command: list[str]) -> None:
    assert is_retry_safe(command)


@pytest.mark.parametrize(
    "command",
    [
        ["git", "checkout", "main"],
        ["git", "checkout", "-b", "feature"],
        ["git", "merge", "main"],
        ["git", "rebase", "main"],
        ["git", "cherry-pick", "abc"],
        ["git", "pull"],
        ["git", "apply", "patch.diff"],
        ["git", "stash"],
        ["git", "reset", "--hard"],
        ["git", "push", "origin"],
        ["git", "remote", "remove", "origin"],
        ["git", "config", "user.name", "x"],
        ["git", "--unknown-option", "status"],
        ["git"],
        ["uv", "run", "task", "test"],
    ],
)
def test_unlisted_commands_run_once_even_with_the_matching_error(command: list[str], waits: list[float]) -> None:
    assert not is_retry_safe(command)
    git = ScriptedGit(UNREADABLE_READ)
    res = GitRepository("/repo", runner=git).run(command, check=False)
    assert len(git.calls) == 1
    assert waits == []
    assert NOTE not in res.stderr


def test_global_options_are_skipped_to_find_the_subcommand() -> None:
    assert git_subcommand(["git", "-C", "dir", "-c", "k=v=w", "fetch", "origin"]) == "fetch"
    assert git_subcommand(["fetch"]) is None
    assert not is_retry_safe(["status"])


def test_run_git_retries_a_transient_unreadable_object(
    waits: list[float], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    git = ScriptedGit(UNREADABLE_READ, subprocess.CompletedProcess(["git"], 0, "ok\n", ""))
    monkeypatch.setattr(subprocess, "run", git)
    with caplog.at_level(logging.WARNING, logger="sandbox_executor.git"):
        res = run_git(["fetch", "origin"])
    assert res.returncode == 0
    assert res.stdout == "ok\n"
    assert len(git.calls) == 2
    assert waits == [0.5]
    assert [record.getMessage() for record in caplog.records] == [
        f"retrying git fetch after unreadable object {OBJECT_ID} (attempt 1 of 4)"
    ]


def test_repository_runner_retries_a_transient_unreadable_object(waits: list[float]) -> None:
    git = ScriptedGit(UNREADABLE_READ, UNREADABLE_READ, SUCCEEDED)
    res = GitRepository("/repo", runner=git).run(["checkout", "--detach", "abc"])
    assert res.returncode == 0
    assert len(git.calls) == 3
    assert waits == [0.5, 1.0]


def test_run_git_lasting_failure_names_the_object_attempts_and_resume(
    waits: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    git = ScriptedGit(UNREADABLE_READ)
    monkeypatch.setattr(subprocess, "run", git)
    with pytest.raises(UnreadableObjectGitError) as exc_info:
        run_git(["clone", "src", "dst"])
    error = exc_info.value
    assert isinstance(error, GitCommandError)
    assert len(git.calls) == 4
    assert waits == [0.5, 1.0, 2.0]
    assert (error.object_id, error.attempts, error.returncode) == (OBJECT_ID, 4, 128)
    assert str(error).endswith(f"\n{NOTE}")
    assert "after 4 attempts" in str(error)
    assert "resumable" in str(error)


def test_run_git_lasting_failure_without_check_returns_the_note(
    waits: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(subprocess, "run", ScriptedGit(UNREADABLE_READ))
    res = run_git(["log", "-1"], check=False)
    assert res.returncode == 128
    assert res.stderr == f"{UNREADABLE.rstrip()}\n{NOTE}"


def test_runner_raising_called_process_error_keeps_its_type_and_shows_the_note(waits: list[float]) -> None:
    raised = subprocess.CalledProcessError(128, ["git", "fetch"], output="", stderr=UNREADABLE)
    git = ScriptedGit(raised)
    with pytest.raises(UnreadableObjectCalledProcessError) as exc_info:
        GitRepository("/repo", runner=git).run(["fetch", "origin"])
    assert len(git.calls) == 4
    assert isinstance(exc_info.value, subprocess.CalledProcessError)
    assert exc_info.value.returncode == 128
    assert str(exc_info.value).endswith(NOTE)
    assert OBJECT_ID in str(exc_info.value)


def test_runner_raising_git_command_error_becomes_the_unreadable_subclass(waits: list[float]) -> None:
    git = ScriptedGit(GitCommandError(128, "show HEAD", UNREADABLE.strip()))
    with pytest.raises(UnreadableObjectGitError) as exc_info:
        GitRepository("/repo", runner=git).run(["show", "HEAD"])
    assert len(git.calls) == 4
    assert exc_info.value.stderr.endswith(NOTE)


def test_runner_raising_another_error_is_raised_unchanged(waits: list[float]) -> None:
    raised = subprocess.CalledProcessError(1, ["git", "merge"], stderr="CONFLICT")
    git = ScriptedGit(raised)
    with pytest.raises(subprocess.CalledProcessError) as exc_info:
        GitRepository("/repo", runner=git).run(["fetch", "origin"])
    assert exc_info.value is raised
    assert len(git.calls) == 1


@pytest.mark.parametrize("run_cmd", [review_loop_prepare.run_cmd, conflict_resolver_verify.run_cmd])
def test_stage_command_runners_retry_a_transient_unreadable_object(
    run_cmd: Callable[..., subprocess.CompletedProcess[str]], waits: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    git = ScriptedGit(UNREADABLE_READ, SUCCEEDED)
    monkeypatch.setattr(subprocess, "run", git)
    assert run_cmd(["git", "rev-parse", "HEAD"], cwd="/repo").returncode == 0
    assert len(git.calls) == 2
    assert waits == [0.5]


def test_repository_runner_lasting_failure_without_check_returns_the_note(waits: list[float]) -> None:
    res = GitRepository("/repo", runner=ScriptedGit(UNREADABLE_READ)).run(["status"], check=False)
    assert res.stderr.endswith(NOTE)


def test_output_already_annotated_by_an_inner_runner_is_not_retried_again(waits: list[float]) -> None:
    git = ScriptedGit(subprocess.CompletedProcess(["git"], 128, "", f"{UNREADABLE}{NOTE}"))
    res = GitRepository("/repo", runner=git).run(["fetch", "origin"], check=False)
    assert len(git.calls) == 1
    assert waits == []
    assert res.stderr.count(NOTE) == 1


def test_runner_without_timeout_is_called_once_without_it() -> None:
    calls: list[tuple[list[str], str | None, bool, Any]] = []

    def runner(cmd: list[str], cwd: str | None = None, check: bool = True, env: Any = None) -> Any:
        calls.append((cmd, cwd, check, env))
        return SUCCEEDED

    GitRepository("/repo", runner=runner).run(["status"], timeout=30)
    assert calls == [(["git", "status"], "/repo", True, None)]


def test_runner_with_a_timeout_parameter_receives_it() -> None:
    received: list[Any] = []

    def with_timeout(cmd: list[str], cwd: str, check: bool, env: Any, timeout: int | None) -> Any:
        received.append(timeout)
        return SUCCEEDED

    GitRepository("/repo", runner=with_timeout).run(["status"], timeout=30)
    assert received == [30]


def test_keyword_forwarding_runner_is_called_once_without_timeout() -> None:
    forwarded: list[dict[str, Any]] = []

    def forwarding(cmd: list[str], **kwargs: Any) -> Any:
        forwarded.append(kwargs)
        return SUCCEEDED

    GitRepository("/repo", runner=forwarding).run(["status"], timeout=45)
    assert forwarded == [{"cwd": "/repo", "check": True, "env": None}]


def test_runner_whose_own_type_error_is_not_masked_by_a_second_call() -> None:
    git = ScriptedGit(TypeError("bug inside the runner"))
    with pytest.raises(TypeError, match="bug inside the runner"):
        GitRepository("/repo", runner=git).run(["status"])
    assert len(git.calls) == 1


@pytest.fixture
def source_repo(tmp_path: Path) -> Path:
    source = tmp_path / "source"
    source.mkdir()
    _git(source, "init", "-q", "-b", "main")
    (source / "a.txt").write_text("hello\n", encoding="utf-8")
    _git(source, "add", "a.txt")
    _git(source, "commit", "-q", "-m", "one")
    return source


def _loose_object(repo: Path, object_id: str) -> Path:
    return repo / ".git" / "objects" / object_id[:2] / object_id[2:]


@pytest.fixture
def readable_after_first_wait(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[Path], list[float]]]:
    blocked: list[Path] = []
    recorded: list[float] = []

    def restore_after_wait(seconds: float) -> None:
        recorded.append(seconds)
        for path in blocked:
            path.chmod(0o444)

    def block(path: Path) -> list[float]:
        path.chmod(0o000)
        blocked.append(path)
        return recorded

    monkeypatch.setattr(git_object_retry, "wait_before_retry", restore_after_wait)
    try:
        yield block
    finally:
        for path in blocked:
            path.chmod(0o444)


# why: root reads a mode-000 file, so the Permission denied error cannot be produced
@pytest.mark.skipif(os.geteuid() == 0, reason="root can read a mode-000 loose object")
@pytest.mark.parametrize("object_kind", ["HEAD", "HEAD^{tree}"])
def test_real_repository_detached_checkout_completes_once_the_object_is_readable(
    source_repo: Path, tmp_path: Path, object_kind: str, readable_after_first_wait: Callable[[Path], list[float]]
) -> None:
    tree = tmp_path / "copy"
    run_git(["clone", "--quiet", "--shared", "--no-checkout", str(source_repo), str(tree)])
    head = _git(source_repo, "rev-parse", "HEAD").strip()
    recorded = readable_after_first_wait(
        _loose_object(source_repo, _git(source_repo, "rev-parse", object_kind).strip())
    )
    run_git(["checkout", "--quiet", "--detach", head], cwd=str(tree))
    assert recorded == [0.5]
    assert _git(tree, "rev-parse", "HEAD").strip() == head
    assert _git(tree, "status", "--porcelain").strip() == ""
    assert (tree / "a.txt").read_text(encoding="utf-8") == "hello\n"


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read a mode-000 loose object")
def test_real_repository_clone_leaves_nothing_behind_and_completes(
    source_repo: Path, tmp_path: Path, readable_after_first_wait: Callable[[Path], list[float]]
) -> None:
    tree = tmp_path / "copy"
    head = _git(source_repo, "rev-parse", "HEAD").strip()
    recorded = readable_after_first_wait(_loose_object(source_repo, head))
    run_git(["clone", "--quiet", "--shared", "--no-checkout", str(source_repo), str(tree)])
    assert recorded == [0.5]
    assert _git(tree, "rev-parse", "HEAD").strip() == head
    assert _git(tree, "fsck", "--connectivity-only").strip() == ""


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read a mode-000 loose object")
@pytest.mark.parametrize(
    "command",
    [
        ["-C", "{target}", "fetch", "--quiet", "--no-tags", "{source}", "+refs/heads/main:refs/heads/fetched"],
        ["-C", "{source}", "cat-file", "-p", "{head}"],
        ["-C", "{source}", "log", "-1", "{head}"],
    ],
)
def test_real_repository_reads_complete_once_the_object_is_readable(
    source_repo: Path,
    tmp_path: Path,
    command: list[str],
    readable_after_first_wait: Callable[[Path], list[float]],
) -> None:
    head = _git(source_repo, "rev-parse", "HEAD").strip()
    target = tmp_path / "target"
    target.mkdir()
    _git(target, "init", "-q")
    recorded = readable_after_first_wait(_loose_object(source_repo, head))
    res = run_git([part.format(source=source_repo, target=target, head=head) for part in command])
    assert res.returncode == 0
    assert recorded == [0.5]
