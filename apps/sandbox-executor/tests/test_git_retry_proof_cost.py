from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable
from functools import partial
from pathlib import Path

import pytest
from sandbox_executor.git import GitRepository, run_git
from sandbox_executor.git_retry_proof import record_before_first_run
from sandbox_executor.git_retry_state import quiet_probe, subprocess_probe

from tests.git_retry_repos import (
    GitProcessCounter,
    bare_repository,
    clone_with_a_newer_origin,
    commit_file,
    linked_worktree,
    plain_repository,
)
from tests.process_helpers import checked_git

_WRITERS = {
    "add": ["add", "--", "a.txt"],
    "commit": ["commit", "-q", "-m", "x"],
    "fetch": ["fetch", "-q", "origin"],
}


_COMMIT_COUNT = ("rev-list", "--count", "--all")
_RUNNER_KEEPING_THE_ENVIRONMENT = partial(subprocess.run, capture_output=True, text=True)
_WAYS_THROUGH_THE_RETRY: dict[str, Callable[[Path, list[str]], object]] = {
    "run_git": lambda repo, arguments: run_git(arguments, cwd=str(repo)),
    "default runner": lambda repo, arguments: GitRepository(repo).run(arguments),
    "custom runner": lambda repo, arguments: GitRepository(repo, runner=_RUNNER_KEEPING_THE_ENVIRONMENT).run(arguments),
}


@pytest.fixture
def counter(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> GitProcessCounter:
    real_git = shutil.which("git")
    assert real_git is not None
    directory = tmp_path / "counted-git"
    directory.mkdir()
    counter = GitProcessCounter(directory / "started.txt")
    shim = directory / "git"
    shim.write_text(
        f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{counter.log}'\nexec '{real_git}' \"$@\"\n", encoding="utf-8"
    )
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", str(directory), prepend=os.pathsep)
    return counter


def _repository_before(directory: Path, subcommand: str) -> Path:
    work = clone_with_a_newer_origin(directory)
    (work / "a.txt").write_text("changed\n", encoding="utf-8")
    if subcommand == "commit":
        checked_git(work, "add", "--", "a.txt")
    return work


def _started(counter: GitProcessCounter, repo: Path, is_redirected: bool, run: Callable[[], object]) -> list[str]:
    with pytest.MonkeyPatch.context() as environment:
        if is_redirected:
            environment.setenv("GIT_DIR", str(repo / ".git"))
            environment.setenv("GIT_WORK_TREE", str(repo))
        return counter.started_by(run)


def _state(repo: Path) -> tuple[str, int]:
    return checked_git(repo, "status", "--porcelain"), int(checked_git(repo, *_COMMIT_COUNT))


@pytest.mark.parametrize("is_redirected", [False, True], ids=["plain environment", "GIT_DIR and GIT_WORK_TREE set"])
@pytest.mark.parametrize("way", _WAYS_THROUGH_THE_RETRY)
@pytest.mark.parametrize("subcommand", _WRITERS)
def test_a_successful_writer_costs_at_most_one_git_process_more_than_run_directly(
    tmp_path: Path, counter: GitProcessCounter, subcommand: str, way: str, is_redirected: bool
) -> None:
    arguments = _WRITERS[subcommand]
    direct, retried = (_repository_before(tmp_path / name, subcommand) for name in ("direct", "retried"))
    started_directly = _started(counter, direct, is_redirected, partial(checked_git, direct, *arguments))
    through_the_retry = partial(_WAYS_THROUGH_THE_RETRY[way], retried, arguments)
    started_through_the_retry = _started(counter, retried, is_redirected, through_the_retry)
    assert len(started_directly) == 1
    assert _state(retried) == _state(direct)
    assert len(started_through_the_retry) <= len(started_directly) + 1
    assert not any("--others" in started for started in started_through_the_retry)


def _recorded_head(cwd: Path, subcommand: str = "add") -> str:
    record = record_before_first_run(["git", *_WRITERS[subcommand]], subprocess_probe(str(cwd), None), False)
    assert record.snapshot is not None
    return record.snapshot.head


def test_a_linked_worktree_gives_a_readable_record(tmp_path: Path) -> None:
    repo = plain_repository(tmp_path / "repo", ("one\n", "two\n"))
    linked = linked_worktree(repo, tmp_path / "linked")
    checked_git(linked, "checkout", "-q", "--detach", "HEAD~1")
    recorded_head = _recorded_head(linked)
    assert checked_git(linked, "rev-parse", "HEAD") != checked_git(repo, "rev-parse", "HEAD")
    assert recorded_head == checked_git(linked, "rev-parse", "HEAD")


def test_a_bare_repository_gives_a_readable_record(tmp_path: Path) -> None:
    bare = bare_repository(tmp_path / "bare.git", plain_repository(tmp_path / "repo"))
    recorded_head = _recorded_head(bare, "fetch")
    assert checked_git(bare, "rev-parse", "--is-bare-repository") == "true"
    assert recorded_head == checked_git(bare, "rev-parse", "HEAD")


def test_a_repository_named_by_git_dir_gives_a_readable_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = plain_repository(tmp_path / "repo")
    head = checked_git(repo, "rev-parse", "HEAD")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
    recorded_head = _recorded_head(elsewhere)
    monkeypatch.delenv("GIT_DIR")
    assert recorded_head == head


def test_a_reftable_repository_gives_a_readable_record(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    created = subprocess.run(
        ["git", "init", "-q", "--ref-format=reftable", str(repo)], capture_output=True, text=True, check=False
    )
    if created.returncode != 0:
        pytest.skip(f"the installed git cannot create a reftable repository: {created.stderr.strip()}")
    head = commit_file(repo, "a.txt", "one\n")
    recorded_head = _recorded_head(repo)
    assert checked_git(repo, "rev-parse", "--show-ref-format") == "reftable"
    assert recorded_head == head


def test_record_under_a_redirecting_variable_is_one_read_through_the_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counter: GitProcessCounter
) -> None:
    opened = plain_repository(tmp_path / "opened")
    named = plain_repository(tmp_path / "named", ("one\n", "two\n"))
    head_of_named = checked_git(named, "rev-parse", "HEAD")
    read_through_the_runner: list[list[str]] = []

    def runner_keeping_the_environment(command: list[str]) -> subprocess.CompletedProcess[str]:
        read_through_the_runner.append(command)
        return subprocess.run(command, cwd=opened, capture_output=True, text=True, check=False)

    monkeypatch.setenv("GIT_DIR", str(named / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(named))
    probe = quiet_probe(str(opened), None, runner_keeping_the_environment)
    already_started = len(counter.started())
    record = record_before_first_run(["git", *_WRITERS["add"]], probe, False)
    started = counter.started()[already_started:]
    monkeypatch.delenv("GIT_DIR")
    monkeypatch.delenv("GIT_WORK_TREE")
    assert head_of_named != checked_git(opened, "rev-parse", "HEAD")
    assert len(started) == len(read_through_the_runner) == 1
    assert record.snapshot is not None
    assert record.snapshot.head == head_of_named
