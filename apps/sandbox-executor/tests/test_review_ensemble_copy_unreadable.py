from __future__ import annotations

import subprocess
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from sandbox_executor import git_object_retry
from sandbox_executor.git import run_git
from sandbox_executor.review_ensemble_copy import CopyConfig, needed_review_refs, prepare_reviewer_copy

from tests.test_review_ensemble_copy import _commit_file, _git, _init_repo_with_lineage, _make_request


@pytest.fixture(autouse=True)
def _no_inner_git_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(git_object_retry, "wait_before_retry", lambda _delay: None)
    monkeypatch.setattr(git_object_retry, "retry_wait_budget", git_object_retry.WaitBudget())


@pytest.fixture
def unreadable() -> object:
    sealed: list[tuple[Path, int]] = []

    def seal(repo: Path, revision: str) -> Callable[[], None]:
        object_id = _git(repo, "rev-parse", revision)
        path = repo / ".git" / "objects" / object_id[:2] / object_id[2:]
        mode = path.stat().st_mode
        sealed.append((path, mode))
        path.chmod(0)
        return lambda: path.chmod(mode)

    yield seal
    for path, mode in sealed:
        path.chmod(mode)


@pytest.mark.parametrize("revision", ["unrelated-a", "unrelated-a~1"], ids=["tip-commit", "older-commit"])
def test_an_unreadable_commit_of_another_branch_does_not_stop_the_copy(
    tmp_path: Path, unreadable: Callable[[Path, str], Callable[[], None]], revision: str
) -> None:
    repo, head_sha = _init_repo_with_lineage(tmp_path)
    _git(repo, "checkout", "unrelated-a")
    _commit_file(repo, "unrelated_second.txt", "noise again\n", "unrelated a, second")
    _git(repo, "checkout", "I-100/P-200/E-300/_")
    request = _make_request(repo, head_sha)
    needed = set(needed_review_refs(str(repo), request))
    unreadable(repo, revision)
    waits: list[float] = []

    prepare_reviewer_copy(request, str(tmp_path / "copy"), config=CopyConfig(sleep=waits.append))

    assert set(_git(tmp_path / "copy", "for-each-ref", "--format=%(refname)").splitlines()) == needed
    assert waits == []


def test_a_detached_review_head_keeps_its_branches_when_a_commit_of_another_branch_is_unreadable(
    tmp_path: Path, unreadable: Callable[[Path, str], Callable[[], None]]
) -> None:
    repo, head_sha = _init_repo_with_lineage(tmp_path)
    detached = tmp_path / "detached"
    _git(repo, "worktree", "add", "--detach", str(detached), head_sha)
    request = _make_request(detached, head_sha)
    needed = set(needed_review_refs(str(detached), request))
    unreadable(repo, "unrelated-a")

    prepare_reviewer_copy(request, str(tmp_path / "copy"), config=CopyConfig(sleep=lambda _seconds: None))

    assert "refs/heads/I-100/P-200/E-300/_" in needed
    assert set(_git(tmp_path / "copy", "for-each-ref", "--format=%(refname)").splitlines()) == needed


@pytest.mark.parametrize("revision", ["HEAD:plan.txt", "HEAD~3"], ids=["blob", "commit"])
def test_a_needed_object_that_becomes_readable_is_copied_by_a_second_copy(
    tmp_path: Path, unreadable: Callable[[Path, str], Callable[[], None]], revision: str
) -> None:
    repo, head_sha = _init_repo_with_lineage(tmp_path)
    readable_again = unreadable(repo, revision)
    waits: list[float] = []

    def wait_until_readable(seconds: float) -> None:
        waits.append(seconds)
        readable_again()

    prepare_reviewer_copy(
        _make_request(repo, head_sha), str(tmp_path / "copy"), config=CopyConfig(sleep=wait_until_readable)
    )

    assert waits == [5.0]
    assert (tmp_path / "copy" / "plan.txt").read_text(encoding="utf-8") == "plan\n"
    assert _git(tmp_path / "copy", "log", "--oneline", "origin/main..HEAD").count("\n") == 5


def test_an_object_that_stays_unreadable_is_named_with_the_attempts_and_the_time_waited(
    tmp_path: Path, unreadable: Callable[[Path, str], Callable[[], None]]
) -> None:
    repo, head_sha = _init_repo_with_lineage(tmp_path)
    object_id = _git(repo, "rev-parse", "HEAD:plan.txt")
    unreadable(repo, "HEAD:plan.txt")
    waits: list[float] = []

    with pytest.raises(RuntimeError) as failure:
        prepare_reviewer_copy(
            _make_request(repo, head_sha), str(tmp_path / "copy"), config=CopyConfig(sleep=waits.append)
        )

    assert "copy failed after 3 attempts (waited 20s between them, " in str(failure.value)
    assert object_id in str(failure.value)
    assert waits == [5.0, 15.0]
    assert not (tmp_path / "copy").exists()


def test_the_time_named_includes_the_waits_git_spends_inside_each_copy(
    tmp_path: Path, unreadable: Callable[[Path, str], Callable[[], None]], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, head_sha = _init_repo_with_lineage(tmp_path)
    request = _make_request(repo, head_sha)
    unreadable(repo, "HEAD~3")
    clock = [0.0]

    def advance(seconds: float) -> None:
        clock[0] += seconds

    monkeypatch.setattr(git_object_retry, "wait_before_retry", advance)
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    with pytest.raises(RuntimeError) as failure:
        prepare_reviewer_copy(request, str(tmp_path / "copy"), config=CopyConfig(sleep=advance))

    assert clock[0] > 20.0
    assert f"waited 20s between them, {clock[0]:.1f}s in all" in str(failure.value)


def test_a_timeout_while_reading_the_ledger_reaches_the_retry(tmp_path: Path) -> None:
    repo, head_sha = _init_repo_with_lineage(tmp_path)
    timed_out: list[str] = []

    def slow_once(args: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
        if args[0] == "show" and not timed_out:
            timed_out.append(args[0])
            raise TimeoutError("Git command timed out after 300s: git show")
        return run_git(args, **kwargs)

    waits: list[float] = []

    prepare_reviewer_copy(
        _make_request(repo, head_sha), str(tmp_path / "copy"), config=CopyConfig(sleep=waits.append, git=slow_once)
    )

    assert waits == [5.0]


def test_a_failed_listing_of_the_needed_refs_is_an_error(tmp_path: Path) -> None:
    repo, head_sha = _init_repo_with_lineage(tmp_path)

    def failing_listing(args: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
        if args[0] == "for-each-ref":
            args = ["for-each-ref", "--no-such-option"]
        return run_git(args, **kwargs)

    config = CopyConfig(sleep=lambda _seconds: None, git=failing_listing)

    with pytest.raises(RuntimeError, match="no-such-option"):
        prepare_reviewer_copy(_make_request(repo, head_sha), str(tmp_path / "copy"), config=config)
