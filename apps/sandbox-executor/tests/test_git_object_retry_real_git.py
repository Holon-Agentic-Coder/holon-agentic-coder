from __future__ import annotations

import logging
import os
import stat
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import git_object_retry
from sandbox_executor.git import GitRepository, run_git
from sandbox_executor.git_missing_object import missing_object_note
from sandbox_executor.git_object_retry import WaitBudget, run_completed_with_object_retry
from sandbox_executor.git_repository import UnreadableObjectGitError
from sandbox_executor.git_retry_state import subprocess_probe

from tests.flow.helpers import _git

# why: root reads a mode-000 file, so the Permission denied error cannot be produced
pytestmark = pytest.mark.skipif(os.geteuid() == 0, reason="root can read a mode-000 loose object")

UNREADABLE_LINE = "unable to open loose object"


@pytest.fixture(autouse=True)
def fresh_wait_budget(monkeypatch: pytest.MonkeyPatch) -> WaitBudget:
    budget = WaitBudget()
    monkeypatch.setattr(git_object_retry, "retry_wait_budget", budget)
    return budget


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
def unreadable() -> Iterator[Callable[[Path], None]]:
    blocked: list[Path] = []

    def block(path: Path) -> None:
        path.chmod(0o000)
        blocked.append(path)

    try:
        yield block
    finally:
        for path in blocked:
            path.chmod(0o444)


@pytest.fixture
def readable_after_first_wait(
    monkeypatch: pytest.MonkeyPatch, unreadable: Callable[[Path], None]
) -> Callable[[Path], list[float]]:
    blocked: list[Path] = []
    recorded: list[float] = []

    def restore_after_wait(seconds: float) -> None:
        recorded.append(seconds)
        for path in blocked:
            path.chmod(0o444)

    def block(path: Path) -> list[float]:
        unreadable(path)
        blocked.append(path)
        return recorded

    monkeypatch.setattr(git_object_retry, "wait_before_retry", restore_after_wait)
    return block


@pytest.fixture
def git_runs(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    recorded: list[list[str]] = []
    real_run = subprocess.run

    def spy(command: list[str], *args: Any, **kwargs: Any) -> Any:
        recorded.append(list(command))
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy)
    return recorded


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


