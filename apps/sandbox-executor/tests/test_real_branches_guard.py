import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from sandbox_executor import flow_run_rows
from sandbox_executor.cli import main

from tests import network_guard

# why: a module object, because importing the test functions by name would collect them a second time here
from tests.cli import test_flow_status_cli as flow_status_cli_tests
from tests.flow.conftest import _flow_repos_template, flow_repos
from tests.flow.decomposition_fakes import child_branch, publish_child, publish_intent_row
from tests.hermetic_fixtures import REPO_ROOT
from tests.process_helpers import checked_git
from tests.real_branches_guard import (
    RealBranchesReadBlockedError,
    guarded_popen,
    ref_listing_subcommand,
    repository_identity,
)

__all__ = ["_flow_repos_template", "flow_repos"]

AFFECTED_LIST_MODE_TESTS = (
    flow_status_cli_tests.test_list_mode_shows_latest_attempt_per_slug_newest_first,
    flow_status_cli_tests.test_empty_directory_reports_no_runs_and_exits_zero,
    flow_status_cli_tests.test_missing_directory_reports_no_runs_and_exits_zero,
)
STAND_IN_ROOT = "I-1-root/_"
STAND_IN_PLAN = "I-1-root/P-2-CLA-CO5.5/_"
STAND_IN_CHILD = child_branch(STAND_IN_PLAN, 3)


class GuardedRepository(NamedTuple):
    main: Path
    linked: Path
    identity: frozenset[str]


@pytest.fixture
def guarded_repo(tmp_path: Path) -> GuardedRepository:
    main_worktree = tmp_path / "guarded"
    linked = tmp_path / "linked"
    checked_git(tmp_path, "init", "-q", str(main_worktree))
    checked_git(main_worktree, "commit", "--allow-empty", "-q", "-m", "init")
    checked_git(main_worktree, "worktree", "add", "-q", str(linked), "-b", "feature")
    return GuardedRepository(main_worktree, linked, repository_identity(str(main_worktree)))


@pytest.fixture
def unrelated_repo(tmp_path: Path) -> Path:
    unrelated = tmp_path / "unrelated"
    checked_git(tmp_path, "init", "-q", str(unrelated))
    checked_git(unrelated, "commit", "--allow-empty", "-q", "-m", "init")
    return unrelated


@pytest.mark.parametrize(
    ("argv", "listing"),
    [
        (["git", "for-each-ref"], "git for-each-ref"),
        (["git", "show-ref"], "git show-ref"),
        (["git", "branch"], "git branch"),
        (["git", "branch", "--list", "I-*"], "git branch"),
        (["git", "branch", "-a"], "git branch"),
        (["git", "branch", "-r"], "git branch"),
        (["git", "-C", "somewhere", "branch"], "git branch"),
        (["git", "-c", "k=v", "for-each-ref", "--format=%(refname)"], "git for-each-ref"),
        ("git for-each-ref refs/remotes/origin/", "git for-each-ref"),
        (["git", "log", "--all"], "git log"),
        (["git", "log", "--oneline", "--branches=I-*"], "git log"),
        (["git", "log", "--remotes"], "git log"),
        (["git", "rev-parse", "--all"], "git rev-parse"),
        (["git", "rev-parse", "--branches"], "git rev-parse"),
        (["git", "rev-parse", "--remotes=origin"], "git rev-parse"),
        (["git", "describe", "--all"], "git describe"),
        (["git", "worktree", "list", "--porcelain"], "git worktree list"),
        (["git", "-C", "x", "worktree", "list"], "git worktree list"),
        ("git log --all", "git log"),
    ],
)
def test_ref_listing_commands_are_classified_as_listings(argv: list[str] | str, listing: str) -> None:
    assert ref_listing_subcommand(argv, shell=isinstance(argv, str)) == listing


