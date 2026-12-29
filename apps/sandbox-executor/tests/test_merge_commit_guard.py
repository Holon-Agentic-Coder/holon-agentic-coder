from __future__ import annotations

import ast
import logging
import os
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from sandbox_executor import git_object_retry, merge_commit_guard
from sandbox_executor.flow import parent_branch_refresh
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.stages import codemod_continuation
from sandbox_executor.git import run_git
from sandbox_executor.git_object_retry import WaitBudget
from sandbox_executor.merge_commit_guard import (
    MERGED_TIP_REF_PREFIX,
    RECORDED_HEAD_REF_PREFIX,
    STRAY_COMMIT_REF_PREFIX,
    MergeGuardError,
    MergeRecord,
    end_failed_merge,
    merge_parents_error,
    push_refusal,
    record_merge,
    recorded_merge,
    resumed_merge,
    settle_leftover_merge,
    start_merge,
    verify_merge_commit,
)

from tests.process_helpers import checked_git

MERGE_TARGET = ["merge", "--no-ff", "--no-commit", "target"]
CONCLUDE = ["commit", "-q", "--no-edit"]
PLANTED_SECRET = "ghp_PLANTEDSECRET0123"
HEAD_QUESTION = ["rev-parse", "--verify", "HEAD"]
PARENTS = ("rev-list", "--parents", "-n", "1")

needs_denied_read = pytest.mark.skipif(os.geteuid() == 0, reason="root can read a mode-000 loose object")

Answer = Callable[[list[str]], subprocess.CompletedProcess[str] | None]


