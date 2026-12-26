from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from sandbox_executor.git_retry_proof import (
    CONFIGURED_PROGRAM_COULD_HAVE_RUN,
    RetryVerdict,
    decide_retry,
    record_before_first_run,
)
from sandbox_executor.git_retry_state import GitProbe, subprocess_probe

from tests.git_retry_repos import (
    RetriedGit,
    clone_with_a_newer_origin,
    plain_repository,
    use_the_hooks_of_each_repository,
)
from tests.process_helpers import checked_git

PROGRAM_STOP = f"not run again: {CONFIGURED_PROGRAM_COULD_HAVE_RUN}"


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    use_the_hooks_of_each_repository(monkeypatch, tmp_path / "config")
    work = clone_with_a_newer_origin(tmp_path)
    (work / "b.bin").write_text("binary\n", encoding="utf-8")
    checked_git(work, "add", "--", "b.bin")
    checked_git(work, "commit", "-q", "-m", "add b.bin")
    return work


def _configure_lfs_filter(repo: Path) -> None:
    checked_git(repo, "config", "filter.lfs.clean", "cat")
    checked_git(repo, "config", "filter.lfs.smudge", "cat")
    checked_git(repo, "config", "filter.lfs.process", "cat")


def _run_twice(retried: RetriedGit) -> None:
    result = retried.run()
    assert (result.returncode, len(retried.outcomes)) == (0, 2), result.stderr


def _run_once_stopped(retried: RetriedGit) -> None:
    result = retried.run()
    assert len(retried.outcomes) == 1
    assert result.returncode == 128
    assert result.stderr.splitlines()[0].endswith(PROGRAM_STOP)


@pytest.mark.parametrize(
    "arguments",
    [
        ("add", "--", "a.txt"),
        ("commit", "-q", "-m", "x"),
        ("fetch", "-q", "origin"),
    ],
)
def test_unused_filter_lfs_stops_none_of_add_commit_and_fetch(work: Path, arguments: tuple[str, ...]) -> None:
    _configure_lfs_filter(work)
    (work / "a.txt").write_text("changed\n", encoding="utf-8")
    if arguments[0] == "commit":
        checked_git(work, "add", "--", "a.txt")
    _run_twice(RetriedGit(work, arguments, first_read_is_denied=True))


@pytest.mark.parametrize("source", ["gitattributes", "info_attributes", "core_attributes_file"])
def test_assigned_filter_stops_add_on_matching_path_and_commit_all(work: Path, tmp_path: Path, source: str) -> None:
    _configure_lfs_filter(work)
    if source == "gitattributes":
        (work / ".gitattributes").write_text("*.bin filter=lfs\n", encoding="utf-8")
    elif source == "info_attributes":
        (work / ".git" / "info" / "attributes").write_text("*.bin filter=lfs\n", encoding="utf-8")
    else:
        attributes = tmp_path / "global-attributes"
        attributes.write_text("*.bin filter=lfs\n", encoding="utf-8")
        checked_git(work, "config", "core.attributesFile", str(attributes))
    (work / "b.bin").write_text("updated\n", encoding="utf-8")
    _run_once_stopped(RetriedGit(work, ("add", "--", "b.bin"), first_read_is_denied=True))
    _run_once_stopped(RetriedGit(work, ("commit", "-q", "-a", "-m", "x"), first_read_is_denied=True))
    _run_twice(RetriedGit(work, ("fetch", "-q", "origin"), first_read_is_denied=True))


def test_assigned_filter_on_modified_tracked_file_stops_commit_even_when_another_file_is_staged(work: Path) -> None:
    _configure_lfs_filter(work)
    (work / ".gitattributes").write_text("*.bin filter=lfs\n", encoding="utf-8")
    (work / "a.txt").write_text("staged\n", encoding="utf-8")
    checked_git(work, "add", "--", "a.txt")
    (work / "b.bin").write_text("dirty\n", encoding="utf-8")
    _run_once_stopped(RetriedGit(work, ("commit", "-q", "-m", "x"), first_read_is_denied=True))


