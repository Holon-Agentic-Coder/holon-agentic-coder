from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import git_ref_helpers, review_target
from sandbox_executor.bounded_retry import BoundedRetry
from sandbox_executor.entrypoint import execution_workspace, review_loop
from sandbox_executor.git import GitRepository

from tests.flow.github.fake_github import FakeGitHub, ci_checks_payload, merge_view
from tests.flow.sleep_patch import scoped_sleep_patch
from tests.process_helpers import checked_git
from tests.review_fakes import FakeEnsemble

PLAN = "I-1-start/P-2-x/_"
EXEC = "I-1-start/P-2-x/E-3-x/_"
CONFIGURATION_ERROR = "fatal: unknown error occurred while reading the configuration files"
TRUST = "safe.directory"
HEAD_COMMIT = "HEAD^{commit}"
CHECKED_OUT = "git symbolic-ref --short -q HEAD"
LOCAL_TIP = f"refs/heads/{EXEC}^{{commit}}"
FETCHED_PLAN = f"--quiet refs/remotes/origin/{PLAN}\n"
FETCHED_EXEC = f"--quiet refs/remotes/origin/{EXEC}\n"
NAMES_OF_DIFF = "git diff --name-only"
NAMES_OF_LOG = "git log --first-parent --no-merges --name-only"
REVIEW_DIFF = "git diff refs/remotes/origin/main..."


class _UnreadableConfiguration:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.failures: dict[str, int] = {}
        self.text = CONFIGURATION_ERROR
        self.failed: list[str] = []
        self.waits: list[float] = []
        real_run = subprocess.run

        def run(command: Any, *args: Any, **options: Any) -> subprocess.CompletedProcess[Any]:
            line = f"{' '.join(map(str, command))}\n" if isinstance(command, (list, tuple)) else str(command)
            for part, left in self.failures.items():
                if left and line.startswith("git ") and part in line:
                    self.failures[part] = left - 1
                    self.failed.append(part)
                    return subprocess.CompletedProcess(command, 128, "", f"{self.text}\n")
            return real_run(command, *args, **options)

        monkeypatch.setattr(subprocess, "run", run)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    path = tmp_path / "work"
    path.mkdir()
    checked_git(path, "init", "-q", "-b", "main")
    checked_git(path, "config", "user.email", "test@example.invalid")
    checked_git(path, "config", "user.name", "Test")
    checked_git(tmp_path, "init", "-q", "--bare", "-b", "main", "origin.git")
    checked_git(path, "remote", "add", "origin", str(tmp_path / "origin.git"))
    (path / "holon-knowledge" / "ledger").mkdir(parents=True)
    (path / "holon-knowledge" / "ledger" / "executions.jsonl").write_text("", encoding="utf-8")
    (path / "app.py").write_text("x = 1\n", encoding="utf-8")
    checked_git(path, "add", "-A")
    checked_git(path, "commit", "-q", "-m", "base")
    checked_git(path, "push", "-q", "origin", "main", f"main:refs/heads/{PLAN}")
    checked_git(path, "checkout", "-q", "-b", EXEC)
    (path / "app.py").write_text("x = 2\n", encoding="utf-8")
    checked_git(path, "commit", "-q", "-am", "change")
    checked_git(path, "push", "-q", "origin", EXEC)
    return path


@pytest.fixture
def git(repo: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_UnreadableConfiguration]:
    fake = _UnreadableConfiguration(monkeypatch)
    with scoped_sleep_patch("sandbox_executor.configuration_read_retry", fake.waits.append):
        yield fake


@pytest.fixture
def reviewers(monkeypatch: pytest.MonkeyPatch) -> FakeEnsemble:
    ensemble = FakeEnsemble()
    github = FakeGitHub(standing_view=merge_view(), checks=ci_checks_payload(passed=1))
    monkeypatch.setenv("HOLON_IN_SANDBOX", "1")
    monkeypatch.setattr("shutil.which", lambda _name: "/usr/bin/gh")
    monkeypatch.setattr("sandbox_executor.flow.review.loop.GitHubAdapter", lambda *_a, **_kw: github)
    monkeypatch.setattr("sandbox_executor.flow.review.loop_iteration.run_ensemble", ensemble)
    monkeypatch.setattr(git_ref_helpers, "workspace_mounted", lambda: True)
    monkeypatch.setattr(review_target, "workspace_mounted", lambda: True)
    return ensemble


