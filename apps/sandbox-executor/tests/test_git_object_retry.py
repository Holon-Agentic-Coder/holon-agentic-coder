from __future__ import annotations

import functools
import logging
import os
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import git_object_retry
from sandbox_executor.entrypoint import conflict_resolver_verify, review_loop_prepare
from sandbox_executor.git import GitCommandError, GitRepository, run_git
from sandbox_executor.git_hook_reach import CONFIGURED_PROGRAMS_READ
from sandbox_executor.git_missing_object import missing_object_id, missing_object_note, remote_missing_object_note
from sandbox_executor.git_object_retry import (
    UnreadableObjectCalledProcessError,
    WaitBudget,
    git_subcommand,
    lasting_failure_note,
    run_with_object_retry,
    unreadable_loose_object,
)
from sandbox_executor.git_repository import UnreadableObjectGitError
from sandbox_executor.git_retry_proof import COMMIT_MESSAGE_READ, NEWEST_HEAD_REFLOG_ENTRY_READ, READ_IN_ANOTHER_PLACE
from sandbox_executor.git_retry_record import REPOSITORY_PLACES_READ, WORK_TREE_LISTING_UNDER, WORK_TREE_ROOT_READ
from sandbox_executor.git_retry_state import clone_destination, split_global_options

OBJECT_ID = "ce013625030ba8dba906f756967f9e9ca394464a"
SHA256_ID = "a" * 64
UNREADABLE = f"error: unable to open loose object {OBJECT_ID}: Permission denied\nfatal: unable to read {OBJECT_ID}\n"
NOTE = lasting_failure_note(OBJECT_ID, 4)
UNREADABLE_READ = subprocess.CompletedProcess(["git"], 128, "", UNREADABLE)
SUCCEEDED = subprocess.CompletedProcess(["git"], 0, "", "")

PLACES = " ".join(REPOSITORY_PLACES_READ)
WORK_TREE_ROOT = " ".join(WORK_TREE_ROOT_READ)
WORK_TREE = " ".join(WORK_TREE_LISTING_UNDER)
CONFIGURED_PROGRAMS = " ".join(CONFIGURED_PROGRAMS_READ)
OLD_HEAD = "1" * 40
NEW_HEAD = "2" * 40
REFLOG = " ".join(NEWEST_HEAD_REFLOG_ENTRY_READ)
PARENTS_OF_OLD_HEAD = f"rev-list --parents -n 1 {OLD_HEAD}"
PARENTS_OF_NEW_HEAD = f"rev-list --parents -n 1 {NEW_HEAD}"
MESSAGE_OF_NEW_HEAD = " ".join([*COMMIT_MESSAGE_READ, NEW_HEAD])
TREE_OF_OLD_HEAD = f"ls-tree -r -z {OLD_HEAD}"
TREE_OF_NEW_HEAD = f"ls-tree -r -z {NEW_HEAD}"
PROOF_READS = frozenset(
    {
        PLACES,
        WORK_TREE_ROOT,
        WORK_TREE,
        CONFIGURED_PROGRAMS,
        REFLOG,
        PARENTS_OF_OLD_HEAD,
        PARENTS_OF_NEW_HEAD,
        MESSAGE_OF_NEW_HEAD,
        TREE_OF_OLD_HEAD,
        TREE_OF_NEW_HEAD,
    }
)


read = functools.partial(subprocess.CompletedProcess, ["git"])


MAIN = "refs/heads/main"


@dataclass(frozen=True)
class Stored:
    head: str = ""
    index: str = ""
    packed_refs: str = ""


@pytest.fixture(autouse=True)
def fresh_wait_budget(monkeypatch: pytest.MonkeyPatch) -> WaitBudget:
    budget = WaitBudget()
    monkeypatch.setattr(git_object_retry, "retry_wait_budget", budget)
    return budget


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []
    monkeypatch.setattr(git_object_retry, "wait_before_retry", recorded.append)
    return recorded


Scripted = subprocess.CompletedProcess[str] | BaseException | Stored