def test_assigned_filter_on_unmodified_tracked_file_does_not_stop_add_of_unrelated_file(work: Path) -> None:
    _configure_lfs_filter(work)
    (work / ".gitattributes").write_text("*.bin filter=lfs\n", encoding="utf-8")
    (work / "a.txt").write_text("changed\n", encoding="utf-8")
    _run_twice(RetriedGit(work, ("add", "--", "a.txt"), first_read_is_denied=True))


def test_assigned_filter_stops_add_from_a_subdirectory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    use_the_hooks_of_each_repository(monkeypatch, tmp_path / "config")
    repo = plain_repository(tmp_path / "repo")
    _configure_lfs_filter(repo)
    (repo / ".gitattributes").write_text("*.bin filter=lfs\n", encoding="utf-8")
    sub = repo / "sub"
    sub.mkdir()
    (sub / "item.bin").write_text("data\n", encoding="utf-8")
    _run_once_stopped(RetriedGit(sub, ("add", "--", "item.bin"), first_read_is_denied=True))


def test_pathspec_from_file_with_configured_filter_fails_closed(work: Path) -> None:
    _configure_lfs_filter(work)
    paths = work / "paths.txt"
    paths.write_text("a.txt\n", encoding="utf-8")
    (work / "a.txt").write_text("changed\n", encoding="utf-8")
    _run_once_stopped(RetriedGit(work, ("add", "--pathspec-from-file", str(paths)), first_read_is_denied=True))


@pytest.mark.parametrize("failing_subcommand", ["diff-files", "ls-files", "check-attr"])
def test_unreadable_touched_files_or_attributes_fail_closed(work: Path, failing_subcommand: str) -> None:
    _configure_lfs_filter(work)
    (work / "a.txt").write_text("changed\n", encoding="utf-8")
    real_read = subprocess_probe(str(work), None).read

    def failing_after_read(command: list[str]) -> subprocess.CompletedProcess[str] | None:
        if failing_subcommand in command:
            return subprocess.CompletedProcess(command, 128, "", "fatal: failed")
        return real_read(command)

    probe = GitProbe(real_read, str(work), failing_after_read)
    command = ["git", "add", "--", "a.txt"]
    before = record_before_first_run(command, probe, input_is_held=False)
    assert decide_retry(command, before, probe) == RetryVerdict(False, CONFIGURED_PROGRAM_COULD_HAVE_RUN)


@pytest.mark.parametrize(
    "arguments",
    [
        ("add", "--renormalize", "."),
        ("add", "--renormalize", "--", "b.bin"),
    ],
)
def test_add_renormalize_on_clean_filtered_file_runs_at_most_once(
    work: Path, tmp_path: Path, arguments: tuple[str, ...]
) -> None:
    log = tmp_path / "filter-runs.txt"
    (work / ".gitattributes").write_text("*.bin filter=track\n", encoding="utf-8")
    checked_git(work, "add", "--", ".gitattributes")
    checked_git(work, "commit", "-q", "-m", "assign filter")
    checked_git(work, "config", "filter.track.clean", f"sh -c 'echo run >> \"{log}\"; cat'")
    retried = RetriedGit(work, arguments, first_read_is_denied=True, first_run_is_made=True)
    _run_once_stopped(retried)
    assert len(log.read_text(encoding="utf-8").splitlines()) == 1


def test_add_renormalize_with_unused_filter_lfs_still_retries(work: Path) -> None:
    _configure_lfs_filter(work)
    _run_twice(RetriedGit(work, ("add", "--renormalize", "."), first_read_is_denied=True))


def test_unknown_long_option_with_configured_filter_fails_closed(work: Path) -> None:
    _configure_lfs_filter(work)
    (work / "a.txt").write_text("changed\n", encoding="utf-8")
    _run_once_stopped(RetriedGit(work, ("add", "--unknown-future-option", "--", "a.txt"), first_read_is_denied=True))