@pytest.mark.parametrize(
    "argv",
    [
        ["git", "status"],
        ["git", "rev-parse", "HEAD"],
        ["git", "branch", "--show-current"],
        ["git", "branch", "new-name"],
        ["git", "branch", "-D", "x"],
        ["git", "log", "-1", "HEAD"],
        ["git", "log", "--", "--all"],
        ["git", "rev-parse", "--show-toplevel"],
        ["git", "rev-parse", "--all-progress"],
        ["git", "describe", "--tags"],
        ["git", "worktree", "add", "x"],
        ["git", "worktree", "prune"],
        ["gh", "pr", "list"],
        ["ls"],
    ],
)
def test_non_listing_commands_are_not_classified(argv: list[str]) -> None:
    assert ref_listing_subcommand(argv) is None


def test_listing_in_the_guarded_repository_by_cwd_is_refused(guarded_repo: GuardedRepository) -> None:
    blocked: list[str] = []
    with pytest.raises(RealBranchesReadBlockedError):
        guarded_popen(blocked, guarded_repo.identity)(["git", "for-each-ref"], cwd=guarded_repo.main)
    assert blocked == [f"git for-each-ref in {guarded_repo.main}"]


def test_listing_in_a_linked_worktree_of_the_guarded_repository_is_refused(guarded_repo: GuardedRepository) -> None:
    blocked: list[str] = []
    with pytest.raises(RealBranchesReadBlockedError):
        guarded_popen(blocked, guarded_repo.identity)(["git", "-C", str(guarded_repo.linked), "branch", "-a"])
    assert len(blocked) == 1


def test_worktree_list_in_a_linked_worktree_of_the_guarded_repository_is_refused(
    guarded_repo: GuardedRepository,
) -> None:
    blocked: list[str] = []
    with pytest.raises(RealBranchesReadBlockedError):
        guarded_popen(blocked, guarded_repo.identity)(["git", "-C", str(guarded_repo.linked), "worktree", "list"])
    assert blocked == [f"git worktree list in {guarded_repo.linked}"]


@pytest.mark.parametrize("relative", [True, False])
def test_listing_aimed_by_dash_c_from_another_cwd_is_refused(
    guarded_repo: GuardedRepository, tmp_path: Path, relative: bool
) -> None:
    blocked: list[str] = []
    directory = "guarded" if relative else str(guarded_repo.main)
    with pytest.raises(RealBranchesReadBlockedError):
        guarded_popen(blocked, guarded_repo.identity)(["git", "-C", directory, "show-ref"], cwd=tmp_path)
    assert len(blocked) == 1


@pytest.mark.parametrize("guarded_first", [True, False])
@pytest.mark.parametrize("command", [["git", "for-each-ref"], ["git", "-C", ".", "for-each-ref"]])
def test_dot_listings_from_different_directories_are_judged_on_their_own_directory(
    guarded_repo: GuardedRepository,
    unrelated_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    guarded_first: bool,
    command: list[str],
) -> None:
    repository_identity.cache_clear()
    blocked: list[str] = []
    directories = [guarded_repo.main, unrelated_repo] if guarded_first else [unrelated_repo, guarded_repo.main]
    for directory in directories:
        monkeypatch.chdir(directory)
        if directory == guarded_repo.main:
            with pytest.raises(RealBranchesReadBlockedError):
                guarded_popen(blocked, guarded_repo.identity)(command, cwd=".", stdout=subprocess.PIPE)
        else:
            listing = guarded_popen(blocked, guarded_repo.identity)(command, cwd=".", stdout=subprocess.PIPE)
            listing.communicate()
            assert listing.returncode == 0
    assert blocked == [f"git for-each-ref in {os.path.realpath(guarded_repo.main)}"]


