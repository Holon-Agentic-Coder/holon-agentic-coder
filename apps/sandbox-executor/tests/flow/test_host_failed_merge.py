from __future__ import annotations

import contextlib
import functools
import logging
import os
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import git_object_retry, merge_commit_guard
from sandbox_executor.cli.commands._host_publish import push_checked_out_branch
from sandbox_executor.entrypoint.executor import seams, sync_and_reconcile_pre_push
from sandbox_executor.flow import host_remote, parent_branch_refresh, target_sync_merge
from sandbox_executor.flow.calibrate_target_sync import sync_before_calibration
from sandbox_executor.flow.context import FlowContext, StageStatus
from sandbox_executor.flow.execution_publish import publish_with_first_row
from sandbox_executor.flow.execution_recovery import keep_rejected_executions
from sandbox_executor.flow.github import merge as part_merge
from sandbox_executor.flow.host_remote import (
    HostRemoteError,
    new_local_child_branches,
    publish_new_child_branches,
    push_commit,
)
from sandbox_executor.flow.parent_branch_refresh import take_in_remote_plan_branch
from sandbox_executor.flow.review import conflict_merge
from sandbox_executor.flow.review.approval_gates import DiffGate, record_diff_gate
from sandbox_executor.flow.review.git_identity import REVIEW_GIT_ENV
from sandbox_executor.flow.stages import codemod_continuation
from sandbox_executor.flow.target_sync import sync_with_target
from sandbox_executor.flow.target_sync_merge import SYNC_MERGE_PREFIX
from sandbox_executor.flow.target_sync_result import SyncBoundary, SyncRequest
from sandbox_executor.flow.target_sync_resume import MergeAdoption, adopt_merge_in_progress
from sandbox_executor.git import GitCommandError, run_git
from sandbox_executor.git_object_retry import WaitBudget
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.merge_commit_guard import (
    MERGED_TIP_REF_PREFIX,
    RECORDED_HEAD_REF_PREFIX,
    STRAY_COMMIT_REF_PREFIX,
    MergeGuardError,
)

from tests import test_merge_commit_guard as guard_repos
from tests.flow.helpers import _git
from tests.flow.sync_boundary_repos import APP, BASE, CLEAN_TARGET_MOVE, CODE_BASE, FLOW_CODE, LEDGER, ledger_conflict
from tests.flow.test_target_sync import _request
from tests.flow_repo_templates import FlowCommit, FlowRepos, flow_history_copy
from tests.ledger_conflict_repos import EXECUTIONS_FRAGMENT, FLOW_BRANCH, commit_on
from tests.process_helpers import checked_git
from tests.test_merge_commit_guard import (
    HEAD_QUESTION,
    PARENTS,
    STRAY_HOOKS,
    Answer,
    SpyGit,
    answer_for,
    install_hook,
    install_stray_commit_hook,
    loose_object,
    refs_under,
    write_stray_commit,
)

PLAN_PREFIX = "I-1-x/P-2-y"
PLAN = f"{PLAN_PREFIX}/_"
NEW_EXECUTION = f"{PLAN_PREFIX}/E-4-n/_"
PART = "I-1-x/P-2-y/E-3-z/part-1/_"
TARGET = "origin/main"
TARGET_FILE = "docs/clean.md"
REMOTE_FILE = "docs/remote.md"
RECORD_REFS = "refs/holon/merge-record/"
ALL_REFS = ("for-each-ref", "--format=%(refname) %(objectname)")
HOOK_REFUSAL = "the hook refuses the commit"
ONE_PARENT = STRAY_HOOKS["single parent"]
ONCE = 'rm -f "$0"'
REFUSE_ONCE = (ONCE, f"echo '{HOOK_REFUSAL}' >&2", "exit 1")
FORCED_PUSH = ("--force", "-f", "--force-with-lease")
CODEMOD_NAME = "Holon Flow Codemod Path"
CALIBRATION_START = "2026-12-10T00:00:00Z"
SPIED_HOST_MODULES = (
    target_sync_merge,
    parent_branch_refresh,
    codemod_continuation,
    conflict_merge,
    part_merge,
    host_remote,
)
WITHOUT_SECOND_PARENT = pytest.mark.parametrize("parents", ["", ONE_PARENT], ids=["parentless", "single parent"])

waits = guard_repos.waits
readable_again = guard_repos.readable_again


@pytest.fixture(autouse=True)
def no_object_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(git_object_retry, "retry_wait_budget", WaitBudget())
    monkeypatch.setattr(git_object_retry, "wait_before_retry", lambda _seconds: None)


@pytest.fixture
def repos_with(tmp_path_factory: pytest.TempPathFactory, tmp_path: Path) -> Callable[..., FlowRepos]:
    def make(*commits: FlowCommit, base: dict[str, str] = BASE) -> FlowRepos:
        repos = flow_history_copy(tmp_path_factory, tmp_path, base, commits)
        hooks = tmp_path / "hooks"
        hooks.mkdir()
        # why: the hermetic global configuration points core.hooksPath at an empty directory, so the repository sets
        # why: its own; the hooks also run in the worktrees the conflict gate and the part merge add
        checked_git(repos.work, "config", "core.hooksPath", str(hooks))
        return repos

    return make


def _is_forbidden_on_the_host(command: list[str]) -> bool:
    if command[:1] != ["push"]:
        return guard_repos.is_forbidden(command)
    return any(arg in FORCED_PUSH or arg.startswith("+") or "refs/holon/" in arg for arg in command)