@dataclass
class SpyGit:
    repo: Path
    answers: list[Answer] = field(default_factory=list)
    commands: list[list[str]] = field(default_factory=list)
    exit_codes: list[int] = field(default_factory=list)

    def __call__(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        self.commands.append(list(args))
        injected = (answer(args) for answer in self.answers)
        result = next((answer for answer in injected if answer is not None), None)
        if result is None:
            result = run_git(args, cwd=str(self.repo), check=False)
        self.exit_codes.append(result.returncode)
        return result

    def ran(self, *prefix: str) -> list[list[str]]:
        return [command for command in self.commands if command[: len(prefix)] == list(prefix)]

    def exit_codes_of(self, *prefix: str) -> list[int]:
        return [
            code
            for command, code in zip(self.commands, self.exit_codes, strict=True)
            if command[: len(prefix)] == list(prefix)
        ]


def is_forbidden(command: list[str]) -> bool:
    return (
        command[:1] in (["clean"], ["stash"], ["push"])
        or (command[:1] == ["reset"] and "--hard" in command)
        or (command[:2] == ["update-ref", "-d"] and command[2].startswith(STRAY_COMMIT_REF_PREFIX))
    )


def commit_file(repo: Path, name: str, text: str) -> str:
    (repo / name).write_text(text, encoding="utf-8")
    checked_git(repo, "add", name)
    checked_git(repo, "commit", "-q", "-m", f"add {name}")
    return checked_git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    hooks = tmp_path / "hooks"
    repo.mkdir()
    hooks.mkdir()
    checked_git(repo, "init", "-q", "-b", "main")
    # why: the hermetic global configuration points core.hooksPath at an empty directory, so the repository sets its own
    checked_git(repo, "config", "core.hooksPath", str(hooks))
    commit_file(repo, "base.txt", "base\n")
    checked_git(repo, "checkout", "-q", "-b", "target")
    commit_file(repo, "target.txt", "target\n")
    checked_git(repo, "checkout", "-q", "-b", "work", "main")
    commit_file(repo, "work.txt", "work\n")
    return repo


@pytest.fixture
def git(repo: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[SpyGit]:
    spy = SpyGit(repo)

    def spied_host_git(args: list[str], cwd: str | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
        spy.commands.append(list(args))
        result = run_git(args, cwd=cwd, check=check)
        spy.exit_codes.append(result.returncode)
        return result

    monkeypatch.setattr(merge_commit_guard, "run_git", spied_host_git)
    yield spy
    assert [command for command in spy.commands if is_forbidden(command)] == []


@pytest.fixture(autouse=True)
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []
    monkeypatch.setattr(merge_commit_guard, "wait_between_attempts", recorded.append)
    return recorded


@pytest.fixture
def readable_again() -> Iterator[Callable[[Path], Path]]:
    blocked: list[Path] = []

    def remember(path: Path) -> Path:
        blocked.append(path)
        return path

    try:
        yield remember
    finally:
        for path in blocked:
            path.chmod(0o444)


def refs_under(repo: Path, prefix: str) -> dict[str, str]:
    listed = checked_git(repo, "for-each-ref", "--format=%(refname) %(objectname)", prefix)
    return dict(line.split(" ", 1) for line in listed.splitlines())


def loose_object(repo: Path, object_id: str) -> Path:
    return repo / ".git" / "objects" / object_id[:2] / object_id[2:]


def install_hook(repo: Path, name: str, *lines: str) -> Path:
    marker = repo.parent / f"{name}-fired.txt"
    hook = Path(checked_git(repo, "config", "core.hooksPath")) / name
    hook.write_text("\n".join(["#!/bin/sh", f"echo fired >> '{marker}'", *lines, ""]), encoding="utf-8")
    hook.chmod(0o755)
    return marker


STRAY_HOOKS = {
    "parentless": "",
    "single parent": '-p "$(git rev-parse HEAD^1)"',
    "parents in the wrong order": '-p "$(git rev-parse HEAD^2)" -p "$(git rev-parse HEAD^1)"',
}


def install_stray_commit_hook(repo: Path, parents: str = "", hook: str = "post-commit") -> Path:
    return install_hook(
        repo,
        hook,
        f"stray=$(git commit-tree \"$(git rev-parse 'HEAD^{{tree}}')\" {parents} -m stray) || exit 1",
        'git update-ref HEAD "$stray"',
    )


def write_stray_commit(repo: Path) -> str:
    stray = checked_git(repo, "commit-tree", checked_git(repo, "rev-parse", "HEAD^{tree}"), "-m", "stray")
    checked_git(repo, "update-ref", "HEAD", stray)
    return stray


def answer_for(prefix: list[str], exit_code: int, stdout: str = "", stderr: str = "") -> Answer:
    def answer(args: list[str]) -> subprocess.CompletedProcess[str] | None:
        return subprocess.CompletedProcess(args, exit_code, stdout, stderr) if args[: len(prefix)] == prefix else None

    return answer


def _merge_with_stray_commit(repo: Path, git: SpyGit) -> tuple[MergeRecord, str]:
    marker = install_stray_commit_hook(repo)
    record = record_merge(git, "target")
    assert start_merge(git, record, MERGE_TARGET).in_progress
    assert git(CONCLUDE).returncode == 0
    assert marker.exists()
    stray = checked_git(repo, "rev-parse", "HEAD")
    assert stray != record.head and checked_git(repo, *PARENTS, "HEAD").split()[1:] == []
    return record, stray


def test_record_lives_in_private_refs_during_the_merge_and_is_gone_after_a_right_commit(
    repo: Path, git: SpyGit
) -> None:
    head, tip = checked_git(repo, "rev-parse", "HEAD"), checked_git(repo, "rev-parse", "target")
    record = record_merge(git, "target")
    assert record == MergeRecord("work", head, tip)
    assert refs_under(repo, "refs/holon/merge-record/") == {
        f"{RECORDED_HEAD_REF_PREFIX}work": head,
        f"{MERGED_TIP_REF_PREFIX}work": tip,
    }
    assert sorted(refs_under(repo, "refs/heads/")) == ["refs/heads/main", "refs/heads/target", "refs/heads/work"]
    assert recorded_merge(git) == record
    start = start_merge(git, record, MERGE_TARGET)
    assert (start.exit_code, start.in_progress) == (0, True)
    assert git(CONCLUDE).returncode == 0
    ending = verify_merge_commit(git, record)
    assert ending.landed and checked_git(repo, *PARENTS, "HEAD").split()[1:] == [head, tip]
    assert refs_under(repo, "refs/holon/") == {}
    assert recorded_merge(git) is None


def test_unborn_head_starts_no_merge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    unborn = tmp_path / "unborn"
    unborn.mkdir()
    checked_git(unborn, "init", "-q", "-b", "main")
    git = SpyGit(unborn)
    with pytest.raises(MergeGuardError, match="HEAD cannot be read"):
        start_merge(git, record_merge(git, "target"), MERGE_TARGET)
    assert git.ran("merge") == []


@pytest.mark.parametrize(
    ("refused", "words"),
    [
        (answer_for(HEAD_QUESTION, 0), "HEAD cannot be read"),
        (answer_for(["symbolic-ref"], 0), "branch or HEAD cannot be read"),
        (answer_for(["update-ref"], 1, stderr="fatal: cannot lock ref"), "cannot be written: fatal: cannot lock ref"),
        (answer_for(["for-each-ref"], 128, stderr="fatal: bad ref store"), "cannot be read: fatal: bad ref store"),
    ],
    ids=["empty answer for HEAD", "no branch", "refused update-ref", "unreadable record"],
)
def test_a_record_that_cannot_be_written_starts_no_merge(repo: Path, git: SpyGit, refused: Answer, words: str) -> None:
    git.answers.append(refused)
    with pytest.raises(MergeGuardError, match=words):
        start_merge(git, record_merge(git, "target"), MERGE_TARGET)
    assert git.ran("merge") == []
    assert not (repo / ".git" / "MERGE_HEAD").exists()


def test_tip_that_does_not_resolve_starts_no_merge(repo: Path, git: SpyGit) -> None:
    with pytest.raises(MergeGuardError, match="no-such-branch"):
        record_merge(git, "no-such-branch")
    assert refs_under(repo, "refs/holon/") == {}


def test_fast_forward_to_the_merged_tip_is_right(repo: Path, git: SpyGit) -> None:
    checked_git(repo, "checkout", "-q", "-b", "behind", "main")
    record = record_merge(git, "target")
    start = start_merge(git, record, ["merge", "--no-edit", "target"])
    assert (start.exit_code, start.in_progress) == (0, False)
    ending = verify_merge_commit(git, record)
    assert (
        ending.landed
        and checked_git(repo, "rev-parse", "HEAD") == checked_git(repo, "rev-parse", "target") == record.merged_tip
    )
    assert refs_under(repo, "refs/holon/") == {}
    assert git.ran("reset") == []


def test_commit_reported_as_failed_after_git_wrote_it_with_both_parents_is_right(repo: Path, git: SpyGit) -> None:
    def written_then_128(args: list[str]) -> subprocess.CompletedProcess[str] | None:
        if args[:1] != ["commit"]:
            return None
        written = run_git(args, cwd=str(repo), check=False)
        assert written.returncode == 0
        return subprocess.CompletedProcess(args, 128, "", "fatal: unable to write the commit summary")

    git.answers.append(written_then_128)
    record = record_merge(git, "target")
    start_merge(git, record, MERGE_TARGET)
    assert git(CONCLUDE).returncode == 128
    ending = verify_merge_commit(git, record)
    assert ending.landed and not ending.unchanged
    assert checked_git(repo, *PARENTS, "HEAD").split()[1:] == [record.head, record.merged_tip]
    assert git.ran("reset") == [] and git.ran("merge", "--abort") == []


@pytest.mark.parametrize("parents", STRAY_HOOKS.values(), ids=STRAY_HOOKS.keys())
def test_wrong_commit_with_exit_code_zero_is_kept_under_a_ref_and_the_branch_is_put_back(
    repo: Path, git: SpyGit, parents: str
) -> None:
    marker = install_stray_commit_hook(repo, parents)
    record = record_merge(git, "target")
    start_merge(git, record, MERGE_TARGET)
    assert git(CONCLUDE).returncode == 0
    stray = checked_git(repo, "rev-parse", "HEAD")
    assert marker.exists() and stray != record.head
    assert checked_git(repo, *PARENTS, "HEAD").split()[1:] != [record.head, record.merged_tip]
    ending = verify_merge_commit(git, record)
    assert not ending.landed and not ending.unchanged
    assert checked_git(repo, "rev-parse", "HEAD") == record.head
    assert checked_git(repo, "symbolic-ref", "--short", "HEAD") == "work"
    assert refs_under(repo, STRAY_COMMIT_REF_PREFIX) == {f"{STRAY_COMMIT_REF_PREFIX}{stray}": stray}
    assert stray in ending.message and record.head in ending.message
    assert "unchanged" not in ending.message
    assert checked_git(repo, "status", "--porcelain") == ""
    assert not (repo / "target.txt").exists()
    assert refs_under(repo, "refs/holon/merge-record/") == {}
    stray_ref_at = git.commands.index(["update-ref", f"{STRAY_COMMIT_REF_PREFIX}{stray}", stray])
    assert stray_ref_at < git.commands.index(["reset", "--merge", record.head])


def test_commit_refused_by_a_hook_ends_the_merge_and_says_unchanged(
    repo: Path, git: SpyGit, caplog: pytest.LogCaptureFixture
) -> None:
    marker = install_hook(repo, "pre-commit", "exit 1")
    record = record_merge(git, "target")
    start_merge(git, record, MERGE_TARGET)
    assert git(CONCLUDE).returncode != 0
    assert marker.exists() and (repo / ".git" / "MERGE_HEAD").exists()
    with caplog.at_level(logging.DEBUG, logger="sandbox_executor"):
        ending = verify_merge_commit(git, record)
    assert not ending.landed and ending.unchanged
    assert f"is unchanged at {record.head}" in ending.message
    assert checked_git(repo, "rev-parse", "HEAD") == record.head and not (repo / ".git" / "MERGE_HEAD").exists()
    assert refs_under(repo, "refs/holon/") == {}
    assert git.ran("reset") == []
    assert caplog.records == []


def test_stray_commit_with_a_failing_exit_code_is_put_back_and_uncommitted_files_keep_their_content(
    repo: Path, git: SpyGit
) -> None:
    def stray_then_128(args: list[str]) -> subprocess.CompletedProcess[str] | None:
        if args[:1] != ["commit"]:
            return None
        assert run_git(args, cwd=str(repo), check=False).returncode == 0
        write_stray_commit(repo)
        return subprocess.CompletedProcess(args, 128, "", "fatal: cannot update the ref 'HEAD'")

    git.answers.append(stray_then_128)
    (repo / "work.txt").write_text("work\nnot staged\n", encoding="utf-8")
    (repo / "untracked.txt").write_text("not tracked\n", encoding="utf-8")
    record = record_merge(git, "target")
    start_merge(git, record, MERGE_TARGET)
    assert git(CONCLUDE).returncode == 128
    stray = checked_git(repo, "rev-parse", "HEAD")
    assert stray != record.head and checked_git(repo, *PARENTS, "HEAD").split()[1:] == []
    ending = verify_merge_commit(git, record)
    assert git.exit_codes_of("merge", "--abort") == [128]
    assert not ending.landed and not ending.unchanged
    assert checked_git(repo, "rev-parse", "HEAD") == record.head
    assert stray in ending.message and record.head in ending.message
    assert refs_under(repo, STRAY_COMMIT_REF_PREFIX) == {f"{STRAY_COMMIT_REF_PREFIX}{stray}": stray}
    assert (repo / "work.txt").read_text(encoding="utf-8") == "work\nnot staged\n"
    assert (repo / "untracked.txt").read_text(encoding="utf-8") == "not tracked\n"
    assert checked_git(repo, "status", "--porcelain", strip=False) == " M work.txt\n?? untracked.txt\n"


def test_failing_abort_of_an_open_merge_is_put_back_with_reset_merge(repo: Path, git: SpyGit) -> None:
    git.answers.append(answer_for(["merge", "--abort"], 128, stderr="fatal: unable to write the index"))
    record = record_merge(git, "target")
    start_merge(git, record, MERGE_TARGET)
    assert (repo / ".git" / "MERGE_HEAD").exists()
    ending = end_failed_merge(git, record)
    assert git.exit_codes_of("merge", "--abort") == [128]
    assert git.ran("reset") == [["reset", "--merge", record.head]]
    assert not ending.landed and ending.unchanged
    assert checked_git(repo, "rev-parse", "HEAD") == record.head and not (repo / ".git" / "MERGE_HEAD").exists()
    assert checked_git(repo, "status", "--porcelain") == ""
    assert refs_under(repo, "refs/holon/") == {}


def test_staged_work_is_kept_when_the_branch_is_already_back(repo: Path, git: SpyGit) -> None:
    record = record_merge(git, "target")
    (repo / "staged.txt").write_text("staged before the merge\n", encoding="utf-8")
    checked_git(repo, "add", "staged.txt")
    ending = end_failed_merge(git, record)
    assert git.exit_codes_of("merge", "--abort") == [128]
    assert ending.unchanged and git.ran("reset") == []
    assert checked_git(repo, "status", "--porcelain") == "A  staged.txt"


def test_reset_that_fails_once_is_run_again_after_one_wait(repo: Path, git: SpyGit, waits: list[float]) -> None:
    record, stray = _merge_with_stray_commit(repo, git)
    refusals = [subprocess.CompletedProcess(["reset"], 1, "", "fatal: unable to write the index")]
    git.answers.append(lambda args: refusals.pop() if args[:1] == ["reset"] and refusals else None)
    ending = verify_merge_commit(git, record)
    assert git.exit_codes_of("reset", "--merge") == [1, 0]
    assert waits == [5.0]
    assert not ending.landed and checked_git(repo, "rev-parse", "HEAD") == record.head
    assert stray in ending.message
    assert refs_under(repo, "refs/holon/merge-record/") == {}


def test_reset_that_always_fails_raises_with_both_commits_and_keeps_the_record(
    repo: Path, git: SpyGit, waits: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    record, stray = _merge_with_stray_commit(repo, git)
    git.answers.append(answer_for(["reset"], 1, stderr=f"fatal: unable to write the index {PLANTED_SECRET}"))
    with (
        caplog.at_level(logging.WARNING, logger="sandbox_executor.merge_commit_guard"),
        pytest.raises(MergeGuardError) as raised,
    ):
        verify_merge_commit(git, record)
    message = str(raised.value)
    assert stray in message and record.head in message and "'work'" in message
    assert f"{RECORDED_HEAD_REF_PREFIX}work" in message
    assert "unchanged" not in message
    assert PLANTED_SECRET not in message and PLANTED_SECRET not in caplog.text
    assert len(git.ran("reset", "--merge")) == 3
    assert waits == [5.0, 15.0]
    assert checked_git(repo, "rev-parse", "HEAD") == stray
    assert refs_under(repo, "refs/holon/merge-record/") == {
        f"{RECORDED_HEAD_REF_PREFIX}work": record.head,
        f"{MERGED_TIP_REF_PREFIX}work": record.merged_tip,
    }
    assert refs_under(repo, STRAY_COMMIT_REF_PREFIX) == {f"{STRAY_COMMIT_REF_PREFIX}{stray}": stray}
    assert [entry.message.count("attempt") for entry in caplog.records] == [1, 1, 1]


def test_stray_ref_that_cannot_be_written_stops_the_reset(repo: Path, git: SpyGit) -> None:
    record, stray = _merge_with_stray_commit(repo, git)
    git.answers.append(answer_for(["update-ref", f"{STRAY_COMMIT_REF_PREFIX}{stray}"], 1, stderr="fatal: no space"))
    with pytest.raises(MergeGuardError, match="the ref of the stray commit cannot be written"):
        verify_merge_commit(git, record)
    assert git.ran("reset") == []
    assert checked_git(repo, "rev-parse", "HEAD") == stray


def test_unreadable_head_after_the_commit_raises_and_keeps_the_record(repo: Path, git: SpyGit) -> None:
    record = record_merge(git, "target")
    start_merge(git, record, MERGE_TARGET)
    assert git(CONCLUDE).returncode == 0
    git.answers.append(answer_for(HEAD_QUESTION, 0))
    for settle in (verify_merge_commit, end_failed_merge):
        with pytest.raises(MergeGuardError) as raised:
            settle(git, record)
        assert record.head in str(raised.value) and "'work'" in str(raised.value)
        assert "unchanged" not in str(raised.value)
    assert sorted(refs_under(repo, "refs/holon/merge-record/")) == [
        f"{RECORDED_HEAD_REF_PREFIX}work",
        f"{MERGED_TIP_REF_PREFIX}work",
    ]


def test_merge_that_never_begins_once_is_run_again(repo: Path, git: SpyGit, monkeypatch: pytest.MonkeyPatch) -> None:
    in_the_way = repo / "target.txt"
    in_the_way.write_text("not tracked\n", encoding="utf-8")
    waited: list[float] = []

    def remove_the_file(seconds: float) -> None:
        waited.append(seconds)
        in_the_way.unlink()

    monkeypatch.setattr(merge_commit_guard, "wait_between_attempts", remove_the_file)
    record = record_merge(git, "target")
    start = start_merge(git, record, MERGE_TARGET)
    assert git.exit_codes_of("merge") == [2, 0]
    assert waited == [5.0]
    assert (start.exit_code, start.in_progress) == (0, True)
    assert git.ran("commit") == []


def test_file_changed_during_the_wait_is_not_taken_for_a_part_way_merge(
    repo: Path, git: SpyGit, monkeypatch: pytest.MonkeyPatch
) -> None:
    (repo / "target.txt").write_text("not tracked\n", encoding="utf-8")

    def write_another_file(seconds: float) -> None:
        (repo / f"written-in-wait-{seconds:.0f}.txt").write_text("not of the merge\n", encoding="utf-8")

    monkeypatch.setattr(merge_commit_guard, "wait_between_attempts", write_another_file)
    start = start_merge(git, record_merge(git, "target"), MERGE_TARGET)
    assert git.exit_codes_of("merge") == [2, 2, 2]
    assert "would be overwritten by merge" in start.git_text and "part-way" not in start.git_text


def test_merge_that_never_begins_is_tried_three_times_and_never_reaches_the_commit(
    repo: Path, git: SpyGit, waits: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    secret_file = f"{PLANTED_SECRET}.txt"
    checked_git(repo, "checkout", "-q", "target")
    commit_file(repo, secret_file, "tracked on the target\n")
    checked_git(repo, "checkout", "-q", "work")
    (repo / secret_file).write_text("not tracked\n", encoding="utf-8")
    index_before = checked_git(repo, "ls-files", "--stage")
    status_before = checked_git(repo, "status", "--porcelain")
    record = record_merge(git, "target")
    with caplog.at_level(logging.WARNING, logger="sandbox_executor.merge_commit_guard"):
        start = start_merge(git, record, MERGE_TARGET)
    assert git.exit_codes_of("merge") == [2, 2, 2]
    assert waits == [5.0, 15.0]
    assert (start.exit_code, start.in_progress) == (2, False)
    assert "would be overwritten by merge" in start.git_text
    assert caplog.text.count("would be overwritten by merge") == 3
    assert [f"attempt {number}" in entry.message for number, entry in enumerate(caplog.records, start=1)] == [True] * 3
    assert PLANTED_SECRET not in caplog.text and PLANTED_SECRET not in start.git_text
    assert "*******" in caplog.text
    ending = end_failed_merge(git, record)
    assert not ending.landed and ending.unchanged
    assert git.ran("commit") == [] and git.ran("reset") == []
    assert checked_git(repo, "rev-parse", "HEAD") == record.head
    assert checked_git(repo, "ls-files", "--stage") == index_before
    assert checked_git(repo, "status", "--porcelain") == status_before
    assert (repo / secret_file).read_text(encoding="utf-8") == "not tracked\n"
    assert refs_under(repo, "refs/holon/") == {}


@needs_denied_read
def test_merge_that_stops_part_way_is_not_run_again_and_gives_the_first_text_of_git_and_the_file_it_left(
    repo: Path,
    git: SpyGit,
    waits: list[float],
    monkeypatch: pytest.MonkeyPatch,
    readable_again: Callable[[Path], Path],
) -> None:
    monkeypatch.setattr(git_object_retry, "retry_wait_budget", WaitBudget())
    monkeypatch.setattr(git_object_retry, "wait_before_retry", lambda _seconds: None)
    checked_git(repo, "checkout", "-q", "target")
    commit_file(repo, "aaa.txt", "written before git stops\n")
    commit_file(repo, "zzz.txt", "never read\n")
    blob = checked_git(repo, "rev-parse", "HEAD:zzz.txt")
    checked_git(repo, "checkout", "-q", "work")
    (repo / "mine.txt").write_text("not tracked\n", encoding="utf-8")
    record = record_merge(git, "target")
    readable_again(loose_object(repo, blob)).chmod(0o000)
    start = start_merge(git, record, MERGE_TARGET)
    assert len(git.ran("merge")) == 1 and waits == []
    assert start.exit_code != 0 and not start.in_progress
    assert blob in start.git_text and "would be overwritten by merge" not in start.git_text
    assert "it stopped part-way and changed aaa.txt" in start.git_text and "mine.txt" not in start.git_text
    assert (repo / "aaa.txt").exists() and (repo / "mine.txt").read_text(encoding="utf-8") == "not tracked\n"
    assert end_failed_merge(git, record).unchanged


def test_merge_is_not_run_again_when_git_status_cannot_show_the_files(
    repo: Path, git: SpyGit, waits: list[float]
) -> None:
    (repo / "target.txt").write_text("not tracked\n", encoding="utf-8")
    git.answers.append(answer_for(["status"], 128, stderr="fatal: index file corrupt"))
    start = start_merge(git, record_merge(git, "target"), MERGE_TARGET)
    assert git.exit_codes_of("merge") == [2] and waits == []
    assert "would be overwritten by merge" in start.git_text
    assert "git status cannot show whether it changed files" in start.git_text


def test_conflicted_merge_is_not_run_again(repo: Path, git: SpyGit, waits: list[float]) -> None:
    commit_file(repo, "target.txt", "another line\n")
    record = record_merge(git, "target")
    start = start_merge(git, record, MERGE_TARGET)
    assert git.exit_codes_of("merge") == [1]
    assert (start.exit_code, start.in_progress) == (1, True)
    assert waits == []
    ending = end_failed_merge(git, record)
    assert (
        ending.unchanged
        and checked_git(repo, "rev-parse", "HEAD") == record.head
        and not (repo / ".git" / "MERGE_HEAD").exists()
    )


@needs_denied_read
def test_unreadable_target_commit_during_the_merge_commit_ends_the_merge(
    repo: Path, git: SpyGit, monkeypatch: pytest.MonkeyPatch, readable_again: Callable[[Path], Path]
) -> None:
    monkeypatch.setattr(git_object_retry, "retry_wait_budget", WaitBudget())
    monkeypatch.setattr(git_object_retry, "wait_before_retry", lambda _seconds: None)
    tip_object = readable_again(loose_object(repo, checked_git(repo, "rev-parse", "target")))
    marker = install_hook(repo, "pre-commit", f"chmod 000 '{tip_object}'")
    record = record_merge(git, "target")
    start_merge(git, record, MERGE_TARGET)
    commit = git(CONCLUDE)
    assert marker.exists() and commit.returncode != 0
    assert not os.access(tip_object, os.R_OK)
    ending = verify_merge_commit(git, record)
    assert not ending.landed
    assert checked_git(repo, "rev-parse", "HEAD") == record.head
    assert refs_under(repo, "refs/holon/merge-record/") == {}
    assert refs_under(repo, "refs/heads/")["refs/heads/work"] == record.head


def test_host_does_not_refuse_where_no_record_can_be(repo: Path, git: SpyGit, tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    assert push_refusal(str(tmp_path / "missing"), "work", "HEAD") is None
    assert push_refusal(str(plain), "work", "HEAD") is None
    assert push_refusal(str(repo), "work", "HEAD") is None
    assert git.ran("update-ref") == []


def _recorded_then(repo: Path, git: SpyGit, state: str) -> MergeRecord:
    record = record_merge(git, "target")
    if state == "merged tip":
        checked_git(repo, "merge", "-q", "--ff-only", "target")
    if state == "both parents":
        checked_git(repo, "merge", "-q", "--no-ff", "--no-edit", "target")
    return record


@pytest.mark.parametrize("state", ["recorded head", "merged tip", "both parents"])
def test_host_pushes_a_branch_its_record_proves_right_and_removes_the_record(
    repo: Path, git: SpyGit, state: str
) -> None:
    checked_git(repo, "checkout", "-q", "-b", "behind", "main")
    record = _recorded_then(repo, git, state)
    expected = {
        "recorded head": record.head,
        "merged tip": record.merged_tip,
        "both parents": checked_git(repo, "rev-parse", "HEAD"),
    }[state]
    assert checked_git(repo, "rev-parse", "HEAD") == expected
    assert checked_git(repo, *PARENTS, "HEAD").split()[1:] == (
        [record.head, record.merged_tip] if state == "both parents" else checked_git(repo, *PARENTS, "HEAD").split()[1:]
    )
    assert push_refusal(str(repo), "behind", "HEAD") is None
    assert refs_under(repo, "refs/holon/") == {}
    assert push_refusal(str(repo), "behind", "HEAD") is None


def test_host_refuses_a_stray_commit_and_a_commit_built_on_it(repo: Path, git: SpyGit) -> None:
    record = record_merge(git, "target")
    stray = write_stray_commit(repo)
    record_refs = refs_under(repo, "refs/holon/merge-record/")
    for build_on_it in (False, True):
        judged = commit_file(repo, "row.txt", "built on the stray commit\n") if build_on_it else stray
        refusal = push_refusal(str(repo), "work", judged)
        assert refusal is not None
        assert "'work'" in refusal and judged in refusal
        assert record.head in refusal and record.merged_tip in refusal
        assert f"{RECORDED_HEAD_REF_PREFIX}work" in refusal
        assert refs_under(repo, "refs/holon/merge-record/") == record_refs


def test_host_judges_the_pushed_source_when_the_branch_has_no_local_ref(repo: Path, git: SpyGit) -> None:
    head, tip = checked_git(repo, "rev-parse", "HEAD"), checked_git(repo, "rev-parse", "target")
    stray = checked_git(repo, "commit-tree", checked_git(repo, "rev-parse", "HEAD^{tree}"), "-m", "stray")
    checked_git(repo, "update-ref", f"{MERGED_TIP_REF_PREFIX}elsewhere", tip)
    checked_git(repo, "update-ref", f"{RECORDED_HEAD_REF_PREFIX}elsewhere", head)
    assert stray in (push_refusal(str(repo), "elsewhere", stray) or "")
    assert "an unreadable commit" in (push_refusal(str(repo), "elsewhere", "no-such-commit") or "")
    assert push_refusal(str(repo), "elsewhere", head) is None
    assert refs_under(repo, "refs/holon/") == {}


def test_host_refuses_when_the_record_cannot_be_read(repo: Path, git: SpyGit, monkeypatch: pytest.MonkeyPatch) -> None:
    def failing_ref_read(args: list[str], cwd: str | None = None, check: bool = True) -> subprocess.CompletedProcess:
        if args[:1] == ["for-each-ref"]:
            return subprocess.CompletedProcess(args, 128, "", "fatal: bad ref store")
        return run_git(args, cwd=cwd, check=check)

    monkeypatch.setattr(merge_commit_guard, "run_git", failing_ref_read)
    refusal = push_refusal(str(repo), "work", "HEAD")
    assert refusal is not None and "cannot be read" in refusal and "'work'" in refusal


@needs_denied_read
def test_record_is_read_when_the_recorded_commit_is_unreadable(
    repo: Path, git: SpyGit, monkeypatch: pytest.MonkeyPatch, readable_again: Callable[[Path], Path]
) -> None:
    object_waits: list[float] = []
    monkeypatch.setattr(git_object_retry, "retry_wait_budget", WaitBudget())
    monkeypatch.setattr(git_object_retry, "wait_before_retry", object_waits.append)
    record = record_merge(git, "target")
    stray = write_stray_commit(repo)
    head_object = readable_again(loose_object(repo, record.head))
    head_object.chmod(0o000)
    with pytest.raises(subprocess.CalledProcessError):
        checked_git(repo, "cat-file", "-p", record.head)
    assert recorded_merge(git) == record
    refusal = push_refusal(str(repo), "work", stray)
    assert refusal is not None and record.head in refusal and stray in refusal
    assert object_waits == []


def test_leftover_record_is_settled_before_the_next_merge_is_recorded(repo: Path, git: SpyGit) -> None:
    leftover, stray = _merge_with_stray_commit(repo, git)
    (Path(checked_git(repo, "config", "core.hooksPath")) / "post-commit").unlink()
    fresh = record_merge(git, "target")
    assert fresh == leftover and checked_git(repo, "rev-parse", "HEAD") == leftover.head
    assert refs_under(repo, STRAY_COMMIT_REF_PREFIX) == {f"{STRAY_COMMIT_REF_PREFIX}{stray}": stray}
    assert refs_under(repo, "refs/holon/merge-record/") == {
        f"{RECORDED_HEAD_REF_PREFIX}work": leftover.head,
        f"{MERGED_TIP_REF_PREFIX}work": leftover.merged_tip,
    }
    start_merge(git, fresh, MERGE_TARGET)
    assert git(CONCLUDE).returncode == 0
    assert verify_merge_commit(git, fresh).landed
    assert checked_git(repo, *PARENTS, "HEAD").split()[1:] == [leftover.head, leftover.merged_tip]


def _record_the_next_merge(_repo: Path, git: SpyGit) -> None:
    assert recorded_merge(git) != record_merge(git, "main")


def _resume_a_merge_on_the_stray_commit(repo: Path, git: SpyGit) -> None:
    checked_git(repo, "merge", "--no-ff", "--no-commit", "--allow-unrelated-histories", "main")
    # why: the resumed merge was built on the stray commit, so it ends together with the put-back
    with pytest.raises(MergeGuardError, match="MERGE_HEAD cannot be read"):
        resumed_merge(git)


@pytest.mark.parametrize(
    "next_step",
    [lambda _repo, git: settle_leftover_merge(git), _record_the_next_merge, _resume_a_merge_on_the_stray_commit],
    ids=["settle_leftover_merge", "record_merge", "resumed_merge"],
)
def test_put_back_of_a_leftover_record_is_logged_with_both_commits_and_the_stray_ref(
    repo: Path, git: SpyGit, caplog: pytest.LogCaptureFixture, next_step: Callable[[Path, SpyGit], None]
) -> None:
    leftover, stray = _merge_with_stray_commit(repo, git)
    with caplog.at_level(logging.WARNING, logger="sandbox_executor.merge_commit_guard"):
        next_step(repo, git)
    assert checked_git(repo, "rev-parse", "HEAD") == leftover.head
    (line,) = [entry.getMessage() for entry in caplog.records if "was put back" in entry.getMessage()]
    assert f"Branch 'work' was put back from {stray} to {leftover.head}" in line
    assert f"{STRAY_COMMIT_REF_PREFIX}{stray}" in line and "unchanged" not in line


def test_leftover_record_of_a_right_merge_is_settled_without_a_log_line(
    repo: Path, git: SpyGit, caplog: pytest.LogCaptureFixture
) -> None:
    start_merge(git, record_merge(git, "target"), MERGE_TARGET)
    assert git(CONCLUDE).returncode == 0
    merged = checked_git(repo, "rev-parse", "HEAD")
    with caplog.at_level(logging.WARNING, logger="sandbox_executor.merge_commit_guard"):
        settle_leftover_merge(git)
    assert caplog.records == [] and refs_under(repo, "refs/holon/") == {}
    assert checked_git(repo, "rev-parse", "HEAD") == merged


def test_codemod_plan_merge_puts_a_wrong_branch_back_when_it_already_holds_the_plan_tip(
    repo: Path, caplog: pytest.LogCaptureFixture
) -> None:
    git = SpyGit(repo)
    codemod_continuation._merge_plan_tip(str(repo), "work", "target", "main")
    # why: the plan tip is in the recorded HEAD already, so only a leftover record shows that the branch is wrong
    merged = record_merge(git, "target").head
    assert checked_git(repo, *PARENTS, merged).split()[2:] == [checked_git(repo, "rev-parse", "target")]
    wrong = commit_file(repo, "wrong.txt", "wrong\n")
    with caplog.at_level(logging.WARNING, logger="sandbox_executor.merge_commit_guard"):
        codemod_continuation._merge_plan_tip(str(repo), "work", "target", "main")
    assert checked_git(repo, "symbolic-ref", "--short", "HEAD") == "work"
    assert checked_git(repo, "rev-parse", "HEAD") == merged
    assert refs_under(repo, "refs/holon/") == {f"{STRAY_COMMIT_REF_PREFIX}{wrong}": wrong}
    assert not (repo / "wrong.txt").exists() and checked_git(repo, "status", "--porcelain") == ""
    assert f"was put back from {wrong} to {merged}" in caplog.text


def test_plan_branch_refresh_logs_no_merge_when_the_settled_branch_holds_the_tip_of_origin(repo: Path) -> None:
    checked_git(repo, "merge", "-q", "--no-ff", "--no-edit", "target")
    merged, tip = record_merge(SpyGit(repo), "main").head, checked_git(repo, "rev-parse", "target")
    stray = write_stray_commit(repo)
    context = FlowContext(target_worktree=str(repo), intent_data={}, token_reduce=False)
    assert parent_branch_refresh._merge_diverged_remote(context, "work", tip) is None
    assert checked_git(repo, "rev-parse", "HEAD") == merged
    assert refs_under(repo, "refs/holon/") == {f"{STRAY_COMMIT_REF_PREFIX}{stray}": stray}
    (line,) = context.logs
    assert "already holds origin/work" in line and "no merge was made" in line


def test_open_merge_of_another_commit_starts_no_merge_and_stays_open(repo: Path, git: SpyGit) -> None:
    checked_git(repo, "checkout", "-q", "-b", "foreign", "main")
    foreign = commit_file(repo, "foreign.txt", "foreign\n")
    checked_git(repo, "checkout", "-q", "work")
    checked_git(repo, "merge", "--no-ff", "--no-commit", "foreign")
    with pytest.raises(MergeGuardError, match="another merge is open on branch 'work'"):
        start_merge(git, record_merge(git, "target"), MERGE_TARGET)
    assert git.ran("merge") == [] and refs_under(repo, "refs/holon/") == {}
    assert checked_git(repo, "rev-parse", "MERGE_HEAD") == foreign and (repo / "foreign.txt").exists()


def test_first_deletion_of_the_record_that_fails_once_is_run_again(repo: Path, git: SpyGit, waits: list[float]) -> None:
    record = record_merge(git, "target")
    start_merge(git, record, MERGE_TARGET)
    assert git(CONCLUDE).returncode == 0
    refused = answer_for(["update-ref", "-d"], 1, stderr="fatal: cannot lock ref")
    git.answers.append(lambda args: refused(args) if len(git.ran("update-ref", "-d")) == 1 else None)
    assert verify_merge_commit(git, record).landed
    assert git.exit_codes_of("update-ref", "-d") == [1, 0, 0] and waits == [5.0]
    assert refs_under(repo, "refs/holon/") == {}


def test_record_whose_deletion_always_fails_ends_the_step_and_a_right_merge_is_pushed(
    repo: Path, git: SpyGit, waits: list[float]
) -> None:
    record = record_merge(git, "target")
    start_merge(git, record, MERGE_TARGET)
    assert git(CONCLUDE).returncode == 0
    merged = checked_git(repo, "rev-parse", "HEAD")
    git.answers.append(answer_for(["update-ref", "-d"], 1, stderr=f"fatal: cannot lock ref {PLANTED_SECRET}"))
    with pytest.raises(MergeGuardError, match="cannot be removed") as raised:
        verify_merge_commit(git, record)
    assert f"holds the merge of {record.merged_tip} at {merged}" in str(raised.value)
    assert "cannot lock ref" in str(raised.value) and PLANTED_SECRET not in str(raised.value)
    assert len(git.ran("update-ref", "-d")) == 3 and waits == [5.0, 15.0]
    assert recorded_merge(git) == record and checked_git(repo, "rev-parse", "HEAD") == merged
    with pytest.raises(MergeGuardError, match="cannot be removed"):
        record_merge(git, "main")
    assert push_refusal(str(repo), "work", merged) is None
    assert refs_under(repo, "refs/holon/") == {}


def test_host_pushes_a_right_merge_but_no_later_commit_while_the_record_cannot_be_removed(
    repo: Path, git: SpyGit
) -> None:
    record = record_merge(git, "target")
    checked_git(repo, "merge", "-q", "--no-ff", "--no-edit", "target")
    merged = checked_git(repo, "rev-parse", "HEAD")
    lock = repo / ".git" / "packed-refs.lock"
    lock.touch()
    with pytest.raises(MergeGuardError, match="cannot be removed"):
        settle_leftover_merge(git)
    assert push_refusal(str(repo), "work", merged) is None
    assert recorded_merge(git) == record
    later = commit_file(repo, "later.txt", "built on the kept record\n")
    assert later in (push_refusal(str(repo), "work", later) or "")
    with pytest.raises(MergeGuardError, match="cannot be removed") as raised:
        settle_leftover_merge(git)
    assert f"was put back from {later} to {record.head}" in str(raised.value)
    assert refs_under(repo, STRAY_COMMIT_REF_PREFIX) == {f"{STRAY_COMMIT_REF_PREFIX}{later}": later}


def test_tip_ref_left_without_its_head_ref_is_no_record_and_the_merge_counts_as_landed(repo: Path, git: SpyGit) -> None:
    record = record_merge(git, "target")
    start_merge(git, record, MERGE_TARGET)
    assert git(CONCLUDE).returncode == 0
    git.answers.append(answer_for(["update-ref", "-d", f"{MERGED_TIP_REF_PREFIX}work"], 1, stderr="fatal: locked"))
    assert verify_merge_commit(git, record).landed
    assert recorded_merge(git) is None
    assert refs_under(repo, "refs/holon/") == {f"{MERGED_TIP_REF_PREFIX}work": record.merged_tip}


def test_leftover_record_that_cannot_be_settled_starts_no_merge(repo: Path, git: SpyGit) -> None:
    _merge_with_stray_commit(repo, git)
    git.answers.append(answer_for(["reset"], 1, stderr="fatal: unable to write the index"))
    merges_before = len(git.ran("merge"))
    with pytest.raises(MergeGuardError, match="could not be put back"):
        start_merge(git, record_merge(git, "target"), MERGE_TARGET)
    assert len(git.ran("merge")) == merges_before + 1
    assert git.ran("merge")[-1] == ["merge", "--abort"]


def test_resumed_merge_returns_the_stored_record_or_writes_one_from_head_and_merge_head(
    repo: Path, git: SpyGit
) -> None:
    stored = record_merge(git, "target")
    start_merge(git, stored, MERGE_TARGET)
    assert resumed_merge(git) == stored
    checked_git(repo, "update-ref", "-d", f"{RECORDED_HEAD_REF_PREFIX}work")
    assert recorded_merge(git) is None
    assert resumed_merge(git) == stored
    assert recorded_merge(git) == stored
    assert git(CONCLUDE).returncode == 0
    assert verify_merge_commit(git, stored).landed


def test_resumed_merge_without_an_open_merge_raises(repo: Path, git: SpyGit) -> None:
    with pytest.raises(MergeGuardError, match="MERGE_HEAD cannot be read"):
        resumed_merge(git)
    assert refs_under(repo, "refs/holon/") == {}


def test_resumed_merge_settles_a_record_of_another_head_first(repo: Path, git: SpyGit) -> None:
    earlier = record_merge(git, "target")
    start_merge(git, earlier, MERGE_TARGET)
    assert git(CONCLUDE).returncode == 0
    merged = checked_git(repo, "rev-parse", "HEAD")
    checked_git(repo, "checkout", "-q", "main")
    commit_file(repo, "later.txt", "later\n")
    checked_git(repo, "checkout", "-q", "work")
    assert git(["merge", "--no-ff", "--no-commit", "main"]).returncode == 0
    resumed = resumed_merge(git)
    assert resumed == MergeRecord("work", merged, checked_git(repo, "rev-parse", "main"))
    assert recorded_merge(git) == resumed
    assert (repo / ".git" / "MERGE_HEAD").exists()


def test_merge_parents_error_names_the_parents_found_and_expected(repo: Path, git: SpyGit) -> None:
    head, tip = checked_git(repo, "rev-parse", "HEAD"), checked_git(repo, "rev-parse", "target")
    checked_git(repo, "merge", "-q", "--no-ff", "--no-edit", "target")
    assert merge_parents_error(git, head, tip) is None
    wrong_order = merge_parents_error(git, tip, head)
    assert wrong_order is not None
    assert checked_git(repo, "rev-parse", "HEAD") in wrong_order and f"{head} and {tip} as parents" in wrong_order
    assert f"expected {tip} and {head}" in wrong_order
    write_stray_commit(repo)
    assert "no readable parent" in (merge_parents_error(git, head, tip) or "")
    git.answers.append(answer_for(HEAD_QUESTION, 0))
    assert "unreadable HEAD" in (merge_parents_error(git, head, tip) or "")


def test_guard_imports_only_the_three_package_root_modules() -> None:
    tree = ast.parse(Path(merge_commit_guard.__file__).read_text(encoding="utf-8"))
    imported = {
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("sandbox_executor")
    }
    assert imported == {"sandbox_executor.bounded_retry", "sandbox_executor.git", "sandbox_executor.redaction"}