def test_a_swallowed_refusal_stays_recorded_for_teardown(
    guarded_repo: GuardedRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocked: list[str] = []
    monkeypatch.setattr(subprocess, "Popen", guarded_popen(blocked, guarded_repo.identity))
    with pytest.raises(RealBranchesReadBlockedError):
        subprocess.run(["git", "for-each-ref"], cwd=guarded_repo.main, check=False)
    assert blocked == [f"git for-each-ref in {guarded_repo.main}"]


def test_listing_in_an_unrelated_repository_runs_unchanged(
    guarded_repo: GuardedRepository, unrelated_repo: Path
) -> None:
    blocked: list[str] = []
    listing = guarded_popen(blocked, guarded_repo.identity)(
        ["git", "for-each-ref", "--format=%(refname)"], cwd=unrelated_repo, stdout=subprocess.PIPE, text=True
    )
    out, _ = listing.communicate()
    assert listing.returncode == 0
    assert out.splitlines() == ["refs/heads/main"]
    assert blocked == []


def test_non_listing_command_in_the_guarded_repository_runs_unchanged(guarded_repo: GuardedRepository) -> None:
    blocked: list[str] = []
    status = guarded_popen(blocked, guarded_repo.identity)(
        ["git", "status", "--short"], cwd=guarded_repo.main, stdout=subprocess.PIPE, text=True
    )
    status.communicate()
    assert status.returncode == 0
    assert blocked == []


def test_flow_status_list_mode_aimed_at_the_checkout_is_caught(
    tmp_path: Path, real_branches_guard: list[str], real_branches_identity: frozenset[str]
) -> None:
    if not real_branches_identity:
        pytest.fail(f"git cannot identify the checkout at {REPO_ROOT}", pytrace=False)
    row = {"slug": "listed", "attempt": 1, "pid": 100, "started_at": "2026-01-01T00:00:00Z", "exit_code": 0}
    (tmp_path / flow_run_rows.RUN_ROWS_FILENAME).write_text(json.dumps(row) + "\n", encoding="utf-8")
    with pytest.raises((RealBranchesReadBlockedError, SystemExit)):
        main(["--flow-log-dir", str(tmp_path), "flow-status", "--target-worktree", REPO_ROOT])
    recorded = list(real_branches_guard)
    real_branches_guard.clear()
    assert recorded == [f"git for-each-ref in {os.path.abspath(REPO_ROOT)}"]


def test_the_guard_wraps_the_network_guarded_popen() -> None:
    assert subprocess.Popen.__name__ == "_RealBranchesGuardedPopen"
    assert any(base.__module__ == network_guard.__name__ for base in subprocess.Popen.__mro__)


def _run_guarded_listing(
    guarded_repo: GuardedRepository,
    argv: list[str],
    cwd: Path,
    env: dict[str, str] | None = None,
) -> tuple[subprocess.Popen[str], list[str]]:
    blocked: list[str] = []
    popen_cls = guarded_popen(blocked, guarded_repo.identity)
    proc = popen_cls(argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    proc.communicate()
    return proc, blocked


def test_process_invalid_git_dir_does_not_poison_cached_identity(
    guarded_repo: GuardedRepository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "missing-git-dir"))
    proc, blocked = _run_guarded_listing(guarded_repo, ["git", "for-each-ref"], cwd=guarded_repo.main)
    assert proc.returncode != 0
    assert blocked == []

    monkeypatch.delenv("GIT_DIR")
    blocked_after: list[str] = []
    with pytest.raises(RealBranchesReadBlockedError):
        guarded_popen(blocked_after, guarded_repo.identity)(["git", "for-each-ref"], cwd=guarded_repo.main)
    assert blocked_after == [f"git for-each-ref in {guarded_repo.main}"]


def test_process_unrelated_git_dir_and_work_tree_do_not_poison_cached_identity(
    guarded_repo: GuardedRepository, unrelated_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_DIR", str(unrelated_repo / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(unrelated_repo))
    proc, blocked = _run_guarded_listing(guarded_repo, ["git", "for-each-ref"], cwd=guarded_repo.main)
    assert proc.returncode == 0
    assert blocked == []

    monkeypatch.delenv("GIT_DIR")
    monkeypatch.delenv("GIT_WORK_TREE")
    blocked_after: list[str] = []
    with pytest.raises(RealBranchesReadBlockedError):
        guarded_popen(blocked_after, guarded_repo.identity)(["git", "for-each-ref"], cwd=guarded_repo.main)
    assert blocked_after == [f"git for-each-ref in {guarded_repo.main}"]


def test_process_guarded_git_dir_does_not_poison_unrelated_cached_identity(
    guarded_repo: GuardedRepository, unrelated_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_DIR", str(guarded_repo.main / ".git"))
    blocked: list[str] = []
    with pytest.raises(RealBranchesReadBlockedError):
        guarded_popen(blocked, guarded_repo.identity)(["git", "for-each-ref"], cwd=unrelated_repo)
    assert blocked == [f"git for-each-ref in {unrelated_repo}"]

    monkeypatch.delenv("GIT_DIR")
    proc, blocked_after = _run_guarded_listing(guarded_repo, ["git", "for-each-ref"], cwd=unrelated_repo)
    assert proc.returncode == 0
    assert blocked_after == []


def test_cli_git_dir_and_work_tree_override_environment(
    guarded_repo: GuardedRepository, unrelated_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_DIR", str(unrelated_repo / ".git"))
    blocked: list[str] = []
    with pytest.raises(RealBranchesReadBlockedError):
        guarded_popen(blocked, guarded_repo.identity)(
            ["git", "--git-dir", str(guarded_repo.main / ".git"), "for-each-ref"], cwd=unrelated_repo
        )
    assert len(blocked) == 1

    monkeypatch.setenv("GIT_DIR", str(guarded_repo.main / ".git"))
    proc, blocked_after = _run_guarded_listing(
        guarded_repo,
        [
            "git",
            f"--git-dir={unrelated_repo / '.git'}",
            "--work-tree",
            str(unrelated_repo),
            "for-each-ref",
        ],
        cwd=guarded_repo.main,
    )
    assert proc.returncode == 0
    assert blocked_after == []


def test_env_mapping_replaces_process_environment(
    guarded_repo: GuardedRepository, unrelated_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_DIR", str(guarded_repo.main / ".git"))
    env_without_git_dir = {key: value for key, value in os.environ.items() if key != "GIT_DIR"}
    proc, blocked = _run_guarded_listing(
        guarded_repo, ["git", "for-each-ref"], cwd=unrelated_repo, env=env_without_git_dir
    )
    assert proc.returncode == 0
    assert blocked == []

    monkeypatch.setenv("GIT_DIR", str(unrelated_repo / ".git"))
    blocked_guarded: list[str] = []
    with pytest.raises(RealBranchesReadBlockedError):
        guarded_popen(blocked_guarded, guarded_repo.identity)(
            ["git", "for-each-ref"], cwd=guarded_repo.main, env=env_without_git_dir
        )
    assert blocked_guarded == [f"git for-each-ref in {guarded_repo.main}"]


def test_repeated_dash_c_options_are_applied_in_order(
    guarded_repo: GuardedRepository, unrelated_repo: Path, tmp_path: Path
) -> None:
    sub = guarded_repo.main / "sub"
    sub.mkdir()
    blocked_sub: list[str] = []
    with pytest.raises(RealBranchesReadBlockedError):
        guarded_popen(blocked_sub, guarded_repo.identity)(
            ["git", "-C", str(guarded_repo.main), "-C", "sub", "for-each-ref"], cwd=unrelated_repo
        )
    assert blocked_sub == [f"git for-each-ref in {sub}"]

    blocked_empty: list[str] = []
    with pytest.raises(RealBranchesReadBlockedError):
        guarded_popen(blocked_empty, guarded_repo.identity)(
            ["git", "-C", str(guarded_repo.main), "-C", "", "for-each-ref"], cwd=unrelated_repo
        )
    assert blocked_empty == [f"git for-each-ref in {guarded_repo.main}"]

    proc, blocked_unrelated = _run_guarded_listing(
        guarded_repo,
        ["git", "-C", str(guarded_repo.main), "-C", str(unrelated_repo.resolve()), "for-each-ref"],
        cwd=tmp_path,
    )
    assert proc.returncode == 0
    assert blocked_unrelated == []


@pytest.mark.parametrize("via_env", [True, False])
def test_git_common_dir_is_honoured_from_env_and_process(
    guarded_repo: GuardedRepository, unrelated_repo: Path, monkeypatch: pytest.MonkeyPatch, via_env: bool
) -> None:
    common_dir = str(guarded_repo.main / ".git")
    blocked: list[str] = []
    if via_env:
        child_env = {**os.environ, "GIT_COMMON_DIR": common_dir}
        with pytest.raises(RealBranchesReadBlockedError):
            guarded_popen(blocked, guarded_repo.identity)(["git", "for-each-ref"], cwd=unrelated_repo, env=child_env)
    else:
        monkeypatch.setenv("GIT_COMMON_DIR", common_dir)
        with pytest.raises(RealBranchesReadBlockedError):
            guarded_popen(blocked, guarded_repo.identity)(["git", "for-each-ref"], cwd=unrelated_repo)
        monkeypatch.delenv("GIT_COMMON_DIR")
    assert blocked == [f"git for-each-ref in {unrelated_repo}"]

    proc, blocked_after = _run_guarded_listing(guarded_repo, ["git", "for-each-ref"], cwd=unrelated_repo)
    assert proc.returncode == 0
    assert blocked_after == []


def test_unidentifiable_checkout_fails_only_the_checkout_guard_test() -> None:
    child_env = {**os.environ, "GIT_TEST_ASSUME_DIFFERENT_OWNER": "1"}
    benign = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "--no-header",
            "apps/sandbox-executor/tests/test_real_branches_guard.py::test_the_guard_wraps_the_network_guarded_popen",
        ],
        cwd=REPO_ROOT,
        env=child_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert benign.returncode == 0, benign.stdout + benign.stderr

    checkout_guard = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "--no-header",
            "apps/sandbox-executor/tests/test_real_branches_guard.py::test_flow_status_list_mode_aimed_at_the_checkout_is_caught",
        ],
        cwd=REPO_ROOT,
        env=child_env,
        capture_output=True,
        text=True,
        check=False,
    )
    combined = checkout_guard.stdout + checkout_guard.stderr
    assert checkout_guard.returncode != 0, combined
    assert "git cannot identify the checkout" in combined


class _RecordingCapsys:
    def __init__(self, capsys: pytest.CaptureFixture[str]) -> None:
        self._capsys = capsys
        self._chunks: list[str] = []

    def readouterr(self) -> Any:
        captured = self._capsys.readouterr()
        self._chunks.append(captured.out + captured.err)
        return captured

    def drain(self) -> str:
        self.readouterr()
        return "".join(self._chunks)


def _run_affected_list_mode_tests(base: Path, capsys: pytest.CaptureFixture[str]) -> dict[str, str]:
    recorded: dict[str, str] = {}
    for affected_test in AFFECTED_LIST_MODE_TESTS:
        test_directory = base / affected_test.__name__
        test_directory.mkdir(parents=True)
        recorder: Any = _RecordingCapsys(capsys)
        affected_test(test_directory, recorder)
        recorded[affected_test.__name__] = recorder.drain()
    return recorded


def _record_stand_in_flow_status(log_dir: Path, capsys: pytest.CaptureFixture[str]) -> str:
    recorder = _RecordingCapsys(capsys)
    with pytest.raises(SystemExit) as exit_info:
        main(["--flow-log-dir", str(log_dir), "flow-status"])
    assert exit_info.value.code == 0
    return recorder.drain()


def _plant_sub_intent_branches(stand_in: Path) -> None:
    publish_intent_row(stand_in, STAND_IN_ROOT, "main", slug="root", goal="Change the application")
    publish_child(stand_in, STAND_IN_CHILD, STAND_IN_ROOT, "child", "The child works")


def test_affected_list_mode_tests_ignore_sub_intent_branches_of_a_stand_in_checkout(
    flow_repos: tuple[Path, Path], tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    stand_in, _origin = flow_repos
    monkeypatch.chdir(stand_in)
    before = _run_affected_list_mode_tests(tmp_path / "before", capsys)
    control_before = _record_stand_in_flow_status(tmp_path / "control-before", capsys)
    _plant_sub_intent_branches(stand_in)
    control_after = _record_stand_in_flow_status(tmp_path / "control-after", capsys)
    after = _run_affected_list_mode_tests(tmp_path / "after", capsys)
    assert control_after != control_before
    assert f'{STAND_IN_CHILD}  sub_intent="child"' in control_after.splitlines()
    assert all(before.values())
    assert after == before