class ScriptedGit:
    git_dir: Path

    def __init__(self, *outcomes: Scripted, probes: dict[str, list[Scripted]] | None = None) -> None:
        self._outcomes = list(outcomes)
        self._probes = probes or {}
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self.runs: list[list[str]] = []

    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(cmd), kwargs))
        split = split_global_options(cmd)
        arguments = split.arguments if split else []
        told_before_paths = arguments[: arguments.index("--") + 1] if "--" in arguments else arguments
        key = " ".join([split.subcommand, *told_before_paths]) if split else ""
        if key in PROOF_READS:
            defaults = {
                PLACES: Stored(),
                WORK_TREE_ROOT: read(0, f"{self.git_dir}\n"),
                CONFIGURED_PROGRAMS: read(1, ""),
            }
            return self._next(self._probes.get(key, [defaults.get(key, read(0, ""))]))
        self.runs.append(list(cmd))
        return self._next(self._outcomes)

    def _next(self, outcomes: list[Scripted]) -> subprocess.CompletedProcess[str]:
        outcome = outcomes.pop(0) if len(outcomes) > 1 else outcomes[0]
        if isinstance(outcome, BaseException):
            raise outcome
        return self._places_of(outcome) if isinstance(outcome, Stored) else outcome

    def _places_of(self, stored: Stored) -> subprocess.CompletedProcess[str]:
        is_on_main = not stored.head or f"{stored.head} {MAIN}\n" in stored.packed_refs
        files = {
            "HEAD": f"ref: {MAIN}" if is_on_main else stored.head,
            "packed-refs": stored.packed_refs,
        }
        for name, content in files.items():
            (self.git_dir / name).write_text(content, encoding="utf-8")
        index_path = self.git_dir / "index"
        if stored.index:
            index_path.write_text(stored.index, encoding="utf-8")
        elif index_path.exists():
            index_path.unlink()
        answered_absolute = [str(self.git_dir / place) for place in ("hooks", "", "", "index", "objects")]
        lines = ["false", "true", "files", "sha1", "hooks", *answered_absolute, "", *filter(None, [stored.head])]
        return read(0 if stored.head else 1, "".join(f"{line}\n" for line in lines))


