from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from sandbox_executor.git_retry_proof import CONFIGURED_PROGRAM_COULD_HAVE_RUN

from tests.git_retry_repos import (
    ObjectModes,
    RetriedGit,
    loose_object,
    plain_repository,
    restored_object_modes,
    skip_for_root,
    skip_unless_denied,
    use_the_hooks_of_each_repository,
)
from tests.process_helpers import checked_git

PROGRAM_STOP = f"not run again: {CONFIGURED_PROGRAM_COULD_HAVE_RUN}"


@pytest.fixture
def object_modes() -> Iterator[ObjectModes]:
    with restored_object_modes() as modes:
        yield modes


def _repo_with_tracked_filter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    use_the_hooks_of_each_repository(monkeypatch, tmp_path / "config")
    repo = plain_repository(tmp_path / "repo")
    (repo / "b.bin").write_text("binary\n", encoding="utf-8")
    (repo / ".gitattributes").write_text("*.bin filter=track\n", encoding="utf-8")
    checked_git(repo, "add", "--", "b.bin", ".gitattributes")
    checked_git(repo, "commit", "-q", "-m", "add filtered file")
    log = tmp_path / "filter-runs.txt"
    checked_git(repo, "config", "filter.track.clean", f"sh -c 'echo run >> \"{log}\"; cat'")
    return repo, log


def _run_once_stopped(retried: RetriedGit) -> None:
    result = retried.run()
    assert len(retried.outcomes) == 1
    assert result.returncode == 128
    assert result.stderr.splitlines()[0].endswith(PROGRAM_STOP)


def _filter_runs(log: Path) -> list[str]:
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def test_add_on_filtered_file_runs_filter_once_and_keeps_first_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, log = _repo_with_tracked_filter(tmp_path, monkeypatch)
    (repo / "b.bin").write_text("updated\n", encoding="utf-8")
    retried = RetriedGit(repo, ("add", "--", "b.bin"), first_read_is_denied=True, first_run_is_made=True)
    result = retried.run()
    assert len(retried.outcomes) == 1
    assert result.returncode == 128
    assert "not run again:" in result.stderr.splitlines()[0]
    assert len(_filter_runs(log)) == 1


def test_add_renormalize_on_clean_filtered_file_runs_filter_once_and_keeps_first_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, log = _repo_with_tracked_filter(tmp_path, monkeypatch)
    retried = RetriedGit(
        repo, ("add", "--renormalize", "--", "b.bin"), first_read_is_denied=True, first_run_is_made=True
    )
    _run_once_stopped(retried)
    assert len(_filter_runs(log)) == 1


def test_add_when_only_mtime_of_filtered_file_differs_runs_filter_once_and_keeps_first_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, log = _repo_with_tracked_filter(tmp_path, monkeypatch)
    target = repo / "b.bin"
    stat = target.stat()
    os.utime(target, (stat.st_atime + 10, stat.st_mtime + 10))
    retried = RetriedGit(repo, ("add", "--", "b.bin"), first_read_is_denied=True, first_run_is_made=True)
    _run_once_stopped(retried)
    assert len(_filter_runs(log)) == 1


@skip_for_root
def test_commit_when_only_mtime_of_filtered_file_differs_is_not_run_a_second_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, object_modes: ObjectModes
) -> None:
    repo, log = _repo_with_tracked_filter(tmp_path, monkeypatch)
    (repo / "a.txt").write_text("changed\n", encoding="utf-8")
    checked_git(repo, "add", "--", "a.txt")
    target = repo / "b.bin"
    stat = target.stat()
    os.utime(target, (stat.st_atime + 10, stat.st_mtime + 10))
    object_modes.remember(loose_object(repo, "HEAD^{tree}")).chmod(0o000)
    retried = RetriedGit(repo, ("commit", "-q", "-a", "-m", "x"))
    result = retried.run()
    skip_unless_denied(retried.outcomes[0], "the root tree read by commit")
    assert len(retried.outcomes) == 1
    assert result.returncode == retried.outcomes[0].returncode != 0
    assert result.stderr.splitlines()[0].endswith(PROGRAM_STOP)
    assert len(_filter_runs(log)) >= 1


@skip_for_root
def test_commit_with_configured_filter_is_not_run_a_second_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, object_modes: ObjectModes
) -> None:
    repo, log = _repo_with_tracked_filter(tmp_path, monkeypatch)
    (repo / "b.bin").write_text("updated\n", encoding="utf-8")
    object_modes.remember(loose_object(repo, "HEAD^{tree}")).chmod(0o000)
    retried = RetriedGit(repo, ("commit", "-q", "-a", "-m", "x"))
    result = retried.run()
    skip_unless_denied(retried.outcomes[0], "the root tree read by commit")
    assert len(retried.outcomes) == 1
    assert result.returncode == retried.outcomes[0].returncode != 0
    assert result.stderr.splitlines()[0].endswith(PROGRAM_STOP)
    assert len(_filter_runs(log)) >= 1
