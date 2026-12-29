from __future__ import annotations

import json
import logging
import os
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from sandbox_executor import git_object_retry, merge_commit_guard
from sandbox_executor.entrypoint.executor import seams, sync_and_reconcile_pre_push
from sandbox_executor.entrypoint.sync_conflict import sync_conflict_paths
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.execution_publish import publish_with_first_row
from sandbox_executor.flow.host_remote import push_commit
from sandbox_executor.git import run_git
from sandbox_executor.git_object_retry import WaitBudget
from sandbox_executor.merge_commit_guard import (
    MERGED_TIP_REF_PREFIX,
    RECORDED_HEAD_REF_PREFIX,
    STRAY_COMMIT_REF_PREFIX,
    MergeGuardError,
    push_refusal,
)
from sandbox_executor.plan_paths import REFRESH_MERGE_PREFIX

from tests import test_executor_continue_branch as continued
from tests import test_merge_commit_guard as guard_repos
from tests import test_pre_push_sync_conflict as sync_repos
from tests import test_resume_tip as resumed
from tests.process_helpers import checked_git
from tests.test_merge_commit_guard import (
    HEAD_QUESTION,
    PARENTS,
    STRAY_HOOKS,
    SpyGit,
    answer_for,
    install_hook,
    install_stray_commit_hook,
    loose_object,
    refs_under,
    write_stray_commit,
)

BRANCH = "feature"
TARGET = "origin/main"
RECORD_REFS = "refs/holon/merge-record/"
ALL_REFS = ("for-each-ref", "--format=%(refname) %(objectname)")
HOOK_REFUSAL = "the hook refuses the commit"
ONE_PARENT = STRAY_HOOKS["single parent"]

repos = sync_repos.repos
waits = guard_repos.waits
readable_again = guard_repos.readable_again
continued_template = continued.host
partial_template = resumed.host


def _set_own_hooks(repo: Path) -> None:
    hooks = repo.parent / "hooks"
    hooks.mkdir()
    # why: the hermetic global configuration points core.hooksPath at an empty directory, so the repository sets its own
    checked_git(repo, "config", "core.hooksPath", str(hooks))


@pytest.fixture(autouse=True)
def no_object_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(git_object_retry, "retry_wait_budget", WaitBudget())
    monkeypatch.setattr(git_object_retry, "wait_before_retry", lambda _seconds: None)


@pytest.fixture
def work(repos: tuple[Path, Path]) -> Path:
    _set_own_hooks(repos[0])
    return repos[0]


@pytest.fixture
def continued_host(continued_template: Path) -> Path:
    _set_own_hooks(continued_template)
    return continued_template


@pytest.fixture
def partial_host(partial_template: Path) -> Path:
    _set_own_hooks(partial_template)
    return partial_template