@pytest.fixture(autouse=True)
def scripted_git_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    git_dir = tmp_path / "scripted-git-dir"
    git_dir.mkdir()
    monkeypatch.setattr(ScriptedGit, "git_dir", git_dir, raising=False)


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
        (128, f"{NOTE}\n{UNREADABLE}"),
    ],
)
def test_every_other_git_failure_runs_once(
    returncode: int, stderr: str, waits: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert unreadable_loose_object(returncode, stderr) is None
    git = ScriptedGit(subprocess.CompletedProcess(["git"], returncode, "", stderr))
    monkeypatch.setattr(subprocess, "run", git)
    run_git(["fetch", "origin"], check=False)
    assert len(git.runs) == 1
    assert waits == []


@pytest.mark.parametrize(
    "command",
    [
        ["git", "clone", "--shared", "src", "dst"],
        ["git", "fetch", "origin"],
        ["git", "commit", "-m", "x"],
        ["git", "add", "a.txt"],
        ["git", "diff", "--name-only"],
        ["git", "diff-tree", "-r", "HEAD"],
        ["git", "archive", "--format=tar", "HEAD"],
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
def test_retry_safe_commands_are_listed(command: list[str], waits: list[float], tmp_path: Path) -> None:
    git = ScriptedGit(UNREADABLE_READ, SUCCEEDED)
    assert GitRepository(str(tmp_path / "missing-repo"), runner=git).run(command).returncode == 0
    assert git.runs == [command, command]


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
    ],
)
def test_unlisted_git_commands_run_once_and_still_carry_the_note_first(
    command: list[str], waits: list[float], tmp_path: Path
) -> None:
    repo = str(tmp_path / "missing-repo")
    git = ScriptedGit(UNREADABLE_READ)
    res = GitRepository(repo, runner=git).run(command, check=False)
    assert len(git.calls) == 1
    assert waits == []
    note = res.stderr.splitlines()[0]
    assert note.startswith(lasting_failure_note(OBJECT_ID, 1))
    assert note.endswith("is not on the retry list")


def test_a_command_that_is_not_git_gets_no_note(waits: list[float]) -> None:
    retried = run_with_object_retry(["uv", "run", "task", "test"], lambda: UNREADABLE_READ)
    assert (retried.attempts, retried.note()) == (1, "")


def test_merge_outside_the_retry_list_names_the_reason() -> None:
    retried = run_with_object_retry(["git", "merge", "main"], lambda: UNREADABLE_READ)
    assert retried.attempts == 1
    assert retried.note() == f"{lasting_failure_note(OBJECT_ID, 1)}; not run again: git merge is not on the retry list"


def test_global_options_are_skipped_to_find_the_subcommand() -> None:
    assert git_subcommand(["git", "-C", "dir", "-c", "k=v=w", "fetch", "origin"]) == "fetch"
    assert git_subcommand(["fetch"]) is None


def test_run_git_retries_a_transient_unreadable_object(
    waits: list[float], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    git = ScriptedGit(UNREADABLE_READ, subprocess.CompletedProcess(["git"], 0, "ok\n", ""))
    monkeypatch.setattr(subprocess, "run", git)
    with caplog.at_level(logging.WARNING, logger="sandbox_executor.git"):
        res = run_git(["fetch", "origin"], cwd="/repo")
    assert res.returncode == 0
    assert res.stdout == "ok\n"
    assert len(git.runs) == 2
    assert waits == [0.5]
    assert {kwargs["cwd"] for _cmd, kwargs in git.calls} == {"/repo"}
    assert [record.getMessage() for record in caplog.records] == [
        f"retrying git fetch after unreadable object {OBJECT_ID} (attempt 1 of 4)"
    ]


def test_repository_runner_retries_a_transient_unreadable_object(waits: list[float], tmp_path: Path) -> None:
    repo = str(tmp_path / "missing-repo")
    git = ScriptedGit(UNREADABLE_READ, UNREADABLE_READ, SUCCEEDED)
    res = GitRepository(repo, runner=git).run(["checkout", "--detach", "abc"])
    assert res.returncode == 0
    assert len(git.runs) == 3
    assert waits == [0.5, 1.0]


def test_repository_runner_reads_the_proof_through_its_runner_without_check(waits: list[float], tmp_path: Path) -> None:
    repo = str(tmp_path / "missing-repo")
    git = ScriptedGit(UNREADABLE_READ, SUCCEEDED)
    GitRepository(repo, runner=git).run(["-c", f"safe.directory={repo}", "add", "a.txt"])
    probes = [(cmd, kwargs) for cmd, kwargs in git.calls if cmd not in git.runs]
    assert probes
    assert all(cmd[:3] == ["git", "-c", f"safe.directory={repo}"] for cmd, _kwargs in probes)
    assert all(kwargs["check"] is False and kwargs["cwd"] == repo for _cmd, kwargs in probes)


def test_run_git_lasting_failure_puts_the_note_first(
    tmp_path: Path, waits: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    git = ScriptedGit(UNREADABLE_READ)
    monkeypatch.setattr(subprocess, "run", git)
    with pytest.raises(UnreadableObjectGitError) as exc_info:
        run_git(["clone", "src", "dst"], cwd=str(tmp_path))
    error = exc_info.value
    assert isinstance(error, GitCommandError)
    assert len(git.runs) == 4
    assert waits == [0.5, 1.0, 2.0]
    assert (error.object_id, error.attempts, error.returncode) == (OBJECT_ID, 4, 128)
    assert str(error).startswith(f"{NOTE}\nGit command failed with exit code 128: git clone src dst\n")
    assert error.stderr.startswith(f"{NOTE}\nerror: unable to open loose object")


def test_run_git_lasting_failure_without_check_returns_the_note_first(
    waits: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(subprocess, "run", ScriptedGit(UNREADABLE_READ))
    res = run_git(["log", "-1"], check=False)
    assert res.returncode == 128
    assert res.stderr == f"{NOTE}\n{UNREADABLE.strip()}"


def test_runner_raising_called_process_error_keeps_its_type_and_shows_the_note_first(
    waits: list[float], tmp_path: Path
) -> None:
    repo = str(tmp_path / "missing-repo")
    raised = subprocess.CalledProcessError(128, ["git", "fetch"], output="", stderr=UNREADABLE)
    git = ScriptedGit(raised)
    with pytest.raises(UnreadableObjectCalledProcessError) as exc_info:
        GitRepository(repo, runner=git).run(["fetch", "origin"])
    assert len(git.runs) == 4
    assert isinstance(exc_info.value, subprocess.CalledProcessError)
    assert exc_info.value.returncode == 128
    assert str(exc_info.value).startswith(f"{NOTE}\nCommand '['git', 'fetch']' returned non-zero exit status 128.\n")
    assert exc_info.value.stderr.startswith(NOTE)


def test_runner_raising_git_command_error_becomes_the_unreadable_subclass(waits: list[float], tmp_path: Path) -> None:
    repo = str(tmp_path / "missing-repo")
    git = ScriptedGit(GitCommandError(128, "show HEAD", UNREADABLE.strip()))
    with pytest.raises(UnreadableObjectGitError) as exc_info:
        GitRepository(repo, runner=git).run(["show", "HEAD"])
    assert len(git.runs) == 4
    assert exc_info.value.stderr.startswith(NOTE)
    assert str(exc_info.value).startswith(f"{NOTE}\nGit command failed")


@pytest.mark.parametrize("error_type", ["git", "called_process"])
def test_the_first_500_characters_of_a_long_error_name_the_object_and_resumable(
    error_type: str, waits: list[float], tmp_path: Path
) -> None:
    repo = str(tmp_path / "missing-repo")
    long_output = "warning: something unrelated\n" * 100 + UNREADABLE
    raised: BaseException = (
        GitCommandError(128, "fetch origin", long_output)
        if error_type == "git"
        else subprocess.CalledProcessError(128, ["git", "fetch", "origin"], stderr=long_output)
    )
    with pytest.raises((UnreadableObjectGitError, UnreadableObjectCalledProcessError)) as exc_info:
        GitRepository(repo, runner=ScriptedGit(raised)).run(["fetch", "origin"])
    head = str(exc_info.value)[:500]
    assert OBJECT_ID in head
    assert "resumable" in head


def test_runner_raising_another_error_is_raised_unchanged(waits: list[float], tmp_path: Path) -> None:
    repo = str(tmp_path / "missing-repo")
    raised = subprocess.CalledProcessError(1, ["git", "merge"], stderr="CONFLICT")
    git = ScriptedGit(raised)
    with pytest.raises(subprocess.CalledProcessError) as exc_info:
        GitRepository(repo, runner=git).run(["fetch", "origin"])
    assert exc_info.value is raised
    assert len(git.runs) == 1


@pytest.mark.parametrize("run_cmd", [review_loop_prepare.run_cmd, conflict_resolver_verify.run_cmd])
def test_stage_command_runners_retry_a_transient_unreadable_object(
    run_cmd: Callable[..., subprocess.CompletedProcess[str]], waits: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    git = ScriptedGit(UNREADABLE_READ, SUCCEEDED)
    monkeypatch.setattr(subprocess, "run", git)
    assert run_cmd(["git", "rev-parse", "HEAD"], cwd="/repo").returncode == 0
    assert len(git.runs) == 2
    assert waits == [0.5]


def test_repository_runner_lasting_failure_without_check_returns_the_note_first(
    waits: list[float], tmp_path: Path
) -> None:
    repo = str(tmp_path / "missing-repo")
    res = GitRepository(repo, runner=ScriptedGit(UNREADABLE_READ)).run(["status"], check=False)
    assert res.stderr.startswith(f"{NOTE}\n")


def test_output_already_annotated_by_an_inner_runner_is_not_retried_again(waits: list[float], tmp_path: Path) -> None:
    repo = str(tmp_path / "missing-repo")
    git = ScriptedGit(subprocess.CompletedProcess(["git"], 128, "", f"{NOTE}\n{UNREADABLE}"))
    res = GitRepository(repo, runner=git).run(["fetch", "origin"], check=False)
    assert len(git.runs) == 1
    assert waits == []
    assert res.stderr.count(NOTE) == 1


def newest_reflog_entry(parents: str, subject: str, commit: str = NEW_HEAD) -> list[Any]:
    return [read(0, f"{commit}\0{parents}\0{subject}\n")]


def moved_head(*reflog_entry: str) -> dict[str, list[Any]]:
    reflog = newest_reflog_entry(*reflog_entry) if reflog_entry else [read(0, "")]
    return {PLACES: [Stored(OLD_HEAD), Stored(NEW_HEAD)], REFLOG: reflog}


@pytest.mark.parametrize(
    ("command", "probes"),
    [
        (["add", "a.txt"], {PLACES: [Stored(index="100644 abc 0\ta.txt\n")]}),
        (["fetch", "origin"], {PLACES: [Stored(OLD_HEAD, packed_refs=f"{OLD_HEAD} refs/heads/main\n")]}),
        (
            ["checkout", "--detach", "abc"],
            {PLACES: [Stored(OLD_HEAD, index="100644 abc 0\ta.txt\n")], WORK_TREE: [read(0, "b.txt\0")]},
        ),
        (["commit", "-m", "x"], {PLACES: [Stored(OLD_HEAD)]}),
    ],
)
def test_a_writer_whose_proof_is_unchanged_is_run_again(
    command: list[str], probes: dict[str, list[Any]], waits: list[float], tmp_path: Path
) -> None:
    repo = str(tmp_path / "missing-repo")
    git = ScriptedGit(UNREADABLE_READ, SUCCEEDED, probes=probes)
    assert GitRepository(repo, runner=git).run(command).returncode == 0
    assert len(git.runs) == 2


@pytest.mark.parametrize(
    ("command", "probes", "reason"),
    [
        (
            ["add", "a.txt"],
            {PLACES: [Stored(), Stored(index="100644 abc 0\ta.txt\n")]},
            "the first run changed the index",
        ),
        (
            ["fetch", "origin"],
            {
                PLACES: [
                    Stored(OLD_HEAD, packed_refs=f"{OLD_HEAD} refs/remotes/origin/main\n"),
                    Stored(OLD_HEAD, packed_refs=f"{NEW_HEAD} x\n"),
                ]
            },
            "the first run changed a ref",
        ),
        (["checkout", "--detach", "abc"], {PLACES: [Stored(OLD_HEAD), Stored(NEW_HEAD)]}, "the first run changed HEAD"),
        (
            ["checkout", "--detach", "abc"],
            {PLACES: [Stored(OLD_HEAD)], WORK_TREE: [read(0, ""), read(0, "a.txt\0")]},
            "the first run changed the work tree",
        ),
        (["commit", "-m", "x"], moved_head("3" * 40, "commit: x"), "the first run changed HEAD"),
        (["commit", "-m", "x"], moved_head(OLD_HEAD, "reset: moving to x"), "the first run changed HEAD"),
        (["commit", "-m", "x"], moved_head(OLD_HEAD, "commit: x", "3" * 40), "the first run changed HEAD"),
        (["commit", "-m", "x"], moved_head(), "the first run changed HEAD"),
        (["commit", "-m", "x"], moved_head("", "commit (initial): x"), "the first run changed HEAD"),
        (["commit", "--amend", "-m", "x"], moved_head("3" * 40, "commit (amend): x"), "the first run changed HEAD"),
        (["add", "a.txt"], {PLACES: [read(128, "")]}, "the proof could not be read"),
        (["commit", "-m", "x"], {PLACES: [Stored(OLD_HEAD), read(128, "")]}, "the proof could not be read"),
        (
            ["commit", "-m", "x"],
            {PLACES: [GitCommandError(128, "rev-parse", "fatal: dubious ownership")]},
            "the proof could not be read",
        ),
    ],
)
def test_a_writer_that_changed_something_runs_once_and_keeps_the_first_error(
    command: list[str], probes: dict[str, list[Any]], reason: str, waits: list[float], tmp_path: Path
) -> None:
    repo = str(tmp_path / "missing-repo")
    git = ScriptedGit(UNREADABLE_READ, SUCCEEDED, probes=probes)
    res = GitRepository(repo, runner=git).run(command, check=False)
    assert len(git.runs) == 1
    assert waits == []
    assert res.returncode == 128
    assert res.stderr == f"{lasting_failure_note(OBJECT_ID, 1)}; not run again: {reason}\n{UNREADABLE.strip()}"


@pytest.mark.parametrize(
    "landed_as",
    [
        (OLD_HEAD, "commit: x"),
        (OLD_HEAD, "commit: x", "--allow-empty"),
        ("3" * 40, "commit (amend): x", "--amend"),
        (f"{OLD_HEAD} {'3' * 40}", "commit (merge): x"),
    ],
)
@pytest.mark.parametrize("raised", [False, True])
def test_a_commit_that_landed_returns_success_after_one_commit(
    landed_as: tuple[str, ...], raised: bool, waits: list[float], caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    repo = str(tmp_path / "missing-repo")
    parents, subject, *extra = landed_as
    failure: Any = GitCommandError(128, "commit", UNREADABLE.strip()) if raised else UNREADABLE_READ
    probes = {
        **moved_head(parents, subject),
        PARENTS_OF_OLD_HEAD: [read(0, f"{OLD_HEAD} {'3' * 40}\n")],
        MESSAGE_OF_NEW_HEAD: [read(0, "x\n")],
        TREE_OF_OLD_HEAD: [read(0, f"100644 blob {'4' * 40}\ta.txt\0")],
        TREE_OF_NEW_HEAD: [read(0, "")],
    }
    git = ScriptedGit(failure, SUCCEEDED, probes=probes)
    with caplog.at_level(logging.WARNING, logger="sandbox_executor.git"):
        res = GitRepository(repo, runner=git).run(["commit", "-m", "x", *extra])
    assert res.returncode == 0
    assert git.runs == [["git", "commit", "-m", "x", *extra]]
    assert waits == []
    assert OBJECT_ID in res.stderr
    assert any(OBJECT_ID in record.getMessage() and "landed" in record.getMessage() for record in caplog.records)


def test_a_first_commit_that_landed_on_an_unborn_branch_returns_success(waits: list[float], tmp_path: Path) -> None:
    repo = str(tmp_path / "missing-repo")
    probes: dict[str, list[Any]] = {
        PLACES: [Stored(), Stored(NEW_HEAD, packed_refs=f"{NEW_HEAD} {MAIN}\n")],
        REFLOG: newest_reflog_entry("", "commit (initial): x"),
        MESSAGE_OF_NEW_HEAD: [read(0, "x\n")],
        TREE_OF_NEW_HEAD: [read(0, "")],
    }
    git = ScriptedGit(UNREADABLE_READ, SUCCEEDED, probes=probes)
    assert GitRepository(repo, runner=git).run(["commit", "--allow-empty", "-m", "x"]).returncode == 0
    assert len(git.runs) == 1


def test_a_writer_without_a_probe_is_never_run_again() -> None:
    attempts: list[int] = []

    def attempt() -> subprocess.CompletedProcess[str]:
        attempts.append(1)
        return UNREADABLE_READ

    retried = run_with_object_retry(["git", "add", "a.txt"], attempt)
    assert attempts == [1]
    assert retried.note().endswith("not run again: the proof could not be read")


def test_a_reader_of_standard_input_whose_input_is_not_held_runs_once(waits: list[float]) -> None:
    attempts: list[int] = []

    def attempt() -> subprocess.CompletedProcess[str]:
        attempts.append(1)
        return UNREADABLE_READ

    retried = run_with_object_retry(["git", "cat-file", "--batch-check"], attempt)
    assert attempts == [1]
    assert waits == []
    assert retried.note().endswith(
        "not run again: the command reads standard input that the caller does not hold for a second run"
    )


def test_a_reader_of_standard_input_gets_the_held_input_on_every_attempt(waits: list[float]) -> None:
    received: list[str] = []

    def attempt(stdin_text: str) -> subprocess.CompletedProcess[str]:
        received.append(stdin_text)
        return UNREADABLE_READ if len(received) == 1 else SUCCEEDED

    retried = run_with_object_retry(["git", "cat-file", "--batch-check"], attempt, stdin_text="HEAD\n")
    assert received == ["HEAD\n", "HEAD\n"]
    assert waits == [0.5]
    assert (retried.outcome, retried.note()) == (SUCCEEDED, "")


@pytest.mark.parametrize(
    ("arguments", "global_options", "expected"),
    [
        (["src", "dst"], [], "/work/dst"),
        (["--quiet", "--shared", "--no-checkout", "src", "/abs/dst"], [], "/abs/dst"),
        (["src", "dst"], ["-C", "sub"], "/work/sub/dst"),
        (["--branch", "x", "src", "dst"], [], "/work/dst"),
        (["-b", "x", "--depth=1", "src", "dst"], [], "/work/dst"),
        (["--recurse-submodules=lib", "src", "dst"], [], "/work/dst"),
        (["src"], [], None),
        (["--unknown", "src", "dst"], [], None),
        (["--", "src", "dst"], [], None),
        (["src", "dst", "extra"], [], None),
    ],
)
def test_clone_destination_is_told_only_from_known_arguments(
    arguments: list[str], global_options: list[str], expected: str | None
) -> None:
    destination = clone_destination(arguments, "/work", global_options)
    assert (str(destination) if destination else None) == expected


@pytest.mark.parametrize(
    ("arguments", "reason"),
    [(["src", "existing"], "the clone destination exists"), (["src"], "cannot be told from the arguments")],
)
def test_a_clone_whose_destination_exists_or_is_unknown_runs_once(
    arguments: list[str], reason: str, tmp_path: Path, waits: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "existing").mkdir()
    git = ScriptedGit(UNREADABLE_READ, SUCCEEDED)
    monkeypatch.setattr(subprocess, "run", git)
    with pytest.raises(UnreadableObjectGitError) as exc_info:
        run_git(["clone", *arguments], cwd=str(tmp_path))
    assert len(git.runs) == 1
    assert reason in str(exc_info.value).splitlines()[0]


@pytest.mark.parametrize(("spent", "expected_waits"), [(29.8, []), (29.0, [0.5])])
def test_a_used_up_wait_budget_stops_retries_and_says_so(
    spent: float, expected_waits: list[float], fresh_wait_budget: WaitBudget, waits: list[float]
) -> None:
    fresh_wait_budget.spent_seconds = spent
    retried = run_with_object_retry(["git", "log", "-1"], lambda: UNREADABLE_READ)
    assert waits == expected_waits
    assert retried.attempts == len(expected_waits) + 1
    assert retried.note().endswith("the retry wait limit of 30 seconds for this process is used up")


def test_threads_draw_from_one_wait_budget(fresh_wait_budget: WaitBudget, waits: list[float]) -> None:
    def lasting_failures() -> None:
        for _ in range(10):
            run_with_object_retry(["git", "log", "-1"], lambda: UNREADABLE_READ)

    threads = [threading.Thread(target=lasting_failures) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sum(waits) <= 30.0
    assert sum(waits) == fresh_wait_budget.spent_seconds


def test_runner_without_timeout_is_called_once_without_it(tmp_path: Path) -> None:
    repo = str(tmp_path / "missing-repo")
    calls: list[tuple[list[str], str | None, bool, Any]] = []

    def runner(cmd: list[str], cwd: str | None = None, check: bool = True, env: Any = None) -> Any:
        calls.append((cmd, cwd, check, env))
        return SUCCEEDED

    GitRepository(repo, runner=runner).run(["status"], timeout=30)
    assert calls == [(["git", "status"], repo, True, None)]


def test_runner_with_a_timeout_parameter_receives_it(tmp_path: Path) -> None:
    repo = str(tmp_path / "missing-repo")
    received: list[Any] = []

    def with_timeout(cmd: list[str], cwd: str, check: bool, env: Any, timeout: int | None) -> Any:
        received.append(timeout)
        return SUCCEEDED

    GitRepository(repo, runner=with_timeout).run(["status"], timeout=30)
    assert received == [30]


def test_keyword_forwarding_runner_is_called_once_without_timeout(tmp_path: Path) -> None:
    repo = str(tmp_path / "missing-repo")
    forwarded: list[dict[str, Any]] = []

    def forwarding(cmd: list[str], **kwargs: Any) -> Any:
        forwarded.append(kwargs)
        return SUCCEEDED

    GitRepository(repo, runner=forwarding).run(["status"], timeout=45)
    assert forwarded == [{"cwd": repo, "check": True, "env": None}]


def test_runner_whose_own_type_error_is_not_masked_by_a_second_call(tmp_path: Path) -> None:
    repo = str(tmp_path / "missing-repo")
    git = ScriptedGit(TypeError("bug inside the runner"))
    with pytest.raises(TypeError, match="bug inside the runner"):
        GitRepository(repo, runner=git).run(["status"])
    assert len(git.calls) == 1


def test_proofs_of_a_real_repository_are_read_without_the_runner(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")
    runner_commands: list[list[str]] = []

    def echoing_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        runner_commands.append(list(cmd))
        return subprocess.run(cmd, cwd=kwargs["cwd"], capture_output=True, text=True, check=False)

    GitRepository(tmp_path, runner=echoing_runner).run(["add", "a.txt"])
    assert runner_commands == [["git", "add", "a.txt"]]


def test_each_proof_of_an_environment_without_git_variables_is_read_once_before_the_first_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for variable in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.delenv("GIT_ALTERNATE_OBJECT_DIRECTORIES", raising=False)
    real_run = subprocess.run
    direct_reads: list[str] = []

    def counting_run(command: list[str], *args: Any, **kwargs: Any) -> Any:
        direct_reads.append(" ".join(command))
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", counting_run)
    GitRepository(tmp_path, runner=lambda cmd, **kwargs: SUCCEEDED).run(["add", "a.txt"])
    assert direct_reads == [f"git {PLACES}"]


@pytest.mark.parametrize("raised", [OSError("runner gone"), TimeoutError("probe timed out")])
def test_a_proof_read_raising_runner_error_only_prevents_a_rerun(
    raised: BaseException, waits: list[float], tmp_path: Path
) -> None:
    repo = str(tmp_path / "missing-repo")
    git = ScriptedGit(UNREADABLE_READ, probes={PLACES: [raised]})
    res = GitRepository(repo, runner=git).run(["fetch", "origin"], check=False)
    assert len(git.runs) == 1
    assert waits == []
    assert res.stderr.startswith(lasting_failure_note(OBJECT_ID, 1))


@pytest.mark.parametrize("variable", ["GIT_DIR", "GIT_INDEX_FILE"])
def test_a_landed_commit_is_proved_in_the_runner_repository_when_git_variables_point_elsewhere(
    variable: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, waits: list[float]
) -> None:
    work, other = tmp_path / "work", tmp_path / "other"
    for path in (work, other):
        subprocess.run(["git", "init", "-q", str(path)], check=True)
        subprocess.run(["git", "-C", str(path), "commit", "-q", "--allow-empty", "-m", "base"], check=True)
    (other / "staged.txt").write_text("staged\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(other), "add", "staged.txt"], check=True)
    monkeypatch.setenv(variable, str(other / ".git" if variable == "GIT_DIR" else other / ".git" / "index"))
    commits: list[list[str]] = []

    def stripping_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_INDEX_FILE")}
        res = subprocess.run(cmd, cwd=kwargs["cwd"], env=env, capture_output=True, text=True, check=False)
        if "commit" not in cmd:
            return res
        commits.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 128, res.stdout, UNREADABLE)

    res = GitRepository(work, runner=stripping_runner).run(["commit", "-q", "--allow-empty", "-m", "x"])
    assert res.returncode == 0
    assert len(commits) == 1
    count = subprocess.run(
        ["git", "-C", str(work), "rev-list", "--count", "HEAD"],
        env={k: v for k, v in os.environ.items() if k != variable},
        capture_output=True,
        text=True,
        check=True,
    )
    assert count.stdout.strip() == "2"


def test_a_runner_that_names_another_repository_by_itself_is_not_run_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, waits: list[float]
) -> None:
    opened, named = tmp_path / "opened", tmp_path / "named"
    for path in (opened, named):
        subprocess.run(["git", "init", "-q", str(path)], check=True)
        subprocess.run(["git", "-C", str(path), "commit", "-q", "--allow-empty", "-m", "base"], check=True)
    monkeypatch.delenv("GIT_DIR", raising=False)
    commits: list[list[str]] = []

    def redirecting_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        redirected = ["env", f"GIT_DIR={named / '.git'}", *cmd]
        res = subprocess.run(redirected, cwd=kwargs["cwd"], capture_output=True, text=True, check=False)
        if "commit" not in cmd:
            return res
        commits.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 128, res.stdout, UNREADABLE)

    res = GitRepository(opened, runner=redirecting_runner).run(
        ["commit", "-q", "--allow-empty", "-m", "x"], check=False
    )
    assert len(commits) == 1
    assert waits == []
    assert res.returncode == 128
    assert res.stderr.splitlines()[0] == f"{lasting_failure_note(OBJECT_ID, 1)}; not run again: {READ_IN_ANOTHER_PLACE}"
    commit_counts = [
        subprocess.run(
            ["git", "-C", str(path), "rev-list", "--count", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()
        for path in (opened, named)
    ]
    assert commit_counts == ["1", "2"]


def test_a_runner_in_a_clean_environment_sees_the_command_first_and_the_proof_after_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, waits: list[float]
) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")
    for variable in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.delenv("GIT_ALTERNATE_OBJECT_DIRECTORIES", raising=False)
    add = ["git", "add", "a.txt"]
    runner_commands: list[list[str]] = []

    def failing_once_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        runner_commands.append(list(cmd))
        if runner_commands == [add]:
            return subprocess.CompletedProcess(cmd, 128, "", UNREADABLE)
        return subprocess.run(cmd, cwd=kwargs["cwd"], capture_output=True, text=True, check=False)

    res = GitRepository(tmp_path, runner=failing_once_runner).run(["add", "a.txt"])
    assert res.returncode == 0
    assert waits == [0.5]
    assert runner_commands[0] == add
    assert runner_commands[-1] == add
    proof_reads = runner_commands[1:-1]
    assert [" ".join(cmd[1:]) for cmd in proof_reads] == [PLACES, CONFIGURED_PROGRAMS]
    assert add not in proof_reads


MISSING = f"fatal: unable to read {OBJECT_ID}\n"
MISSING_NOTE = missing_object_note(OBJECT_ID)


@pytest.mark.parametrize(
    "error_text",
    [
        MISSING,
        f"error: unable to read sha1 file of a.txt ({OBJECT_ID})",
        f"fatal: unable to read tree ({OBJECT_ID})",
        f"fatal: unable to read tree {OBJECT_ID}",
        f"error: bad tree object {OBJECT_ID}",
        f"error: Could not read {OBJECT_ID}",
        f"fatal: unable to read {SHA256_ID}",
        f"warning: something unrelated\nremote: error: Could not read {OBJECT_ID}\nfatal: early EOF",
        f"error: invalid object 100644 {OBJECT_ID} for 'a.txt'",
        f"error: cannot read '{OBJECT_ID}'",
        f"fatal: unable to parse commit {OBJECT_ID}",
    ],
)
def test_the_lines_git_prints_for_a_missing_object_name_the_object(error_text: str) -> None:
    assert missing_object_id(error_text) in {OBJECT_ID, SHA256_ID}


@pytest.mark.parametrize(
    "error_text",
    [
        "",
        "error: bad tree object HEAD",
        "fatal: git cat-file: could not get object info",
        f"fatal: Not a valid object name {OBJECT_ID}",
        "fatal: Needed a single revision",
        "fatal: bad object HEAD",
        "fatal: Could not read from remote repository.",
        f"fatal: unable to read {OBJECT_ID[:-1]}",
        f"fatal: unable to read {OBJECT_ID}a",
        f"error: unable to read sha1 file of a.txt\n({OBJECT_ID})",
        f"{MISSING_NOTE}\n{MISSING}",
        f"{remote_missing_object_note(OBJECT_ID)}\n{MISSING}",
        f"warning: unable to read {OBJECT_ID}",
    ],
)
def test_expected_probe_answers_and_other_failures_name_no_missing_object(error_text: str) -> None:
    assert missing_object_id(error_text) is None
    retried = run_with_object_retry(
        ["git", "show", "HEAD"], lambda: subprocess.CompletedProcess([], 128, "", error_text)
    )
    assert (retried.attempts, retried.note()) == (1, "")


@pytest.mark.parametrize(
    ("command", "returncode", "error_text", "expected_note"),
    [
        (["git", "show", "HEAD"], 128, UNREADABLE, NOTE),
        (["git", "show", "HEAD"], 128, f"{NOTE}\n{MISSING}", ""),
        (["git", "show", "HEAD"], 0, MISSING, ""),
        (["uv", "run", "task", "test"], 1, MISSING, ""),
    ],
)
def test_a_missing_object_is_named_only_for_a_failed_git_command_without_the_permission_line(
    command: list[str], returncode: int, error_text: str, expected_note: str, waits: list[float]
) -> None:
    retried = run_with_object_retry(command, lambda: subprocess.CompletedProcess(command, returncode, "", error_text))
    assert retried.missing_object_id is None
    assert retried.note() == expected_note


def test_a_missing_object_runs_once_and_the_note_comes_first_with_the_exit_code_kept(
    waits: list[float], tmp_path: Path
) -> None:
    git = ScriptedGit(subprocess.CompletedProcess(["git"], 128, "", MISSING), SUCCEEDED)
    res = GitRepository(str(tmp_path / "missing-repo"), runner=git).run(["fetch", "origin"], check=False)
    assert git.runs == [["git", "fetch", "origin"]]
    assert waits == []
    assert (res.returncode, res.stderr) == (128, f"{MISSING_NOTE}\n{MISSING.strip()}")


def test_a_runner_raising_for_a_missing_object_raises_the_error_that_names_it(
    waits: list[float], tmp_path: Path
) -> None:
    git = ScriptedGit(GitCommandError(128, "show HEAD", MISSING.strip()), SUCCEEDED)
    with pytest.raises(UnreadableObjectGitError) as exc_info:
        GitRepository(str(tmp_path / "missing-repo"), runner=git).run(["show", "HEAD"])
    assert len(git.runs) == 1
    assert (exc_info.value.object_id, exc_info.value.returncode) == (OBJECT_ID, 128)
    assert str(exc_info.value).splitlines()[0] == MISSING_NOTE
    assert exc_info.value.stderr.splitlines()[0] == MISSING_NOTE