@pytest.fixture
def run_role(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., tuple[int, dict[str, Any]]]:
    def run(target: str = EXEC, *options: str) -> tuple[int, dict[str, Any]]:
        result_file = tmp_path / "result.json"
        fixed = [f"--target-worktree={repo}", f"--result-file={result_file}", "--agent=a", "--model=m", "--skip-post"]
        monkeypatch.setattr(sys, "argv", ["review_loop", target, *fixed, "--max-iterations=1", *options])
        monkeypatch.setattr(review_loop, "check_and_resolve_stage_conflicts", lambda **_kw: None)
        with pytest.raises(SystemExit) as stopped:
            review_loop.main()
        result = json.loads(result_file.read_text(encoding="utf-8")) if result_file.exists() else {}
        return int(stopped.value.code or 0), result

    return run


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    roles: list[str] = []

    def review(**options: Any) -> dict[str, Any]:
        roles.append(f"review {options['context'].execution_branch}")
        return {"ensemble_verdict": "APPROVED", "consensus": {"approved": True, "status": "approved"}}

    def resolve(_args: Any, _repo_dir: str, head_branch: str, *_model: str) -> None:
        roles.append(f"resolve {head_branch}")
        sys.exit(0)

    monkeypatch.setattr(review_loop, "run_review_loop", review)
    monkeypatch.setattr(review_loop, "_run_resolver_mode", resolve)
    return roles


@pytest.mark.parametrize("role", ["review", "resolve"])
@pytest.mark.parametrize("read", [TRUST, HEAD_COMMIT, CHECKED_OUT])
def test_one_unreadable_answer_at_the_start_check_is_tried_again(
    run_role: Any, git: Any, started: list[str], read: str, role: str
) -> None:
    git.failures = {read: 1}

    code, _result = run_role(EXEC, *(["--resolve"] if role == "resolve" else []))

    assert (code, started) == (0, [f"{role} {EXEC}"])
    assert (git.failed, git.waits) == ([read], [5.0])


@pytest.mark.parametrize(
    "read", [LOCAL_TIP, "--git-common-dir", "--absolute-git-dir", "core.bare", "symbolic-ref -m", CHECKED_OUT]
)
def test_one_unreadable_answer_on_a_detached_head_is_tried_again(
    repo: Path, run_role: Any, git: Any, started: list[str], read: str
) -> None:
    checked_git(repo, "checkout", "-q", "--detach")
    git.failures = {read: 1}

    code, _result = run_role()

    assert (code, started) == (0, [f"review {EXEC}"])
    assert (git.failed, git.waits) == ([read], [5.0])
    assert checked_git(repo, "symbolic-ref", "--short", "HEAD") == EXEC


@pytest.mark.parametrize("options", [(), ("--resolve",)], ids=["review", "resolve"])
@pytest.mark.parametrize("read", ["git ", HEAD_COMMIT, CHECKED_OUT])
def test_an_error_that_stays_ends_the_role_after_three_attempts(
    run_role: Any, git: Any, started: list[str], read: str, options: tuple[str, ...]
) -> None:
    git.failures = {read: 1000}

    code, result = run_role(EXEC, *options)

    assert (code, started) == (1, [])
    assert f"{CONFIGURATION_ERROR} (3 attempts, waited 20s between them)" in result["error"]
    assert (git.failed, git.waits) == ([read] * 3, [5.0, 15.0])