@pytest.fixture
def runner(work: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[SpyGit]:
    executor_runner = seams.run_cmd
    spy = SpyGit(work, answers=[lambda args: executor_runner(["git", *args], cwd=str(work), check=False)])

    def spied_run_cmd(
        args: list[str], cwd: str | None = None, check: bool = True, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        assert (args[0], cwd, env) == ("git", str(work), None)
        result = spy(args[1:])
        if check and result.returncode != 0:
            raise subprocess.CalledProcessError(result.returncode, args, result.stdout, result.stderr)
        return result

    monkeypatch.setattr(seams, "run_cmd", spied_run_cmd)
    yield spy
    assert [command for command in spy.commands if guard_repos.is_forbidden(command)] == []


def _diverge_cleanly(work: Path) -> tuple[str, str]:
    sync_repos.commit_file(work, "mine.py", "y = 1\n", "executor edit")
    sync_repos.advance_main(work, work.parent / "peer", "other.py", "z = 1\n")
    return checked_git(work, "rev-parse", "HEAD"), checked_git(work, "rev-parse", TARGET)


def _diverge_in_the_ledger(work: Path) -> str:
    peer, ledger = work.parent / "peer", sync_repos.LEDGER
    own_row, remote_row = (json.dumps({"execution_id": name}) + "\n" for name in ("E-feature", "E-remote"))
    sync_repos.commit_file(work, ledger, (work / ledger).read_text(encoding="utf-8") + own_row, "row")
    sync_repos.advance_main(work, peer, ledger, (peer / ledger).read_text(encoding="utf-8") + remote_row)
    return checked_git(work, "rev-parse", "HEAD")


def _only_stray(repo: Path) -> str:
    ((ref, stray),) = refs_under(repo, STRAY_COMMIT_REF_PREFIX).items()
    assert ref == f"{STRAY_COMMIT_REF_PREFIX}{stray}"
    return stray


def _unchanged(branch: str, head: str) -> str:
    return f"The merge was ended and branch '{branch}' is unchanged at {head}."


def _assert_branch_is_back(repo: Path, head: str) -> None:
    assert checked_git(repo, "rev-parse", "HEAD") == head
    assert not (repo / ".git" / "MERGE_HEAD").exists()
    assert refs_under(repo, RECORD_REFS) == {}
    assert checked_git(repo, "status", "--porcelain") == ""


def _stored_record(branch: str, head: str, merged_tip: str) -> dict[str, str]:
    return {f"{RECORDED_HEAD_REF_PREFIX}{branch}": head, f"{MERGED_TIP_REF_PREFIX}{branch}": merged_tip}


@pytest.mark.parametrize("abort_fails", [False, True], ids=["abort works", "abort fails"])
def test_clean_merge_whose_commit_a_hook_refuses_fails_and_the_branch_is_unchanged(
    work: Path, runner: SpyGit, abort_fails: bool
) -> None:
    head, _tip = _diverge_cleanly(work)
    marker = install_hook(work, "pre-commit", f"echo '{HOOK_REFUSAL}' >&2", "exit 1")
    if abort_fails:
        runner.answers.insert(0, answer_for(["merge", "--abort"], 128, stderr="fatal: unable to write the index"))

    ok, message = sync_and_reconcile_pre_push(str(work))

    assert marker.exists() and runner.exit_codes_of("commit") == [1]
    assert runner.exit_codes_of("merge", "--abort") == [128 if abort_fails else 0]
    assert runner.ran("reset") == ([["reset", "--merge", head]] if abort_fails else [])
    assert not ok and "Cleanly merged" not in message
    assert message.startswith(f"Merge commit of {TARGET} failed: ") and HOOK_REFUSAL in message
    assert message.endswith(_unchanged(BRANCH, head))
    _assert_branch_is_back(work, head)
    assert refs_under(work, "refs/holon/") == {}


@guard_repos.needs_denied_read
def test_unreadable_target_commit_during_the_merge_commit_fails_the_sync_and_nothing_reaches_the_remote(
    work: Path, runner: SpyGit, readable_again: Callable[[Path], Path]
) -> None:
    head, tip = _diverge_cleanly(work)
    tip_object = readable_again(loose_object(work, tip))
    assert tip_object.is_file()
    remote_before = checked_git(work.parent / "remote.git", *ALL_REFS)
    marker = install_hook(work, "pre-commit", f"chmod 000 '{tip_object}'")

    ok, message = sync_and_reconcile_pre_push(str(work))

    assert marker.exists() and not os.access(tip_object, os.R_OK)
    commit_exit_codes = runner.exit_codes_of("commit")
    assert commit_exit_codes and all(commit_exit_codes)
    assert not ok and "Cleanly merged" not in message
    assert message.startswith(f"Merge commit of {TARGET} failed: ") and head in message
    assert checked_git(work, "rev-parse", "HEAD") == head and not (work / ".git" / "MERGE_HEAD").exists()
    assert refs_under(work, RECORD_REFS) == {}
    assert refs_under(work, "refs/heads/")[f"refs/heads/{BRANCH}"] == head
    assert checked_git(work.parent / "remote.git", *ALL_REFS) == remote_before


@pytest.mark.parametrize("parents", STRAY_HOOKS.values(), ids=STRAY_HOOKS.keys())
def test_merge_commit_replaced_by_a_wrong_commit_with_exit_code_zero_fails_and_is_put_back(
    work: Path, runner: SpyGit, parents: str
) -> None:
    head, tip = _diverge_cleanly(work)
    marker = install_stray_commit_hook(work, parents)

    ok, message = sync_and_reconcile_pre_push(str(work))

    assert marker.exists() and runner.exit_codes_of("commit") == [0]
    stray = _only_stray(work)
    assert checked_git(work, *PARENTS, stray).split()[1:] != [head, tip]
    assert not ok and "Cleanly merged" not in message
    assert f"Branch '{BRANCH}' was put back from {stray} to {head}" in message
    assert f"{STRAY_COMMIT_REF_PREFIX}{stray}" in message and "unchanged" not in message
    _assert_branch_is_back(work, head)
    assert not (work / "other.py").exists()


def test_parentless_commit_answered_with_128_is_put_back_and_uncommitted_files_keep_their_content(
    work: Path, runner: SpyGit
) -> None:
    head, _tip = _diverge_cleanly(work)
    (work / "mine.py").write_text("y = 1\nnot staged\n", encoding="utf-8")
    (work / "untracked.txt").write_text("not tracked\n", encoding="utf-8")

    def stray_then_128(args: list[str]) -> subprocess.CompletedProcess[str] | None:
        if args[:1] != ["commit"]:
            return None
        assert run_git(args, cwd=str(work), check=False).returncode == 0
        write_stray_commit(work)
        return subprocess.CompletedProcess(args, 128, "", "fatal: cannot update the ref 'HEAD'")

    runner.answers.insert(0, stray_then_128)

    ok, message = sync_and_reconcile_pre_push(str(work))

    stray = _only_stray(work)
    assert runner.exit_codes_of("commit") == [128] and checked_git(work, *PARENTS, stray).split()[1:] == []
    assert runner.exit_codes_of("merge", "--abort") == [128]
    assert not ok
    assert message.startswith(f"Merge commit of {TARGET} failed: fatal: cannot update the ref 'HEAD' Branch ")
    assert f"was put back from {stray} to {head}" in message and "unchanged" not in message
    assert checked_git(work, "rev-parse", "HEAD") == head and refs_under(work, RECORD_REFS) == {}
    assert (work / "mine.py").read_text(encoding="utf-8") == "y = 1\nnot staged\n"
    assert (work / "untracked.txt").read_text(encoding="utf-8") == "not tracked\n"
    assert checked_git(work, "status", "--porcelain", strip=False) == " M mine.py\n?? untracked.txt\n"


def test_reconciled_ledger_merge_whose_commit_is_replaced_by_a_one_parent_commit_is_no_success(
    work: Path, runner: SpyGit
) -> None:
    head = _diverge_in_the_ledger(work)
    marker = install_stray_commit_hook(work, ONE_PARENT)

    ok, message = sync_and_reconcile_pre_push(str(work))

    assert marker.exists() and runner.exit_codes_of("merge", TARGET) == [1]
    assert runner.exit_codes_of("commit") == [0]
    stray = _only_stray(work)
    assert checked_git(work, *PARENTS, stray).split()[1:] == [head]
    assert not ok and "Successfully reconciled" not in message
    assert message.startswith(f"The commit of the ledger merge with {TARGET} is not on the branch. ")
    assert message.endswith(f"the stray commit is kept under {STRAY_COMMIT_REF_PREFIX}{stray}.")
    assert f"was put back from {stray} to {head}" in message and "unchanged" not in message
    _assert_branch_is_back(work, head)


def test_ledger_merge_commit_that_landed_and_was_answered_with_128_is_a_success(work: Path, runner: SpyGit) -> None:
    head = _diverge_in_the_ledger(work)
    tip = checked_git(work, "rev-parse", TARGET)

    def landed_then_128(args: list[str]) -> subprocess.CompletedProcess[str] | None:
        if args[:1] != ["commit"]:
            return None
        assert run_git(args, cwd=str(work), check=False).returncode == 0
        return subprocess.CompletedProcess(args, 128, "", "fatal: unable to write the commit summary")

    runner.answers.insert(0, landed_then_128)

    ok, message = sync_and_reconcile_pre_push(str(work))

    assert runner.exit_codes_of("commit") == [128]
    assert ok and message.startswith("Successfully reconciled ledger conflicts")
    assert checked_git(work, *PARENTS, "HEAD").split()[1:] == [head, tip]
    assert refs_under(work, "refs/holon/") == {}


def test_ledger_merge_commit_that_a_hook_refuses_gives_the_redacted_text_of_git(work: Path, runner: SpyGit) -> None:
    head = _diverge_in_the_ledger(work)
    install_hook(work, "pre-commit", f"echo '{HOOK_REFUSAL} {guard_repos.PLANTED_SECRET}' >&2", "exit 1")

    ok, message = sync_and_reconcile_pre_push(str(work))

    assert not ok and runner.exit_codes_of("commit") == [1]
    assert message.startswith(f"The commit of the ledger merge with {TARGET} is not on the branch. {HOOK_REFUSAL}")
    assert guard_repos.PLANTED_SECRET not in message and message.endswith(_unchanged(BRANCH, head))
    _assert_branch_is_back(work, head)


def test_code_conflict_fails_as_before_and_the_branch_holds_only_the_commits_of_the_executor(
    work: Path, runner: SpyGit
) -> None:
    sync_repos.commit_file(work, "code.py", "x = 1\n", "executor edit")
    head = checked_git(work, "rev-parse", "HEAD")
    sync_repos.advance_main(work, work.parent / "peer", "code.py", None)

    ok, message = sync_and_reconcile_pre_push(str(work))

    assert runner.exit_codes_of("merge", TARGET) == [1] and runner.ran("commit") == []
    assert not ok and "Non-ledger merge conflicts detected" in message
    assert sync_conflict_paths(message) == ("code.py",)
    assert message.endswith(_unchanged(BRANCH, head))
    _assert_branch_is_back(work, head)
    assert checked_git(work, "rev-list", f"{TARGET}..HEAD") == head
    assert checked_git(work, "rev-list", "--merges", "HEAD") == ""
    assert refs_under(work, "refs/holon/") == {}
    assert push_refusal(str(work), BRANCH, f"refs/heads/{BRANCH}") is None


def test_host_commits_no_first_row_on_a_right_merge_whose_record_cannot_be_removed_but_pushes_the_merge(
    work: Path, runner: SpyGit
) -> None:
    head, tip = _diverge_cleanly(work)
    checked_git(work, "config", "core.packedRefsTimeout", "0")
    lock = work / ".git" / "packed-refs.lock"
    lock.touch()
    with pytest.raises(MergeGuardError, match="cannot be removed"):
        sync_and_reconcile_pre_push(str(work))
    merged = checked_git(work, "rev-parse", "HEAD")
    assert checked_git(work, *PARENTS, merged).split()[1:] == [head, tip]
    record_refs = refs_under(work, RECORD_REFS)
    origin_before = checked_git(work, "ls-remote", "origin")
    rows_built: list[dict[str, str]] = []

    refusal = publish_with_first_row(
        FlowContext(target_worktree=str(work)), BRANCH, lambda: rows_built.append({}) or {}
    )

    assert refusal is not None and "refusing to push: " in refusal and "cannot be removed" in refusal
    assert f"'{BRANCH}' is proven right at {merged}" in refusal and f"{RECORDED_HEAD_REF_PREFIX}{BRANCH}" in refusal
    assert rows_built == [] and checked_git(work, "ls-remote", "origin") == origin_before
    assert checked_git(work, "rev-parse", BRANCH) == merged
    push_commit(str(work), f"refs/heads/{BRANCH}", BRANCH)
    assert checked_git(work, "ls-remote", "origin", f"refs/heads/{BRANCH}").split()[0] == merged
    assert len(record_refs) == 2 and refs_under(work, RECORD_REFS) == record_refs
    lock.unlink()
    assert push_refusal(str(work), BRANCH, merged, commit_follows=True) is None
    assert refs_under(work, "refs/holon/") == {}


def test_merge_that_never_begins_once_is_run_again_and_lands(
    work: Path, runner: SpyGit, monkeypatch: pytest.MonkeyPatch
) -> None:
    head, tip = _diverge_cleanly(work)
    in_the_way = work / "other.py"
    in_the_way.write_text("not tracked\n", encoding="utf-8")
    waited: list[float] = []

    def remove_the_file(seconds: float) -> None:
        waited.append(seconds)
        in_the_way.unlink()

    monkeypatch.setattr(merge_commit_guard, "wait_between_attempts", remove_the_file)

    ok, message = sync_and_reconcile_pre_push(str(work))

    assert runner.exit_codes_of("merge", TARGET) == [2, 0] and waited == [5.0]
    assert ok and message.startswith("Cleanly merged")
    assert checked_git(work, *PARENTS, "HEAD").split()[1:] == [head, tip]
    assert refs_under(work, "refs/holon/") == {}


def test_merge_that_never_begins_is_tried_three_times_and_no_commit_is_run(
    work: Path, runner: SpyGit, waits: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    head, _tip = _diverge_cleanly(work)
    (work / "other.py").write_text("not tracked\n", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="sandbox_executor.merge_commit_guard"):
        ok, message = sync_and_reconcile_pre_push(str(work))

    assert runner.exit_codes_of("merge", TARGET) == [2, 2, 2] and waits == [5.0, 15.0]
    assert runner.ran("commit") == [] and runner.ran("reset") == []
    assert caplog.text.count("would be overwritten by merge") == 3
    assert not ok and message.startswith(f"Merge of {TARGET} did not start: ")
    assert "would be overwritten by merge" in message and message.endswith(_unchanged(BRANCH, head))
    assert checked_git(work, "rev-parse", "HEAD") == head and refs_under(work, "refs/holon/") == {}
    assert (work / "other.py").read_text(encoding="utf-8") == "not tracked\n"


def test_reset_that_fails_on_every_attempt_raises_keeps_the_record_and_the_host_refuses_the_branch(
    work: Path, runner: SpyGit, waits: list[float]
) -> None:
    head, tip = _diverge_cleanly(work)
    marker = install_stray_commit_hook(work)
    runner.answers.insert(0, answer_for(["reset"], 1, stderr="fatal: unable to write the index"))

    with pytest.raises(MergeGuardError) as raised:
        sync_and_reconcile_pre_push(str(work))

    stray, message = checked_git(work, "rev-parse", "HEAD"), str(raised.value)
    assert marker.exists() and stray != head
    assert len(runner.ran("reset", "--merge")) == 3 and waits == [5.0, 15.0]
    assert stray in message and head in message and f"'{BRANCH}'" in message
    assert "unchanged" not in message
    assert refs_under(work, RECORD_REFS) == _stored_record(BRANCH, head, tip)
    assert refs_under(work, STRAY_COMMIT_REF_PREFIX) == {f"{STRAY_COMMIT_REF_PREFIX}{stray}": stray}
    refusal = push_refusal(str(work), BRANCH, f"refs/heads/{BRANCH}")
    assert refusal is not None and stray in refusal and head in refusal


def test_right_merge_whose_record_cannot_be_removed_is_no_success_and_keeps_the_merge(
    work: Path, runner: SpyGit, waits: list[float]
) -> None:
    head, tip = _diverge_cleanly(work)
    runner.answers.insert(0, answer_for(["update-ref", "-d"], 1, stderr="fatal: cannot lock ref"))

    with pytest.raises(MergeGuardError, match="cannot be removed"):
        sync_and_reconcile_pre_push(str(work))

    assert waits == [5.0, 15.0] and refs_under(work, RECORD_REFS) == _stored_record(BRANCH, head, tip)
    assert checked_git(work, *PARENTS, "HEAD").split()[1:] == [head, tip]


def test_head_that_cannot_be_read_after_the_failed_commit_raises_and_keeps_the_record(
    work: Path, runner: SpyGit
) -> None:
    head, tip = _diverge_cleanly(work)
    marker = install_hook(work, "pre-commit", "exit 1")

    def no_head_after_the_commit(args: list[str]) -> subprocess.CompletedProcess[str] | None:
        is_asked_after_the_commit = args == HEAD_QUESTION and bool(runner.ran("commit"))
        return subprocess.CompletedProcess(args, 0, "", "") if is_asked_after_the_commit else None

    runner.answers.insert(0, no_head_after_the_commit)

    with pytest.raises(MergeGuardError) as raised:
        sync_and_reconcile_pre_push(str(work))

    message = str(raised.value)
    assert marker.exists() and runner.exit_codes_of("commit") == [1]
    assert f"HEAD of branch '{BRANCH}' cannot be read" in message and head in message and tip in message
    assert "unchanged" not in message
    assert refs_under(work, RECORD_REFS) == _stored_record(BRANCH, head, tip)


def _refused_continued_run(host: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> str:
    origin = host.parent / "origin.git"
    earlier_tip, origin_before = (
        checked_git(host, "rev-parse", f"refs/heads/{continued.EXEC}"),
        checked_git(origin, *ALL_REFS),
    )

    # why: the helper returns only when the agent turn was reached, so the exit shows that no turn ran
    with pytest.raises(SystemExit) as refused:
        continued._prompt_of_a_run(host, monkeypatch, continued.continued_args())

    assert refused.value.code == 1
    assert checked_git(host, "rev-parse", f"refs/heads/{continued.EXEC}") == earlier_tip
    assert checked_git(host, "symbolic-ref", "--short", "HEAD") == continued.EXEC
    _assert_branch_is_back(host, earlier_tip)
    assert checked_git(origin, *ALL_REFS) == origin_before
    error = capsys.readouterr().err
    assert f"the revised plan does not merge into the existing execution branch '{continued.EXEC}'" in error
    return error


def test_continued_branch_whose_plan_merge_leaves_a_wrong_commit_is_refused_before_any_agent_turn(
    continued_host: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    earlier_tip = checked_git(continued_host, "rev-parse", f"refs/heads/{continued.EXEC}")
    marker = install_stray_commit_hook(continued_host, ONE_PARENT, hook="post-merge")

    error = _refused_continued_run(continued_host, monkeypatch, capsys)

    stray = _only_stray(continued_host)
    assert marker.exists() and checked_git(continued_host, *PARENTS, stray).split()[1:] == [earlier_tip]
    assert f"Branch '{continued.EXEC}' was put back from {stray} to {earlier_tip}" in error
    assert "unchanged" not in error


def test_continued_branch_whose_plan_merge_conflicts_in_code_is_refused_before_any_agent_turn(
    continued_host: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    earlier_tip = checked_git(continued_host, "rev-parse", f"refs/heads/{continued.EXEC}")
    continued.push_foreign_commit(continued_host, continued.PLAN, "src/app.py", "REVISED = 7\n")

    error = _refused_continued_run(continued_host, monkeypatch, capsys)

    assert "Non-ledger merge conflicts detected" in error and "src/app.py" in error
    assert _unchanged(continued.EXEC, earlier_tip) in error
    assert refs_under(continued_host, "refs/holon/") == {}


def test_continued_branch_that_only_fast_forwards_to_the_plan_tip_is_right_and_the_run_goes_on(
    continued_host: Path,
) -> None:
    host, git = continued_host, continued.git
    git(host, "checkout", "-q", "-b", "plan-with-the-earlier-run", continued.EXEC)
    git(host, "merge", "-q", "--no-edit", f"origin/{continued.PLAN}")
    plan_tip = checked_git(host, "rev-parse", "HEAD")
    git(host, "push", "-q", "origin", f"HEAD:refs/heads/{continued.PLAN}")
    git(host, "checkout", "-q", "main")

    started_on = continued.start(host)

    assert started_on == plan_tip == checked_git(host, "rev-parse", "HEAD")
    assert git(host, "symbolic-ref", "--short", "HEAD") == continued.EXEC
    assert refs_under(host, "refs/holon/") == {}


def _refresh_plan_branch(host: Path, path: str, text: str) -> str:
    git = resumed.git
    git(host, "checkout", "-q", "main")
    resumed.commit_file(host, path, text, "change on main")
    git(host, "push", "-q", "origin", "main")
    git(host, "checkout", "-q", resumed.PLAN)
    git(host, "merge", "-q", "--no-ff", "-m", f"{REFRESH_MERGE_PREFIX}P-2 onto origin/main", "main")
    git(host, "push", "-q", "origin", resumed.PLAN)
    git(host, "checkout", "-q", "main")
    return checked_git(host, "rev-parse", f"refs/remotes/origin/{resumed.PLAN}")


def test_partial_work_the_plan_tip_conflicts_with_starts_again_from_the_plan_tip(
    partial_host: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plan_tip = _refresh_plan_branch(partial_host, "src/app.py", "MAIN = 9\n")
    partial_head = checked_git(partial_host, "rev-parse", resumed.RECORDED_HEAD)

    assert resumed.resume(partial_host) is None

    error = capsys.readouterr().err
    assert "could not merge the current plan tip into the partial work" in error and "src/app.py" in error
    assert _unchanged(resumed.NEW_EXEC, partial_head) in error
    assert checked_git(partial_host, "rev-parse", f"refs/heads/{resumed.NEW_EXEC}") == plan_tip
    _assert_branch_is_back(partial_host, plan_tip)
    assert refs_under(partial_host, "refs/holon/") == {}


def test_partial_work_whose_plan_merge_leaves_a_wrong_commit_is_put_back_before_the_run_starts_again(
    partial_host: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plan_tip = _refresh_plan_branch(partial_host, "docs/main.md", "merged while the flow waited\n")
    partial_head = checked_git(partial_host, "rev-parse", resumed.RECORDED_HEAD)
    marker = install_stray_commit_hook(partial_host, ONE_PARENT, hook="post-merge")

    assert resumed.resume(partial_host) is None

    stray = _only_stray(partial_host)
    assert marker.exists() and checked_git(partial_host, *PARENTS, stray).split()[1:] == [partial_head]
    assert f"was put back from {stray} to {partial_head}" in capsys.readouterr().err
    assert checked_git(partial_host, "rev-parse", f"refs/heads/{resumed.NEW_EXEC}") == plan_tip
    _assert_branch_is_back(partial_host, plan_tip)
    holders = checked_git(partial_host, "for-each-ref", "--contains", stray, "--format=%(refname)")
    assert holders == f"{STRAY_COMMIT_REF_PREFIX}{stray}"


def test_partial_work_that_cannot_be_put_back_raises_and_the_branch_is_not_moved_to_the_plan_tip(
    partial_host: Path, waits: list[float]
) -> None:
    plan_tip = _refresh_plan_branch(partial_host, "docs/main.md", "merged while the flow waited\n")
    partial_head = checked_git(partial_host, "rev-parse", resumed.RECORDED_HEAD)
    marker = install_stray_commit_hook(partial_host, ONE_PARENT, hook="post-merge")
    hook = partial_host.parent / "hooks" / "post-merge"
    # why: git reset --merge refuses to overwrite a file with an unstaged change, so the put-back fails with real git
    hook.write_text(f"{hook.read_text(encoding='utf-8')}echo 'not staged' >> docs/main.md\n", encoding="utf-8")

    with pytest.raises(MergeGuardError) as raised:
        resumed.resume(partial_host)

    stray, message = checked_git(partial_host, "rev-parse", "HEAD"), str(raised.value)
    assert marker.exists() and waits == [5.0, 15.0]
    assert checked_git(partial_host, *PARENTS, stray).split()[1:] == [partial_head]
    assert checked_git(partial_host, "rev-parse", f"refs/heads/{resumed.NEW_EXEC}") == stray != plan_tip
    assert stray in message and partial_head in message and "unchanged" not in message
    assert refs_under(partial_host, RECORD_REFS) == _stored_record(resumed.NEW_EXEC, partial_head, plan_tip)
    assert (partial_host / "docs/main.md").read_text(encoding="utf-8").endswith("not staged\n")
    refusal = push_refusal(str(partial_host), resumed.NEW_EXEC, f"refs/heads/{resumed.NEW_EXEC}")
    assert refusal is not None and stray in refusal and partial_head in refusal


@pytest.mark.parametrize(
    ("is_plan_merged_already", "commits_of_the_merge"), [(False, 1), (True, 0)], ids=["plan to merge", "plan merged"]
)
def test_leftover_record_is_settled_by_the_next_plan_tip_merge_on_the_branch(
    continued_host: Path, is_plan_merged_already: bool, commits_of_the_merge: int
) -> None:
    host, git = continued_host, continued.git
    if is_plan_merged_already:
        continued.start(host)
    git(host, "checkout", "-q", continued.EXEC)
    recorded, plan_tip = (
        checked_git(host, "rev-parse", "HEAD"),
        checked_git(host, "rev-parse", f"refs/remotes/origin/{continued.PLAN}"),
    )
    for ref, commit in _stored_record(continued.EXEC, recorded, plan_tip).items():
        git(host, "update-ref", ref, commit)
    wrong = continued.commit_file(host, "src/wrong.py", "WRONG = 1\n", "commit that no merge proves right")
    git(host, "checkout", "-q", "main")

    continued.start(host)

    assert refs_under(host, RECORD_REFS) == {}
    assert refs_under(host, STRAY_COMMIT_REF_PREFIX) == {f"{STRAY_COMMIT_REF_PREFIX}{wrong}": wrong}
    assert wrong not in checked_git(host, "rev-list", "HEAD").split()
    assert len(checked_git(host, "rev-list", "--first-parent", f"{recorded}..HEAD").split()) == commits_of_the_merge
    git(host, "merge-base", "--is-ancestor", plan_tip, "HEAD")
    assert not (host / "src/wrong.py").exists() and git(host, "status", "--porcelain") == ""


def _leave_a_parentless_stray(host: Path) -> tuple[str, str]:
    git = continued.git
    git(host, "checkout", "-q", continued.EXEC)
    recorded = checked_git(host, "rev-parse", "HEAD")
    plan_tip = checked_git(host, "rev-parse", f"refs/remotes/origin/{continued.PLAN}")
    for ref, commit in _stored_record(continued.EXEC, recorded, plan_tip).items():
        git(host, "update-ref", ref, commit)
    stray = write_stray_commit(host)
    git(host, "checkout", "-q", "main")
    return recorded, stray


def test_parentless_stray_on_the_continued_branch_is_put_back_and_the_run_goes_on(continued_host: Path) -> None:
    recorded, stray = _leave_a_parentless_stray(continued_host)

    started_on = continued.start(continued_host)

    assert started_on == checked_git(continued_host, "rev-parse", "HEAD")
    assert _only_stray(continued_host) == stray and refs_under(continued_host, RECORD_REFS) == {}
    plan_tip = checked_git(continued_host, "rev-parse", f"refs/remotes/origin/{continued.PLAN}")
    assert checked_git(continued_host, *PARENTS, "HEAD").split()[1:] == [recorded, plan_tip]
    assert checked_git(continued_host, "status", "--porcelain") == ""


def test_continued_branch_that_diverged_is_refused_after_its_leftover_merge_was_settled(
    continued_host: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    continued.git(continued_host, "checkout", "-q", continued.EXEC)
    continued.commit_file(continued_host, "src/local.py", "LOCAL = 1\n", "local commit")
    recorded, _stray = _leave_a_parentless_stray(continued_host)
    continued.push_foreign_commit(continued_host, continued.EXEC, "src/foreign.py", "FOREIGN = 1\n")

    with pytest.raises(SystemExit):
        continued.start(continued_host)

    error = capsys.readouterr().err
    assert "have diverged" in error and "only its leftover merge was settled" in error
    assert checked_git(continued_host, "rev-parse", f"refs/heads/{continued.EXEC}") == recorded