@pytest.mark.parametrize("extra", [[], ["--allow-empty"]])
def test_real_commit_whose_summary_fails_lands_exactly_once(
    source_repo: Path,
    extra: list[str],
    unreadable: Callable[[Path], None],
    git_runs: list[list[str]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    old_blob = _git(source_repo, "rev-parse", "HEAD:a.txt").strip()
    commits_before = int(_git(source_repo, "rev-list", "--count", "HEAD"))
    (source_repo / "a.txt").write_text("changed\n", encoding="utf-8")
    _git(source_repo, "add", "a.txt")
    unreadable(_loose_object(source_repo, old_blob))
    with caplog.at_level(logging.WARNING, logger="sandbox_executor.git"):
        res = run_git(["commit", "-m", "x", *extra], cwd=str(source_repo), check=True)
    if UNREADABLE_LINE not in res.stderr:
        pytest.skip("git did not read the old blob for the commit summary, so the failure line was not reproduced")
    assert res.returncode == 0
    assert int(_git(source_repo, "rev-list", "--count", "HEAD")) == commits_before + 1
    assert [command for command in git_runs if "commit" in command] == [["git", "commit", "-m", "x", *extra]]
    assert any(old_blob in record.getMessage() and "landed" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize("destination_existed", [False, True])
def test_real_clone_whose_checkout_fails_is_not_run_again(
    source_repo: Path,
    tmp_path: Path,
    destination_existed: bool,
    unreadable: Callable[[Path], None],
    git_runs: list[list[str]],
) -> None:
    destination = tmp_path / "copy"
    if destination_existed:
        destination.mkdir()
    unreadable(_loose_object(source_repo, _git(source_repo, "rev-parse", "HEAD:a.txt").strip()))
    with pytest.raises(UnreadableObjectGitError) as exc_info:
        run_git(["clone", "--quiet", str(source_repo), str(destination)], check=True)
    note = str(exc_info.value).splitlines()[0]
    assert note.startswith("git could not read object")
    assert "resumable" in note
    assert note.endswith("not run again: the clone destination exists")
    assert [command for command in git_runs if "clone" in command] == [
        ["git", "clone", "--quiet", str(source_repo), str(destination)]
    ]
    assert destination.is_dir()


@pytest.fixture
def no_real_wait(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []
    monkeypatch.setattr(git_object_retry, "wait_before_retry", recorded.append)
    return recorded


@pytest.fixture
def mode_restored() -> Iterator[Callable[[Path], None]]:
    original_modes: dict[Path, int] = {}

    def remember(path: Path) -> None:
        original_modes[path] = stat.S_IMODE(path.stat().st_mode)

    try:
        yield remember
    finally:
        for path, mode in original_modes.items():
            path.chmod(mode)


@pytest.fixture
def hooks_dir(source_repo: Path, tmp_path: Path) -> Path:
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    # why: the hermetic global configuration points core.hooksPath at an empty directory, so the repository sets its own
    _git(source_repo, "config", "core.hooksPath", str(hooks))
    return hooks


def _install_hook(hooks: Path, name: str, lines: list[str]) -> None:
    hook = hooks / name
    hook.write_text("\n".join(["#!/bin/sh", *lines, ""]), encoding="utf-8")
    hook.chmod(0o755)


def test_real_commit_whose_hook_staged_a_file_before_the_denied_read_runs_once(
    source_repo: Path,
    tmp_path: Path,
    hooks_dir: Path,
    mode_restored: Callable[[Path], None],
    no_real_wait: list[float],
) -> None:
    hook_runs = tmp_path / "hook-runs.txt"
    head = _git(source_repo, "rev-parse", "HEAD")
    root_tree = _git(source_repo, "rev-parse", "HEAD^{tree}")
    root_tree_object = _loose_object(source_repo, root_tree)
    mode_restored(root_tree_object)
    _install_hook(
        hooks_dir,
        "pre-commit",
        [
            f"echo run >> '{hook_runs}'",
            "echo hooked > hooked.txt",
            "git add hooked.txt",
            f"chmod 000 '{root_tree_object}'",
        ],
    )
    index_before = _git(source_repo, "ls-files", "--stage")
    res = run_git(["commit", "-m", "x"], cwd=str(source_repo), check=False)
    if UNREADABLE_LINE not in res.stderr:
        pytest.skip("the root tree of HEAD stayed readable for this user, so the denied read was not reproduced")
    assert res.returncode != 0
    assert f"{UNREADABLE_LINE} {root_tree}: Permission denied" in res.stderr
    assert _git(source_repo, "rev-parse", "HEAD") == head
    assert _git(source_repo, "ls-files", "--stage") != index_before
    assert hook_runs.read_text(encoding="utf-8").splitlines() == ["run"]
    assert no_real_wait == []
    assert res.stderr.splitlines()[0].endswith("not run again: the first run changed the index")


def test_real_commit_whose_hook_changed_nothing_in_the_repository_runs_once(
    source_repo: Path,
    tmp_path: Path,
    hooks_dir: Path,
    mode_restored: Callable[[Path], None],
    no_real_wait: list[float],
) -> None:
    hook_runs = tmp_path / "hook-runs.txt"
    root_tree = _git(source_repo, "rev-parse", "HEAD^{tree}")
    root_tree_object = _loose_object(source_repo, root_tree)
    mode_restored(root_tree_object)
    _install_hook(hooks_dir, "pre-commit", [f"echo run >> '{hook_runs}'", f"chmod 000 '{root_tree_object}'"])
    (source_repo / "a.txt").write_text("changed\n", encoding="utf-8")
    _git(source_repo, "add", "a.txt")
    state_before = [_git(source_repo, *read) for read in (["rev-parse", "HEAD"], ["ls-files", "--stage"])]
    res = run_git(["commit", "-m", "x"], cwd=str(source_repo), check=False)
    if UNREADABLE_LINE not in res.stderr:
        pytest.skip("the root tree of HEAD stayed readable for this user, so the denied read was not reproduced")
    assert res.returncode != 0
    assert [_git(source_repo, *read) for read in (["rev-parse", "HEAD"], ["ls-files", "--stage"])] == state_before
    assert hook_runs.read_text(encoding="utf-8").splitlines() == ["run"]
    assert no_real_wait == []
    assert res.stderr.splitlines()[0].endswith(
        "not run again: a hook could have run and changed something outside the repository"
    )


def test_real_batch_check_gets_the_held_input_on_both_attempts(source_repo: Path, no_real_wait: list[float]) -> None:
    head = _git(source_repo, "rev-parse", "HEAD")
    command = ["git", "cat-file", "--batch-check"]
    inputs: list[str] = []

    def attempt(stdin_text: str) -> subprocess.CompletedProcess[str]:
        inputs.append(stdin_text)
        res = subprocess.run(command, cwd=source_repo, input=stdin_text, capture_output=True, text=True, check=False)
        if len(inputs) > 1:
            return res
        return subprocess.CompletedProcess(command, 128, "", f"error: {UNREADABLE_LINE} {head}: Permission denied\n")

    res = run_completed_with_object_retry(
        command, attempt, subprocess_probe(str(source_repo), None), stdin_text="HEAD\n"
    )
    assert inputs == ["HEAD\n", "HEAD\n"]
    assert no_real_wait == [0.5]
    assert res.returncode == 0
    assert res.stdout.startswith(f"{head} commit ")


def test_real_allow_empty_commit_that_landed_under_git_dir_is_made_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_real_wait: list[float]
) -> None:
    named, opened = tmp_path / "named", tmp_path / "opened"
    for repo in (named, opened):
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "commit", "-q", "--allow-empty", "-m", "base")
    denied_object = _git(named, "rev-parse", "HEAD")
    monkeypatch.setenv("GIT_DIR", str(named / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(named))
    commits_when_reported: list[int] = []

    def runner_keeping_the_environment(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        res = subprocess.run(cmd, cwd=kwargs["cwd"], capture_output=True, text=True, check=False)
        if "commit" not in cmd or commits_when_reported:
            return res
        commits_when_reported.append(int(_git(named, "rev-list", "--count", "HEAD")))
        denied = f"error: {UNREADABLE_LINE} {denied_object}: Permission denied\nfatal: unable to read {denied_object}\n"
        return subprocess.CompletedProcess(cmd, 128, res.stdout, denied)

    res = GitRepository(opened, runner=runner_keeping_the_environment).run(
        ["commit", "-q", "--allow-empty", "-m", "x"], check=False
    )
    monkeypatch.delenv("GIT_DIR")
    monkeypatch.delenv("GIT_WORK_TREE")
    assert commits_when_reported == [2]
    assert int(_git(opened, "rev-list", "--count", "HEAD")) == 1
    assert res.returncode == 0
    assert int(_git(named, "rev-list", "--count", "HEAD")) == 2


@pytest.fixture
def missing_blob(source_repo: Path) -> str:
    blob = _git(source_repo, "rev-parse", "HEAD:a.txt")
    (source_repo / "a.txt").write_text("changed\n", encoding="utf-8")
    _loose_object(source_repo, blob).unlink()
    return blob


def test_real_missing_object_halts_once_and_says_how_to_resume(
    source_repo: Path, missing_blob: str, git_runs: list[list[str]]
) -> None:
    told_by_git = subprocess.run(["git", "diff", "HEAD"], cwd=source_repo, capture_output=True, text=True, check=False)
    git_runs.clear()
    res = run_git(["diff", "HEAD"], cwd=str(source_repo), check=False)
    assert told_by_git.returncode != 0
    assert any(missing_blob in line for line in told_by_git.stderr.splitlines())
    assert "Permission denied" not in told_by_git.stderr
    assert res.returncode == told_by_git.returncode
    assert [command for command in git_runs if "diff" in command] == [["git", "diff", "HEAD"]]
    note = res.stderr.splitlines()[0]
    assert missing_blob in note
    assert "restore it, for example by fetching from the remote, then resume the flow" in note
    assert res.stderr.splitlines()[1:] == told_by_git.stderr.splitlines()


def test_real_missing_object_raises_with_the_resume_note_first(source_repo: Path, missing_blob: str) -> None:
    with pytest.raises(UnreadableObjectGitError) as exc_info:
        run_git(["diff", "HEAD"], cwd=str(source_repo), check=True)
    error = exc_info.value
    assert (error.object_id, error.returncode) == (missing_blob, 128)
    assert str(error).splitlines()[0] == missing_object_note(missing_blob)
    assert error.stderr.splitlines()[0] == missing_object_note(missing_blob)


def test_real_missing_object_through_a_raising_runner_keeps_the_error_type_with_the_note_first(
    source_repo: Path, missing_blob: str
) -> None:
    runs: list[list[str]] = []

    def raising_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        runs.append(list(cmd))
        return subprocess.run(cmd, cwd=kwargs["cwd"], capture_output=True, text=True, check=kwargs["check"])

    with pytest.raises(subprocess.CalledProcessError) as exc_info:
        GitRepository(source_repo, runner=raising_runner).run(["checkout", "-f", "--detach", "HEAD"])
    assert [command for command in runs if "checkout" in command] == [["git", "checkout", "-f", "--detach", "HEAD"]]
    assert exc_info.value.returncode != 0
    assert str(exc_info.value).splitlines()[0] == missing_object_note(missing_blob)
    assert exc_info.value.stderr.splitlines()[0] == missing_object_note(missing_blob)
    assert f"unable to read sha1 file of a.txt ({missing_blob})" in exc_info.value.stderr