def test_an_unreadable_answer_is_no_detached_head_for_a_pull_request(
    repo: Path, run_role: Any, git: Any, started: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    head = checked_git(repo, "rev-parse", "HEAD")
    checked_git(repo, "checkout", "-q", "-b", "other")
    view = {"number": 90, "headRefName": EXEC, "headRefOid": head, "baseRefName": "main", "title": "t", "body": "b"}
    monkeypatch.setattr(
        review_target,
        "_default_run_gh",
        lambda argv, _cwd: subprocess.CompletedProcess(argv, 0, stdout=json.dumps(view), stderr=""),
    )
    git.failures = {CHECKED_OUT: 1}

    code, result = run_role("90")

    assert (code, started) == (1, [])
    assert f"checked-out branch 'other' does not match target '{EXEC}'" in result["error"]


def test_another_failure_of_the_start_check_ends_at_the_first_answer(
    run_role: Any, git: Any, started: list[str]
) -> None:
    git.failures, git.text = {HEAD_COMMIT: 1000}, "fatal: Needed a single revision"

    code, result = run_role()

    assert (code, started) == (1, [])
    assert "fatal: Needed a single revision" in result["error"]
    assert (git.failed, git.waits) == ([HEAD_COMMIT], [])


def test_a_mounted_head_that_is_not_the_review_head_ends_without_a_wait(
    run_role: Any, git: Any, started: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    view = {"number": 90, "headRefName": EXEC, "headRefOid": "f" * 40, "baseRefName": "main", "title": "", "body": ""}
    monkeypatch.setattr(
        review_target,
        "_default_run_gh",
        lambda argv, _cwd: subprocess.CompletedProcess(argv, 0, stdout=json.dumps(view), stderr=""),
    )

    code, result = run_role("90")

    assert (code, started, git.waits) == (1, [], [])
    assert "is not the review head" in result["error"]


def test_both_start_checks_use_the_attempts_and_the_error_text_of_the_shared_modules(
    repo: Path, run_role: Any, git: Any, started: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    waits_of_the_class = BoundedRetry.__init__.__defaults__[1]
    monkeypatch.setattr(BoundedRetry.__init__, "__defaults__", (2, waits_of_the_class))
    git.failures = {HEAD_COMMIT: 1000}

    _code, result = run_role()

    assert "(2 attempts, waited 5s between them)" in result["error"]
    with (
        scoped_sleep_patch("sandbox_executor.entrypoint.execution_workspace", git.waits.append),
        pytest.raises(RuntimeError, match=r"\(2 attempts, waited 5s between them\)"),
    ):
        execution_workspace.validate_mounted_workspace(GitRepository(str(repo)), str(repo), PLAN)
    assert (git.failed, git.waits) == ([HEAD_COMMIT] * 4, [5.0, 5.0])


@pytest.mark.parametrize("read", [FETCHED_PLAN, FETCHED_EXEC, NAMES_OF_DIFF, NAMES_OF_LOG, REVIEW_DIFF])
def test_one_unreadable_answer_before_the_first_reviewer_is_tried_again(
    run_role: Any, git: Any, reviewers: FakeEnsemble, read: str
) -> None:
    git.failures = {read: 1}

    code, result = run_role()

    assert code == 0, result.get("error")
    assert len(reviewers.calls) == 1
    assert (git.failed, git.waits) == ([read], [5.0])


@pytest.mark.parametrize("read", [FETCHED_PLAN, FETCHED_EXEC, NAMES_OF_DIFF, NAMES_OF_LOG, REVIEW_DIFF])
def test_an_error_that_stays_before_the_first_reviewer_names_the_text_of_git(
    run_role: Any, git: Any, reviewers: FakeEnsemble, read: str
) -> None:
    git.failures = {read: 1000}

    code, result = run_role()

    assert (code, reviewers.calls) == (1, [])
    assert "unknown error occurred while reading the configuration files" in result["error"]
    assert "(3 attempts, waited 20s between them)" in result["error"]
    assert "is not fetched from origin" not in result["error"]
    assert (git.failed, git.waits) == ([read] * 3, [5.0, 15.0])


def test_another_text_of_git_at_a_fetched_ref_is_named_at_the_first_answer(
    run_role: Any, git: Any, reviewers: FakeEnsemble
) -> None:
    git.failures, git.text = {FETCHED_PLAN: 1000}, "fatal: bad object format"

    code, result = run_role()

    assert (code, reviewers.calls, git.waits) == (1, [], [])
    assert f"'{PLAN}' cannot be read: fatal: bad object format" in result["error"]
    assert "is not fetched from origin" not in result["error"]


def test_a_ref_that_is_missing_is_reported_as_not_fetched_at_the_first_answer(
    repo: Path, run_role: Any, git: Any, reviewers: FakeEnsemble
) -> None:
    checked_git(repo, "update-ref", "-d", f"refs/remotes/origin/{PLAN}")

    code, result = run_role()

    assert (code, reviewers.calls, git.waits) == (1, [], [])
    assert f"'{PLAN}' is not fetched from origin; the host must fetch it before dispatch" in result["error"]