@pytest.fixture
def git_spy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[SpyGit]:
    spy = SpyGit(tmp_path / "work")
    executor_runner = seams.run_cmd

    def spied(args: list[str], real: Answer) -> subprocess.CompletedProcess[str]:
        spy.answers.append(real)
        try:
            return spy(args)
        finally:
            spy.answers.remove(real)

    def spied_run_git(
        args: list[str], cwd: str | None = None, check: bool = True, **options: Any
    ) -> subprocess.CompletedProcess[str]:
        result = spied(list(args), lambda command: run_git(command, cwd=cwd, check=False, **options))
        if check and result.returncode != 0:
            raise GitCommandError(result.returncode, " ".join(args), result.stderr or "")
        return result

    def spied_run_cmd(
        args: list[str], cwd: str | None = None, check: bool = True, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        assert args[0] == "git"
        result = spied(args[1:], lambda command: executor_runner(["git", *command], cwd=cwd, check=False, env=env))
        if check and result.returncode != 0:
            raise subprocess.CalledProcessError(result.returncode, args, result.stdout, result.stderr)
        return result

    for module in SPIED_HOST_MODULES:
        monkeypatch.setattr(module, "run_git", spied_run_git)
    monkeypatch.setattr(seams, "run_cmd", spied_run_cmd)
    yield spy
    assert [command for command in spy.commands if _is_forbidden_on_the_host(command)] == []


def _stray_once(work: Path, parents: str = "", hook: str = "post-commit", then: str = "") -> Path:
    marker = install_stray_commit_hook(work, parents, hook)
    script = work.parent / "hooks" / hook
    # why: the host commits again after a failed merge (the blocked row), and only the merge commit is to be replaced
    script.write_text(f"{script.read_text(encoding='utf-8')}{then}\n{ONCE}\n", encoding="utf-8")
    return marker


def _head_unreadable(work: Path, git_spy: SpyGit, hook: str, _merged_file: str, parents: str = ONE_PARENT) -> Path:
    marker = _stray_once(work, parents, hook)

    def no_head_after_the_commit(args: list[str]) -> subprocess.CompletedProcess[str] | None:
        return subprocess.CompletedProcess(args, 0, "", "") if args == HEAD_QUESTION and marker.exists() else None

    git_spy.answers.insert(0, no_head_after_the_commit)
    return marker


@dataclass(frozen=True)
class Fault:
    leave_wrong: Callable[[Path, SpyGit, str, str], Path]
    resets_run: int


FAULTS = {
    # why: git reset --merge refuses to overwrite a file with an unstaged change, so the put-back fails with real git
    "reset fails on every attempt": Fault(
        lambda work, _git_spy, hook, merged_file: _stray_once(
            work, hook=hook, then=f"echo 'not staged' >> '{merged_file}'"
        ),
        3,
    ),
    "HEAD cannot be read": Fault(_head_unreadable, 0),
}
EACH_FAULT = pytest.mark.parametrize("fault", FAULTS.values(), ids=FAULTS.keys())


def _write(work: Path, rel: str, text: str) -> Path:
    path = work / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _commit_locally(work: Path, rel: str, text: str) -> str:
    _write(work, rel, text)
    _git(work, "add", rel)
    _git(work, "commit", "-q", "-m", f"add {rel}")
    return checked_git(work, "rev-parse", "HEAD")


def _only_stray(repo: Path) -> str:
    ((ref, stray),) = refs_under(repo, STRAY_COMMIT_REF_PREFIX).items()
    assert ref == f"{STRAY_COMMIT_REF_PREFIX}{stray}"
    return stray


def _unchanged(branch: str, head: str) -> str:
    return f"The merge was ended and branch '{branch}' is unchanged at {head}."


def _stored_record(branch: str, head: str, merged_tip: str) -> dict[str, str]:
    return {f"{RECORDED_HEAD_REF_PREFIX}{branch}": head, f"{MERGED_TIP_REF_PREFIX}{branch}": merged_tip}


def _sync_outcomes(work: Path) -> list[str]:
    return [row["outcome"] for row in read_merged_rows(str(work / LEDGER)) if row.get("action") == "target_sync"]


def _context(work: Path, **branches: str | None) -> FlowContext:
    return FlowContext(
        target_worktree=str(work),
        intent_data={"intent_id": "I-1", "slug": "x", "target_branch": "main"},
        token_reduce=False,
        **{"intent_branch": "I-1-x/_", "plan_branch": PLAN, "execution_branch": None, **branches},
    )


def _before_the_sync(repos: FlowRepos) -> tuple[str, str, str]:
    _write(repos.work, "untracked.txt", "not tracked\n")
    head, tip = checked_git(repos.work, "rev-parse", "HEAD"), checked_git(repos.work, "rev-parse", TARGET)
    return head, tip, checked_git(repos.origin, *ALL_REFS)


def _assert_blocked_with_one_row_on_the_recorded_head(repos: FlowRepos, head: str, origin_before: str) -> None:
    work = repos.work
    assert not (work / ".git" / "MERGE_HEAD").exists() and refs_under(work, RECORD_REFS) == {}
    assert checked_git(work, "rev-parse", "HEAD~1") == head
    assert checked_git(work, "diff", "--name-only", "HEAD~1", "HEAD") == EXECUTIONS_FRAGMENT
    assert _sync_outcomes(work) == ["blocked"]
    assert (work / "untracked.txt").read_text(encoding="utf-8") == "not tracked\n"
    assert checked_git(work, "status", "--porcelain") == "?? untracked.txt"
    assert checked_git(repos.origin, *ALL_REFS) == origin_before


@pytest.mark.parametrize("abort_fails", [False, True], ids=["abort works", "abort fails"])
def test_target_sync_whose_merge_commit_a_hook_refuses_is_blocked_and_the_branch_is_unchanged(
    repos_with: Callable[..., FlowRepos], git_spy: SpyGit, abort_fails: bool
) -> None:
    repos = repos_with(CLEAN_TARGET_MOVE, FLOW_CODE)
    work = repos.work
    head, _tip, origin_before = _before_the_sync(repos)
    marker = install_hook(work, "pre-commit", *REFUSE_ONCE)
    if abort_fails:
        git_spy.answers.insert(0, answer_for(["merge", "--abort"], 128, stderr="fatal: unable to write the index"))

    result = sync_with_target(_request(work))

    assert marker.exists() and git_spy.exit_codes_of("commit", "--no-edit") == [1]
    assert git_spy.exit_codes_of("merge", "--abort") == [128 if abort_fails else 0]
    assert git_spy.ran("reset") == ([["reset", "--merge", head]] if abort_fails else [])
    assert result.status == "blocked" and result.error.startswith("merge commit failed: ")
    assert HOOK_REFUSAL in result.error and result.error.endswith(_unchanged(FLOW_BRANCH, head))
    _assert_blocked_with_one_row_on_the_recorded_head(repos, head, origin_before)
    assert refs_under(work, "refs/holon/") == {} and git_spy.ran("push") == []


@guard_repos.needs_denied_read
def test_target_sync_with_an_unreadable_target_commit_during_the_merge_commit_is_blocked_and_pushes_nothing(
    repos_with: Callable[..., FlowRepos], git_spy: SpyGit, readable_again: Callable[[Path], Path]
) -> None:
    repos = repos_with(FLOW_CODE)
    work = repos.work
    # why: the objects of the template are packed, and only a commit made after the copy is a loose object
    tip = commit_on(work, "main", {TARGET_FILE: "clean\n"}, "target move")
    tip_object = readable_again(loose_object(work, tip))
    assert tip_object.is_file()
    head, _tip, origin_before = _before_the_sync(repos)
    marker = install_hook(work, "pre-commit", ONCE, f"chmod 000 '{tip_object}'")

    result = sync_with_target(_request(work))

    assert marker.exists() and not os.access(tip_object, os.R_OK)
    commit_exit_codes = git_spy.exit_codes_of("commit", "--no-edit")
    assert commit_exit_codes and all(commit_exit_codes)
    assert result.status == "blocked" and result.error.startswith("merge commit failed: ")
    _assert_blocked_with_one_row_on_the_recorded_head(repos, head, origin_before)
    assert git_spy.ran("push") == []


@pytest.mark.parametrize("parents", STRAY_HOOKS.values(), ids=STRAY_HOOKS.keys())
def test_target_sync_whose_merge_commit_is_replaced_by_a_wrong_commit_with_exit_code_zero_is_blocked_and_put_back(
    repos_with: Callable[..., FlowRepos], git_spy: SpyGit, parents: str
) -> None:
    repos = repos_with(CLEAN_TARGET_MOVE, FLOW_CODE)
    work = repos.work
    head, tip, origin_before = _before_the_sync(repos)
    marker = _stray_once(work, parents)

    result = sync_with_target(_request(work))

    assert marker.exists() and git_spy.exit_codes_of("commit", "--no-edit") == [0]
    stray = _only_stray(work)
    assert checked_git(work, *PARENTS, stray).split()[1:] != [head, tip]
    assert result.status == "blocked" and "unchanged" not in result.error
    assert f"Branch '{FLOW_BRANCH}' was put back from {stray} to {head}" in result.error
    assert f"{STRAY_COMMIT_REF_PREFIX}{stray}" in result.error
    _assert_blocked_with_one_row_on_the_recorded_head(repos, head, origin_before)
    assert not (work / TARGET_FILE).exists() and git_spy.ran("push") == []


def test_target_sync_whose_commit_is_answered_with_128_after_a_parentless_commit_was_written_is_blocked_and_put_back(
    repos_with: Callable[..., FlowRepos], git_spy: SpyGit
) -> None:
    repos = repos_with(CLEAN_TARGET_MOVE, FLOW_CODE)
    work = repos.work
    head, _tip, origin_before = _before_the_sync(repos)

    def stray_then_128(args: list[str]) -> subprocess.CompletedProcess[str] | None:
        # why: the commit of the blocked row runs after the merge was ended, and it is not to be hit
        if args[:1] != ["commit"] or not (work / ".git" / "MERGE_HEAD").exists():
            return None
        assert run_git(args, cwd=str(work), check=False).returncode == 0
        write_stray_commit(work)
        return subprocess.CompletedProcess(args, 128, "", "fatal: cannot update the ref 'HEAD'")

    git_spy.answers.insert(0, stray_then_128)

    result = sync_with_target(_request(work))

    stray = _only_stray(work)
    assert git_spy.exit_codes_of("commit", "--no-edit") == [128]
    assert checked_git(work, *PARENTS, stray).split()[1:] == []
    assert git_spy.exit_codes_of("merge", "--abort") == [128]
    assert result.status == "blocked"
    assert result.error.startswith("merge commit failed: fatal: cannot update the ref 'HEAD' Branch ")
    assert f"was put back from {stray} to {head}" in result.error and "unchanged" not in result.error
    _assert_blocked_with_one_row_on_the_recorded_head(repos, head, origin_before)
    assert git_spy.ran("push") == []


def test_calibration_ends_and_pushes_nothing_when_its_target_sync_leaves_a_wrong_commit(
    repos_with: Callable[..., FlowRepos], git_spy: SpyGit, monkeypatch: pytest.MonkeyPatch
) -> None:
    repos = repos_with(*ledger_conflict(1), FLOW_CODE, base=CODE_BASE)
    work = repos.work
    head, origin_before = checked_git(work, "rev-parse", "HEAD"), checked_git(repos.origin, *ALL_REFS)
    context = _context(work, intent_branch=None, plan_branch=None, execution_branch=FLOW_BRANCH)
    record_diff_gate(context, DiffGate(True, head, None, "main"))
    monkeypatch.setattr("sandbox_executor.flow.calibrate_target_sync.baseline_sync_refusal", lambda *_a: None)
    marker = _stray_once(work)

    failure = sync_before_calibration(context, CALIBRATION_START)

    assert marker.exists() and git_spy.exit_codes_of("commit", "--no-edit") == [0]
    stray = _only_stray(work)
    assert failure is not None and failure.status == StageStatus.FAILED
    assert failure.error.startswith("Calibrate stage failed: ")
    assert f"was put back from {stray} to {head}" in failure.error
    assert checked_git(work, "rev-parse", "HEAD~1") == head and refs_under(work, RECORD_REFS) == {}
    assert checked_git(repos.origin, *ALL_REFS) == origin_before and git_spy.ran("push") == []


def test_target_sync_whose_merge_never_begins_once_is_run_again_and_the_right_commit_is_pushed(
    repos_with: Callable[..., FlowRepos], git_spy: SpyGit, monkeypatch: pytest.MonkeyPatch
) -> None:
    repos = repos_with(CLEAN_TARGET_MOVE, FLOW_CODE)
    work = repos.work
    head, tip = checked_git(work, "rev-parse", "HEAD"), checked_git(work, "rev-parse", TARGET)
    in_the_way = _write(work, TARGET_FILE, "not tracked\n")
    waited: list[float] = []

    def remove_the_file(seconds: float) -> None:
        waited.append(seconds)
        in_the_way.unlink()

    monkeypatch.setattr(merge_commit_guard, "wait_between_attempts", remove_the_file)

    result = sync_with_target(_request(work))

    assert git_spy.exit_codes_of("merge", "--no-ff") == [2, 0] and waited == [5.0]
    assert result.status == "merged" and checked_git(work, *PARENTS, "HEAD").split()[1:] == [head, tip]
    assert checked_git(repos.origin, "rev-parse", FLOW_BRANCH) == checked_git(work, "rev-parse", "HEAD")
    assert refs_under(work, "refs/holon/") == {} and refs_under(repos.origin, "refs/holon/") == {}


def test_target_sync_whose_merge_never_begins_is_tried_three_times_and_no_merge_commit_is_run(
    repos_with: Callable[..., FlowRepos], git_spy: SpyGit, waits: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    repos = repos_with(CLEAN_TARGET_MOVE, FLOW_CODE)
    work = repos.work
    head, origin_before = checked_git(work, "rev-parse", "HEAD"), checked_git(repos.origin, *ALL_REFS)
    in_the_way = _write(work, TARGET_FILE, "not tracked\n")

    with caplog.at_level(logging.WARNING, logger="sandbox_executor.merge_commit_guard"):
        result = sync_with_target(_request(work))

    assert git_spy.exit_codes_of("merge", "--no-ff") == [2, 2, 2] and waits == [5.0, 15.0]
    assert git_spy.ran("commit", "--no-edit") == [] and git_spy.ran("reset") == []
    assert caplog.text.count("would be overwritten by merge") == 3
    assert result.status == "blocked"
    assert result.error.startswith("git merge did not start (is the worktree clean?): ")
    assert "would be overwritten by merge" in result.error
    assert checked_git(work, "rev-parse", "HEAD~1") == head and _sync_outcomes(work) == ["blocked"]
    assert in_the_way.read_text(encoding="utf-8") == "not tracked\n"
    assert refs_under(work, "refs/holon/") == {} and checked_git(repos.origin, *ALL_REFS) == origin_before


@EACH_FAULT
def test_target_sync_that_cannot_prove_the_branch_right_is_blocked_without_a_row_and_keeps_the_record(
    repos_with: Callable[..., FlowRepos], git_spy: SpyGit, fault: Fault
) -> None:
    repos = repos_with(CLEAN_TARGET_MOVE, FLOW_CODE)
    work = repos.work
    head, tip = checked_git(work, "rev-parse", "HEAD"), checked_git(work, "rev-parse", TARGET)
    origin_before = checked_git(repos.origin, *ALL_REFS)
    marker = fault.leave_wrong(work, git_spy, "post-commit", TARGET_FILE)

    result = sync_with_target(_request(work))

    stray, error = checked_git(work, "rev-parse", "HEAD"), result.error
    assert marker.exists() and stray not in (head, tip)
    assert len(git_spy.ran("reset", "--merge")) == fault.resets_run
    assert result.status == "blocked" and "unchanged" not in error
    assert f"'{FLOW_BRANCH}'" in error and head in error and (stray in error or tip in error)
    assert f"{RECORDED_HEAD_REF_PREFIX}{FLOW_BRANCH} stays" in error
    assert git_spy.ran("commit", "-q") == [] and "blocked" not in _sync_outcomes(work)
    assert refs_under(work, RECORD_REFS) == _stored_record(FLOW_BRANCH, head, tip)
    assert checked_git(repos.origin, *ALL_REFS) == origin_before and git_spy.ran("push") == []


def _adopt_interrupted_sync_merge(work: Path, arrange: Callable[[Path], object] = lambda _work: None) -> MergeAdoption:
    checked_git(work, "merge", "--no-ff", "--no-commit", "-m", f"{SYNC_MERGE_PREFIX}{TARGET}", TARGET)
    assert (work / ".git" / "MERGE_HEAD").exists()
    arrange(work)
    request = SyncRequest(
        str(work), FLOW_BRANCH, "main", "review", SyncBoundary.FLOW_START, str(work / LEDGER), "E-3-z"
    )
    adoption = adopt_merge_in_progress(request)
    assert adoption is not None
    return adoption


def test_resumed_target_sync_merge_whose_commit_is_right_is_pushed(
    repos_with: Callable[..., FlowRepos], git_spy: SpyGit
) -> None:
    repos = repos_with(CLEAN_TARGET_MOVE, FLOW_CODE)
    work = repos.work
    head, tip = checked_git(work, "rev-parse", "HEAD"), checked_git(work, "rev-parse", TARGET)

    adoption = _adopt_interrupted_sync_merge(work)

    assert adoption.action == "completed" and git_spy.exit_codes_of("commit", "--no-edit") == [0]
    assert checked_git(work, *PARENTS, "HEAD").split()[1:] == [head, tip]
    assert checked_git(repos.origin, "rev-parse", FLOW_BRANCH) == checked_git(work, "rev-parse", "HEAD")
    assert refs_under(work, "refs/holon/") == {} and refs_under(repos.origin, "refs/holon/") == {}


# why: the target sync refuses a worktree with an unstaged change before it merges, so the files a failed merge must
# why: keep are asserted at the resume, which takes over a merge whose worktree may hold them
def test_resumed_target_sync_merge_whose_commit_is_wrong_is_not_pushed_and_uncommitted_files_keep_their_content(
    repos_with: Callable[..., FlowRepos], git_spy: SpyGit
) -> None:
    repos = repos_with(CLEAN_TARGET_MOVE, FLOW_CODE)
    work = repos.work
    head, origin_before = checked_git(work, "rev-parse", "HEAD"), checked_git(repos.origin, *ALL_REFS)

    def uncommitted_files_and_a_wrong_commit(work: Path) -> None:
        _write(work, APP, "x = 1\nnot staged\n")
        _write(work, "untracked.txt", "not tracked\n")
        _stray_once(work)

    adoption = _adopt_interrupted_sync_merge(work, uncommitted_files_and_a_wrong_commit)

    stray = _only_stray(work)
    assert (work.parent / "post-commit-fired.txt").exists()
    assert git_spy.exit_codes_of("commit", "--no-edit") == [0] and checked_git(work, *PARENTS, stray).split()[1:] == []
    assert adoption.action == "aborted" and f"was put back from {stray} to {head}" in adoption.error
    assert checked_git(work, "rev-parse", "HEAD") == head and not (work / ".git" / "MERGE_HEAD").exists()
    assert refs_under(work, RECORD_REFS) == {}
    assert checked_git(work, "status", "--porcelain", strip=False) == f" M {APP}\n?? untracked.txt\n"
    assert (work / APP).read_text(encoding="utf-8") == "x = 1\nnot staged\n"
    assert (work / "untracked.txt").read_text(encoding="utf-8") == "not tracked\n"
    assert checked_git(repos.origin, *ALL_REFS) == origin_before and git_spy.ran("push") == []


def _diverged_plan_branch(work: Path) -> None:
    _git(work, "push", "-q", "origin", f"{TARGET}:refs/heads/{PLAN}")
    commit_on(work, PLAN, {REMOTE_FILE: "remote\n"}, "commit of another host")
    _git(work, "checkout", "-q", "-B", PLAN, TARGET)
    _commit_locally(work, "docs/local.md", "local\n")


def test_plan_branch_refresh_whose_merge_commit_is_replaced_by_a_wrong_commit_gives_an_error_and_pushes_nothing(
    repos_with: Callable[..., FlowRepos], git_spy: SpyGit
) -> None:
    repos = repos_with()
    work = repos.work
    _diverged_plan_branch(work)
    local_tip, origin_before = checked_git(work, "rev-parse", "HEAD"), checked_git(repos.origin, *ALL_REFS)
    marker = _stray_once(work)

    error = take_in_remote_plan_branch(_context(work), PLAN)

    assert marker.exists() and git_spy.exit_codes_of("commit", "--no-edit") == [0]
    stray = _only_stray(work)
    assert error is not None and "unchanged" not in error
    assert error.startswith(f"merge commit of origin/{PLAN} into plan branch '{PLAN}' failed: ")
    assert f"Branch '{PLAN}' was put back from {stray} to {local_tip}" in error
    assert checked_git(work, "rev-parse", "HEAD") == local_tip and not (work / ".git" / "MERGE_HEAD").exists()
    assert refs_under(work, RECORD_REFS) == {}
    assert checked_git(work, "status", "--porcelain") == ""
    assert checked_git(repos.origin, *ALL_REFS) == origin_before and git_spy.ran("push") == []


def test_plan_branch_refresh_whose_merge_never_begins_gives_the_text_of_git_after_three_attempts(
    repos_with: Callable[..., FlowRepos], git_spy: SpyGit, waits: list[float]
) -> None:
    repos = repos_with()
    work = repos.work
    _diverged_plan_branch(work)
    local_tip, origin_before = checked_git(work, "rev-parse", "HEAD"), checked_git(repos.origin, *ALL_REFS)
    in_the_way = _write(work, REMOTE_FILE, "not tracked\n")

    error = take_in_remote_plan_branch(_context(work), PLAN)

    assert git_spy.exit_codes_of("merge", "--no-ff") == [2, 2, 2] and waits == [5.0, 15.0]
    assert git_spy.ran("commit") == [] and git_spy.ran("reset") == []
    assert error is not None
    assert error.startswith(f"merge of origin/{PLAN} into plan branch '{PLAN}' did not start: ")
    assert "would be overwritten by merge" in error
    assert checked_git(work, "rev-parse", "HEAD") == local_tip and refs_under(work, "refs/holon/") == {}
    assert in_the_way.read_text(encoding="utf-8") == "not tracked\n"
    assert checked_git(repos.origin, *ALL_REFS) == origin_before


PLAN_MERGES = {
    "clean merge": ((CLEAN_TARGET_MOVE, FLOW_CODE), "pre-merge-commit", "post-merge"),
    "ledger conflict": (ledger_conflict(1), "pre-commit", "post-commit"),
}
EACH_PLAN_MERGE = pytest.mark.parametrize(
    ("commits", "hook_before", "hook_after"), PLAN_MERGES.values(), ids=PLAN_MERGES.keys()
)


def _refused_plan_merge(work: Path) -> str:
    head = checked_git(work, "rev-parse", "HEAD")

    with pytest.raises(ValueError, match="the revised plan does not merge into the existing execution") as refused:
        codemod_continuation._merge_plan_tip(str(work), FLOW_BRANCH, checked_git(work, "rev-parse", TARGET), "main")

    assert f"execution branch '{FLOW_BRANCH}': " in str(refused.value)
    assert checked_git(work, "symbolic-ref", "--short", "HEAD") == "main"
    assert checked_git(work, "rev-parse", f"refs/heads/{FLOW_BRANCH}") == head
    assert not (work / ".git" / "MERGE_HEAD").exists() and refs_under(work, RECORD_REFS) == {}
    assert checked_git(work, "status", "--porcelain") == ""
    return str(refused.value)


@EACH_PLAN_MERGE
def test_codemod_plan_merge_whose_commit_a_hook_refuses_gives_the_refusal_and_the_branch_is_unchanged(
    repos_with: Callable[..., FlowRepos], commits: tuple[FlowCommit, ...], hook_before: str, hook_after: str
) -> None:
    work = repos_with(*commits).work
    marker = install_hook(work, hook_before, *REFUSE_ONCE)

    refusal = _refused_plan_merge(work)

    assert marker.exists() and not (work.parent / f"{hook_after}-fired.txt").exists()
    assert HOOK_REFUSAL in refusal and refusal.endswith("The merge was aborted and the branch is unchanged.")
    assert refs_under(work, "refs/holon/") == {}


@EACH_PLAN_MERGE
def test_codemod_plan_merge_whose_commit_is_replaced_by_a_one_parent_commit_gives_the_refusal_and_is_put_back(
    repos_with: Callable[..., FlowRepos], commits: tuple[FlowCommit, ...], hook_before: str, hook_after: str
) -> None:
    work = repos_with(*commits).work
    head = checked_git(work, "rev-parse", "HEAD")
    marker = _stray_once(work, ONE_PARENT, hook_after)

    refusal = _refused_plan_merge(work)

    stray = _only_stray(work)
    assert marker.exists() and not (work.parent / f"{hook_before}-fired.txt").exists()
    assert checked_git(work, *PARENTS, stray).split()[1:] == [head]
    assert f"Branch '{FLOW_BRANCH}' was put back from {stray} to {head}" in refusal and "unchanged" not in refusal


@pytest.mark.parametrize(
    ("commits", "is_fast_forward"),
    [((CLEAN_TARGET_MOVE, FLOW_CODE), False), ((CLEAN_TARGET_MOVE,), True)],
    ids=["merge commit under the codemod identity", "fast-forward to the plan tip"],
)
def test_codemod_plan_merge_that_lands_is_right(
    repos_with: Callable[..., FlowRepos], git_spy: SpyGit, commits: tuple[FlowCommit, ...], is_fast_forward: bool
) -> None:
    work = repos_with(*commits).work
    head, plan_tip = checked_git(work, "rev-parse", "HEAD"), checked_git(work, "rev-parse", TARGET)

    codemod_continuation._merge_plan_tip(str(work), FLOW_BRANCH, plan_tip, "main")

    assert git_spy.exit_codes_of("merge", "-q", "--no-edit") == [0]
    assert checked_git(work, "symbolic-ref", "--short", "HEAD") == FLOW_BRANCH
    assert (checked_git(work, "rev-parse", "HEAD") == plan_tip) == is_fast_forward
    assert checked_git(work, *PARENTS, "HEAD").split()[1:] == (
        checked_git(work, *PARENTS, plan_tip).split()[1:] if is_fast_forward else [head, plan_tip]
    )
    names = checked_git(work, "log", "-1", "--format=%an|%cn")
    assert (names == f"{CODEMOD_NAME}|{CODEMOD_NAME}") != is_fast_forward
    assert refs_under(work, "refs/holon/") == {}


GATE_MERGES = {
    "clean merge": ((CLEAN_TARGET_MOVE, FLOW_CODE), "post-merge", ("merge", "--no-ff")),
    "ledger conflict": (ledger_conflict(1), "post-commit", ("commit", "-m")),
}


@WITHOUT_SECOND_PARENT
@pytest.mark.parametrize("gate_merge", GATE_MERGES.values(), ids=GATE_MERGES.keys())
def test_conflict_gate_does_not_push_a_wrong_commit_that_git_wrote_with_exit_code_zero(
    repos_with: Callable[..., FlowRepos], git_spy: SpyGit, gate_merge: tuple, parents: str
) -> None:
    commits, hook, concluding = gate_merge
    repos = repos_with(*commits)
    work = repos.work
    head, tip = checked_git(work, "rev-parse", "HEAD"), checked_git(work, "rev-parse", TARGET)
    origin_before = checked_git(repos.origin, *ALL_REFS)
    marker = _stray_once(work, parents, hook)

    outcome = conflict_merge._merge_and_push(str(work), FLOW_BRANCH, "main")

    assert marker.exists() and git_spy.exit_codes_of(*concluding) == [0]
    assert not outcome.merged and outcome.head_sha == ""
    assert f"expected {head} and {tip}, in this order" in outcome.error
    assert checked_git(work, "rev-parse", "HEAD") == head and refs_under(work, "refs/holon/") == {}
    assert checked_git(repos.origin, *ALL_REFS) == origin_before and git_spy.ran("push") == []


def test_conflict_gate_pushes_the_right_merge_commit_under_the_review_identity_and_no_private_ref(
    repos_with: Callable[..., FlowRepos], git_spy: SpyGit
) -> None:
    repos = repos_with(CLEAN_TARGET_MOVE, FLOW_CODE)
    work = repos.work
    head, tip = checked_git(work, "rev-parse", "HEAD"), checked_git(work, "rev-parse", TARGET)

    outcome = conflict_merge._merge_and_push(str(work), FLOW_BRANCH, "main")

    assert outcome.merged and len(git_spy.ran("push")) == 1
    assert checked_git(repos.origin, "rev-parse", FLOW_BRANCH) == outcome.head_sha
    assert checked_git(repos.origin, *PARENTS, FLOW_BRANCH).split()[1:] == [head, tip]
    committer = checked_git(repos.origin, "log", "-1", "--format=%cn", FLOW_BRANCH)
    assert committer == REVIEW_GIT_ENV["GIT_COMMITTER_NAME"]
    assert refs_under(repos.origin, "refs/holon/") == {}


@WITHOUT_SECOND_PARENT
def test_part_merge_does_not_push_a_commit_without_the_second_parent(
    repos_with: Callable[..., FlowRepos], git_spy: SpyGit, parents: str
) -> None:
    repos = repos_with(CLEAN_TARGET_MOVE, FLOW_CODE)
    work = repos.work
    _git(work, "push", "-q", "origin", f"{TARGET}:refs/heads/{PART}")
    origin_before = checked_git(repos.origin, *ALL_REFS)
    marker = _stray_once(work, parents, "post-merge")

    merged = part_merge.merge_branch_detailed(str(work), PART, FLOW_BRANCH, "Merge the part into its parent")

    assert marker.exists() and git_spy.exit_codes_of("merge", "--no-ff") == [0]
    assert merged.target_sha is None and merged.merge_commit is None and merged.reason
    assert checked_git(repos.origin, *ALL_REFS) == origin_before and git_spy.ran("push") == []


def _new_execution_branch(work: Path) -> None:
    _git(work, "checkout", "-q", "-b", NEW_EXECUTION)
    _commit_locally(work, "src/new.py", "n = 1\n")


def _executor_pre_push_sync(work: Path) -> None:
    # why: the executor stops with the error of the guard when the branch stays wrong; the tests judge the branch
    with contextlib.suppress(MergeGuardError):
        sync_and_reconcile_pre_push(str(work))


def _continued_codemod_run(work: Path) -> None:
    _git(work, "checkout", "-q", "main")
    target = codemod_continuation._ExecutionTarget("E-3-z", FLOW_BRANCH, continued=True)
    # why: the codemod path gives the error of the guard as a refusal; the tests judge the branch
    with contextlib.suppress(ValueError):
        codemod_continuation._check_out_execution_branch(str(work), target, "main")


def _other_children(work: Path, branch: str, parent: str, marker: str) -> set[str]:
    return set(new_local_child_branches(str(work), parent, marker, set())) - {branch}


def _refused_push_commit(work: Path, branch: str) -> str:
    with pytest.raises(HostRemoteError) as refused:
        push_commit(str(work), f"refs/heads/{branch}", branch)
    return str(refused.value)


def _refused_child_publish(work: Path, branch: str) -> str:
    parent, child = branch.removesuffix("/_").rsplit("/", 1)
    with pytest.raises(HostRemoteError) as refused:
        publish_new_child_branches(str(work), parent, child[0], _other_children(work, branch, parent, child[0]))
    return str(refused.value)


def _refused_checked_out_push(work: Path, branch: str) -> str:
    assert checked_git(work, "symbolic-ref", "--short", "HEAD") == branch
    with pytest.raises(RuntimeError) as refused:
        push_checked_out_branch(str(work))
    return str(refused.value)


def _refused_first_row_publish(work: Path, branch: str) -> str:
    rows_built: list[dict[str, Any]] = []
    refusal = publish_with_first_row(_context(work), branch, lambda: rows_built.append({}) or {})
    assert refusal is not None and rows_built == []
    return refusal


EVERY_PUSH = (_refused_push_commit, _refused_child_publish, _refused_checked_out_push)


@dataclass(frozen=True)
class WrongBranch:
    branch: str
    commits: tuple[FlowCommit, ...]
    arrange: Callable[[Path], object]
    merge: Callable[[Path], object]
    hook: str
    merged_ref: str
    merged_file: str
    refused_pushes: tuple[Callable[[Path, str], str], ...] = EVERY_PUSH


PUSHED_KINDS = {
    "new execution branch": WrongBranch(
        NEW_EXECUTION,
        (CLEAN_TARGET_MOVE,),
        _new_execution_branch,
        _executor_pre_push_sync,
        "post-commit",
        TARGET,
        TARGET_FILE,
        (*EVERY_PUSH, _refused_first_row_publish),
    ),
    "continued execution branch": WrongBranch(
        FLOW_BRANCH,
        (CLEAN_TARGET_MOVE, FLOW_CODE),
        lambda _work: None,
        _continued_codemod_run,
        "post-merge",
        TARGET,
        TARGET_FILE,
        (*EVERY_PUSH, _refused_first_row_publish),
    ),
    "plan branch": WrongBranch(
        PLAN,
        (),
        _diverged_plan_branch,
        lambda work: take_in_remote_plan_branch(_context(work), PLAN),
        "post-commit",
        f"origin/{PLAN}",
        REMOTE_FILE,
    ),
}
SYNCED_KIND = WrongBranch(
    FLOW_BRANCH,
    (CLEAN_TARGET_MOVE, FLOW_CODE),
    lambda _work: None,
    lambda work: sync_with_target(_request(work)),
    "post-commit",
    TARGET,
    TARGET_FILE,
)
MERGED_AGAIN_KINDS = {
    **{f"{name}, parentless": (kind, "") for name, kind in PUSHED_KINDS.items()},
    **{name: (kind, ONE_PARENT) for name, kind in PUSHED_KINDS.items()},
    "execution branch at the target sync": (SYNCED_KIND, ONE_PARENT),
}


def _left_wrong(
    repos_with: Callable[..., FlowRepos], git_spy: SpyGit, kind: WrongBranch, fault: Fault
) -> tuple[FlowRepos, str, str, str]:
    repos = repos_with(*kind.commits)
    work, branch_ref = repos.work, f"refs/heads/{kind.branch}"
    kind.arrange(work)
    head, tip = checked_git(work, "rev-parse", branch_ref), checked_git(work, "rev-parse", kind.merged_ref)
    marker = fault.leave_wrong(work, git_spy, kind.hook, kind.merged_file)

    kind.merge(work)

    git_spy.answers.clear()
    stray = checked_git(work, "rev-parse", branch_ref)
    assert marker.exists() and stray not in (head, tip)
    assert len(git_spy.ran("reset", "--merge")) == fault.resets_run
    assert refs_under(work, RECORD_REFS) == _stored_record(kind.branch, head, tip)
    return repos, head, tip, stray


@EACH_FAULT
@pytest.mark.parametrize("kind", PUSHED_KINDS.values(), ids=PUSHED_KINDS.keys())
def test_host_pushes_neither_a_branch_that_a_failed_merge_left_wrong_nor_a_recovery_branch_of_it(
    repos_with: Callable[..., FlowRepos], git_spy: SpyGit, host_push_waits: list[float], kind: WrongBranch, fault: Fault
) -> None:
    repos, head, tip, stray = _left_wrong(repos_with, git_spy, kind, fault)
    work, branch = repos.work, kind.branch
    origin_before = checked_git(repos.origin, *ALL_REFS)
    _git(work, "checkout", "-q", branch)
    other_executions = _other_children(work, branch, PLAN_PREFIX, "E")
    rejected = new_local_child_branches(str(work), PLAN_PREFIX, "E", other_executions)
    assert rejected == ([] if branch == PLAN else [branch])

    refusals = [refused_push(work, branch) for refused_push in kind.refused_pushes]
    kept = keep_rejected_executions(str(work), PLAN_PREFIX, other_executions)

    for refusal in refusals:
        assert "refusing to push: " in refusal and f"branch '{branch}' is on {stray}" in refusal
        assert f"recorded before the merge is {head} and the merged tip is {tip}" in refusal
    assert [(execution.branch, execution.sha, execution.remote_branch) for execution in kept] == [
        (name, stray, None) for name in rejected
    ]
    assert checked_git(repos.origin, *ALL_REFS) == origin_before and git_spy.ran("push") == []
    assert host_push_waits == []
    assert refs_under(work, RECORD_REFS) == _stored_record(branch, head, tip)


def test_host_pushes_a_new_execution_branch_that_has_no_merge_record(
    repos_with: Callable[..., FlowRepos], git_spy: SpyGit
) -> None:
    repos = repos_with(CLEAN_TARGET_MOVE)
    work = repos.work
    _new_execution_branch(work)

    pushed = publish_new_child_branches(str(work), PLAN_PREFIX, "E", {FLOW_BRANCH})

    assert pushed == [NEW_EXECUTION] and len(git_spy.ran("push")) == 1
    assert checked_git(repos.origin, "rev-parse", NEW_EXECUTION) == checked_git(work, "rev-parse", "HEAD")
    assert refs_under(repos.origin, "refs/holon/") == {}


def test_host_pushes_a_branch_whose_kept_record_proves_the_merge_right_and_removes_the_record(
    repos_with: Callable[..., FlowRepos], git_spy: SpyGit
) -> None:
    repos = repos_with(CLEAN_TARGET_MOVE, FLOW_CODE)
    work = repos.work
    head, tip = checked_git(work, "rev-parse", "HEAD"), checked_git(work, "rev-parse", TARGET)

    def no_head_after_the_commit(args: list[str]) -> subprocess.CompletedProcess[str] | None:
        is_asked_after_the_commit = args == HEAD_QUESTION and bool(git_spy.ran("commit", "--no-edit"))
        return subprocess.CompletedProcess(args, 0, "", "") if is_asked_after_the_commit else None

    git_spy.answers.insert(0, no_head_after_the_commit)
    result = sync_with_target(_request(work))
    git_spy.answers.clear()
    assert result.status == "blocked" and checked_git(work, *PARENTS, "HEAD").split()[1:] == [head, tip]
    assert refs_under(work, RECORD_REFS) == _stored_record(FLOW_BRANCH, head, tip)
    assert checked_git(repos.origin, "rev-parse", FLOW_BRANCH) == head

    push_commit(str(work), f"refs/heads/{FLOW_BRANCH}", FLOW_BRANCH)

    assert checked_git(repos.origin, "rev-parse", FLOW_BRANCH) == checked_git(work, "rev-parse", "HEAD")
    assert refs_under(work, "refs/holon/") == {} and refs_under(repos.origin, "refs/holon/") == {}


@pytest.mark.parametrize(("kind", "parents"), MERGED_AGAIN_KINDS.values(), ids=MERGED_AGAIN_KINDS.keys())
def test_wrong_branch_is_put_back_by_the_next_merge_step_on_it_and_the_push_then_works(
    repos_with: Callable[..., FlowRepos], git_spy: SpyGit, kind: WrongBranch, parents: str
) -> None:
    fault = Fault(functools.partial(_head_unreadable, parents=parents), 0)
    repos, head, tip, stray = _left_wrong(repos_with, git_spy, kind, fault)
    work, branch = repos.work, kind.branch

    outcome = kind.merge(work)

    if kind is SYNCED_KIND:
        assert (outcome.head_before, set(outcome.changed_paths)) == (head, {TARGET_FILE, EXECUTIONS_FRAGMENT})
    merged = checked_git(work, "rev-parse", f"refs/heads/{branch}")
    assert checked_git(work, *PARENTS, merged).split()[1:] == [head, tip]
    assert refs_under(work, RECORD_REFS) == {}
    assert refs_under(work, STRAY_COMMIT_REF_PREFIX) == {f"{STRAY_COMMIT_REF_PREFIX}{stray}": stray}
    assert stray not in checked_git(work, "rev-list", merged).split()
    push_commit(str(work), f"refs/heads/{branch}", branch)
    assert checked_git(repos.origin, "rev-parse", branch) == merged
    assert refs_under(repos.origin, "refs/holon/") == {}
