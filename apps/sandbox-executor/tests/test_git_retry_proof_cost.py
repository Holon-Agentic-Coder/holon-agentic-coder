from __future__ import annotations

import subprocess
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.git import GitRepository, run_git
from sandbox_executor.git_retry_proof import FirstRunRecord, record_before_first_run
from sandbox_executor.git_retry_state import quiet_probe, subprocess_probe

from tests.git_retry_repos import (
    GitProcessCounter,
    bare_repository,
    clone_with_a_newer_origin,
    commit_count,
    commit_file,
    count_git_processes,
    linked_worktree,
    object_id,
    plain_repository,
    recorded_waits,
)
from tests.process_helpers import checked_git

_WRITERS = {
    "add": ["add", "--", "a.txt"],
    "commit": ["commit", "-q", "-m", "x"],
    "fetch": ["fetch", "-q", "origin"],
}


def _runner_keeping_the_environment(cmd: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=options["cwd"], env=options["env"], capture_output=True, text=True, check=False)


def _through_run_git(repo: Path, arguments: list[str]) -> object:
    return run_git(arguments, cwd=str(repo))


def _through_the_default_runner(repo: Path, arguments: list[str]) -> object:
    return GitRepository(repo).run(arguments)


def _through_a_custom_runner(repo: Path, arguments: list[str]) -> object:
    return GitRepository(repo, runner=_runner_keeping_the_environment).run(arguments)


def _directly(repo: Path, arguments: list[str]) -> object:
    return checked_git(repo, *arguments)


_WAYS_THROUGH_THE_RETRY = {
    "run_git": _through_run_git,
    "default runner": _through_the_default_runner,
    "custom runner": _through_a_custom_runner,
}


@pytest.fixture(autouse=True)
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    return recorded_waits(monkeypatch)


@pytest.fixture
def counter(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> GitProcessCounter:
    return count_git_processes(monkeypatch, tmp_path / "counted-git")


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
    return checked_git(repo, "status", "--porcelain"), commit_count(repo)


@pytest.mark.parametrize("is_redirected", [False, True], ids=["plain environment", "GIT_DIR and GIT_WORK_TREE set"])
@pytest.mark.parametrize("way", _WAYS_THROUGH_THE_RETRY)
@pytest.mark.parametrize("subcommand", _WRITERS)
def test_a_successful_writer_costs_at_most_one_git_process_more_than_run_directly(
    tmp_path: Path, counter: GitProcessCounter, subcommand: str, way: str, is_redirected: bool
) -> None:
    arguments = _WRITERS[subcommand]
    direct, retried = (_repository_before(tmp_path / name, subcommand) for name in ("direct", "retried"))
    started_directly = _started(counter, direct, is_redirected, partial(_directly, direct, arguments))
    through_the_retry = partial(_WAYS_THROUGH_THE_RETRY[way], retried, arguments)
    started_through_the_retry = _started(counter, retried, is_redirected, through_the_retry)
    assert len(started_directly) == 1
    assert _state(retried) == _state(direct)
    assert len(started_through_the_retry) <= len(started_directly) + 1
    assert not any("--others" in started for started in started_through_the_retry)


def _record(cwd: Path, subcommand: str = "add") -> FirstRunRecord:
    return record_before_first_run(["git", *_WRITERS[subcommand]], subprocess_probe(str(cwd), None), False)


def test_a_linked_worktree_gives_a_readable_record(tmp_path: Path) -> None:
    repo = plain_repository(tmp_path / "repo", ("one\n", "two\n"))
    linked = linked_worktree(repo, tmp_path / "linked")
    checked_git(linked, "checkout", "-q", "--detach", "HEAD~1")
    record = _record(linked)
    assert object_id(linked) != object_id(repo)
    assert record.snapshot is not None
    assert record.snapshot.head == object_id(linked)


def test_a_bare_repository_gives_a_readable_record(tmp_path: Path) -> None:
    bare = bare_repository(tmp_path / "bare.git", plain_repository(tmp_path / "repo"))
    record = _record(bare, "fetch")
    assert checked_git(bare, "rev-parse", "--is-bare-repository") == "true"
    assert record.snapshot is not None
    assert record.snapshot.head == object_id(bare)


def test_a_repository_named_by_git_dir_gives_a_readable_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = plain_repository(tmp_path / "repo")
    head = object_id(repo)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
    record = _record(elsewhere)
    monkeypatch.delenv("GIT_DIR")
    assert record.snapshot is not None
    assert record.snapshot.head == head


def test_a_reftable_repository_gives_a_readable_record(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    created = subprocess.run(
        ["git", "init", "-q", "--ref-format=reftable", str(repo)], capture_output=True, text=True, check=False
    )
    if created.returncode != 0:
        pytest.skip(f"the installed git cannot create a reftable repository: {created.stderr.strip()}")
    head = commit_file(repo, "a.txt", "one\n")
    record = _record(repo)
    assert checked_git(repo, "rev-parse", "--show-ref-format") == "reftable"
    assert record.snapshot is not None
    assert record.snapshot.head == head


def test_record_under_a_redirecting_variable_is_one_read_through_the_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counter: GitProcessCounter
) -> None:
    opened = plain_repository(tmp_path / "opened")
    named = plain_repository(tmp_path / "named", ("one\n", "two\n"))
    head_of_named = object_id(named)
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
    assert head_of_named != object_id(opened)
    assert len(started) == len(read_through_the_runner) == 1
    assert record.snapshot is not None
    assert record.snapshot.head == head_of_named
