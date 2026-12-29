from __future__ import annotations

import itertools
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor import git_object_retry
from sandbox_executor.entrypoint import planner_command, review_loop_prepare
from sandbox_executor.flow.review.approval_fingerprint import pr_change_fingerprint
from sandbox_executor.flow.review.resolver import ResolverOutcome
from sandbox_executor.flow.review.resolver_partial_edits import _preserve_partial_resolver_edits
from sandbox_executor.git import GitRepository, run_git
from sandbox_executor.git_object_retry import (
    BASELINE_WAIT_FLOOR_SECONDS,
    BASELINE_WAITS_SECONDS,
    EXTENDED_WAIT_LIMIT_SECONDS,
    MAX_ATTEMPTS,
    RETRY_WAIT_LIMIT_SECONDS,
    RETRY_WAITS_SECONDS,
    WaitBudget,
    run_with_object_retry,
)
from sandbox_executor.git_unreadable_halt import UnreadableObjectGitError

from tests.flow.helpers import _git

OBJECT_ID = "ce013625030ba8dba906f756967f9e9ca394464a"
UNREADABLE_STDERR = (
    f"error: unable to open loose object {OBJECT_ID}: Permission denied\nfatal: unable to read {OBJECT_ID}\n"
)
UNREADABLE_BYTES = UNREADABLE_STDERR.encode("utf-8")
LATE_RECOVERY_FAILURES = 4
LATE_RECOVERY_WAITS = list(RETRY_WAITS_SECONDS[:LATE_RECOVERY_FAILURES])


@pytest.fixture(autouse=True)
def fresh_wait_budget(monkeypatch: pytest.MonkeyPatch) -> WaitBudget:
    budget = WaitBudget()
    monkeypatch.setattr(git_object_retry, "retry_wait_budget", budget)
    return budget


@pytest.fixture(autouse=True)
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []
    monkeypatch.setattr(git_object_retry, "wait_before_retry", recorded.append)
    return recorded


def _denied_process(command: list[str], *, as_bytes: bool = False) -> subprocess.CompletedProcess[Any]:
    if as_bytes:
        return subprocess.CompletedProcess(command, 128, b"", UNREADABLE_BYTES)
    return subprocess.CompletedProcess(command, 128, "", UNREADABLE_STDERR)


def _fail_then_succeed(monkeypatch: pytest.MonkeyPatch, failures: int, stdout: str = "ok\n") -> list[list[str]]:
    calls: list[list[str]] = []

    def fake_run(command: list[str], *_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(command))
        if len(calls) <= failures:
            return _denied_process(command)
        return subprocess.CompletedProcess(command, 0, stdout, "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


def _repo_with_feature_commit(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "tracked.py").write_text("value = 1\n", encoding="utf-8")
    _git(repo, "add", "tracked.py")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repo, "checkout", "-q", "-b", "feature")
    (repo / "tracked.py").write_text("value = 2\n", encoding="utf-8")
    _git(repo, "add", "tracked.py")
    _git(repo, "commit", "-q", "-m", "feature change")
    return repo, _git(repo, "rev-parse", "HEAD").strip()


def test_retry_waits_grow_strictly_above_previous_limit_within_process_budget() -> None:
    assert len(RETRY_WAITS_SECONDS) >= 5
    assert all(earlier < later for earlier, later in itertools.pairwise(RETRY_WAITS_SECONDS))
    assert sum(RETRY_WAITS_SECONDS) > 3.5
    assert sum(RETRY_WAITS_SECONDS) <= RETRY_WAIT_LIMIT_SECONDS
    assert len(RETRY_WAITS_SECONDS) + 1 == MAX_ATTEMPTS
    assert sum(LATE_RECOVERY_WAITS) > 3.5


@pytest.mark.parametrize(
    "invoke",
    [
        lambda: planner_command.run_cmd(["git", "rev-parse", "HEAD"], cwd="/repo"),
        lambda: run_git(["rev-parse", "HEAD"], cwd="/repo"),
        lambda: review_loop_prepare.run_cmd(["git", "status", "--porcelain"], cwd="/repo"),
    ],
)
def test_stage_runner_and_resolver_command_runners_recover_after_more_than_3_5_seconds(
    invoke: Callable[[], subprocess.CompletedProcess[str]],
    monkeypatch: pytest.MonkeyPatch,
    waits: list[float],
) -> None:
    calls = _fail_then_succeed(monkeypatch, LATE_RECOVERY_FAILURES)
    result = invoke()
    assert result.returncode == 0
    assert len(calls) == LATE_RECOVERY_FAILURES + 1
    assert waits == LATE_RECOVERY_WAITS
    assert sum(waits) > 3.5


def test_reviewer_fingerprint_recovers_after_more_than_3_5_seconds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, waits: list[float]
) -> None:
    repo, head = _repo_with_feature_commit(tmp_path)
    expected = pr_change_fingerprint(str(repo), head, "refs/remotes/origin/main")
    assert expected is not None

    real_run = subprocess.run
    denied_count = 0

    def flaky_diff(command: list[str], *args: Any, **kwargs: Any) -> Any:
        nonlocal denied_count
        if command[:2] == ["git", "diff"] and denied_count < LATE_RECOVERY_FAILURES:
            denied_count += 1
            return _denied_process(command, as_bytes=not kwargs.get("text", False))
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", flaky_diff)
    assert pr_change_fingerprint(str(repo), head, "refs/remotes/origin/main") == expected
    assert denied_count == LATE_RECOVERY_FAILURES
    assert waits == LATE_RECOVERY_WAITS
    assert sum(waits) > 3.5


def test_resolver_repository_read_recovers_after_more_than_3_5_seconds(tmp_path: Path, waits: list[float]) -> None:
    calls: list[list[str]] = []

    def runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        if len(calls) <= LATE_RECOVERY_FAILURES:
            return _denied_process(cmd)
        return subprocess.CompletedProcess(cmd, 0, "diff output\n", "")

    res = GitRepository(str(tmp_path), runner=runner).run(["diff", "HEAD"])
    assert res.returncode == 0
    assert res.stdout == "diff output\n"
    assert len(calls) == LATE_RECOVERY_FAILURES + 1
    assert waits == LATE_RECOVERY_WAITS
    assert sum(waits) > 3.5


def test_lasting_unreadable_object_halt_names_object_waited_time_and_resumable(
    monkeypatch: pytest.MonkeyPatch, waits: list[float]
) -> None:
    monkeypatch.setattr(subprocess, "run", lambda cmd, *_a, **_kw: _denied_process(cmd))
    with pytest.raises(UnreadableObjectGitError) as exc_info:
        run_git(["log", "-1"], check=True)
    error = exc_info.value
    total_wait = sum(RETRY_WAITS_SECONDS)
    assert waits == list(RETRY_WAITS_SECONDS)
    assert error.object_id == OBJECT_ID
    assert error.attempts == MAX_ATTEMPTS
    assert error.waited_seconds == total_wait
    first_line = str(error).splitlines()[0]
    assert OBJECT_ID in first_line
    assert f"waited {total_wait:g}s" in first_line
    assert "resumable" in first_line
    assert error.stderr.splitlines()[0] == first_line

    git_object_retry.retry_wait_budget.spent_seconds = 0.0
    waits.clear()
    res = run_git(["log", "-1"], check=False)
    assert res.returncode == 128
    assert res.stderr.splitlines()[0] == first_line


def test_many_failing_reads_are_bounded_by_the_process_wait_limit(
    fresh_wait_budget: WaitBudget, waits: list[float]
) -> None:
    outcomes = [
        run_with_object_retry(["git", "log", "-1"], lambda: _denied_process(["git", "log", "-1"])) for _ in range(25)
    ]
    assert sum(waits) <= RETRY_WAIT_LIMIT_SECONDS
    assert sum(waits) == fresh_wait_budget.spent_seconds
    assert fresh_wait_budget.extended_spent_seconds <= EXTENDED_WAIT_LIMIT_SECONDS
    assert outcomes[3].waited_seconds >= BASELINE_WAIT_FLOOR_SECONDS
    assert any(
        f"{RETRY_WAIT_LIMIT_SECONDS:g} seconds" in outcome.note()
        and OBJECT_ID in outcome.note()
        and "waited " in outcome.note()
        and "resumable" in outcome.note()
        for outcome in outcomes
    )


def test_later_denial_after_extended_pool_exhausted_still_waits_baseline_floor(
    fresh_wait_budget: WaitBudget, waits: list[float]
) -> None:
    for _ in range(3):
        run_with_object_retry(["git", "log", "-1"], lambda: _denied_process(["git", "log", "-1"]))
    assert fresh_wait_budget.extended_spent_seconds == EXTENDED_WAIT_LIMIT_SECONDS
    waits.clear()
    outcome = run_with_object_retry(["git", "log", "-1"], lambda: _denied_process(["git", "log", "-1"]))
    assert waits == list(BASELINE_WAITS_SECONDS)
    assert outcome.waited_seconds == BASELINE_WAIT_FLOOR_SECONDS
    assert f"{EXTENDED_WAIT_LIMIT_SECONDS:g} seconds" in outcome.note()
    assert f"{RETRY_WAIT_LIMIT_SECONDS:g} seconds" in outcome.note()


@pytest.mark.parametrize(
    ("returncode", "stderr"),
    [
        (128, "fatal: bad revision 'no-such-ref'\n"),
        (1, "CONFLICT (content): Merge conflict in tracked.py\n"),
        (128, "fatal: not a git repository (or any of the parent directories): .git\n"),
    ],
)
def test_other_git_failures_are_reported_immediately_without_waiting(
    returncode: int, stderr: str, monkeypatch: pytest.MonkeyPatch, waits: list[float]
) -> None:
    calls: list[list[str]] = []

    def fail_once(cmd: list[str], *_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, returncode, "", stderr)

    monkeypatch.setattr(subprocess, "run", fail_once)
    res = run_git(["diff", "HEAD"], check=False)
    assert res.returncode == returncode
    assert res.stderr == stderr
    assert len(calls) == 1
    assert waits == []


def test_unlisted_mutating_command_is_never_retried(waits: list[float]) -> None:
    calls: list[int] = []

    def fail_once() -> subprocess.CompletedProcess[str]:
        calls.append(1)
        return _denied_process(["git", "merge", "main"])

    retried = run_with_object_retry(["git", "merge", "main"], fail_once)
    assert calls == [1]
    assert waits == []
    assert retried.waited_seconds == 0.0
    assert "waited 0s" in retried.note()
    assert "is not on the retry list" in retried.note()


def test_resolver_stopped_by_denied_object_preserves_edits_as_a_restorable_patch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, waits: list[float]
) -> None:
    repo, _head = _repo_with_feature_commit(tmp_path)
    edited_tracked = "value = 42\n"
    new_file_text = "created_by_resolver = True\n"
    (repo / "tracked.py").write_text(edited_tracked, encoding="utf-8")
    (repo / "added.py").write_text(new_file_text, encoding="utf-8")

    real_run = subprocess.run

    def deny_show(cmd: list[str], *args: Any, **kwargs: Any) -> Any:
        if cmd[:2] == ["git", "show"]:
            return _denied_process(cmd)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", deny_show)
    with pytest.raises(UnreadableObjectGitError) as exc_info:
        run_git(["show", "HEAD"], cwd=str(repo), check=True)
    halt_error = str(exc_info.value)

    logs: list[str] = []
    context: Any = SimpleNamespace(repo_dir=str(repo), log=logs.append, review_state={})
    preserved = _preserve_partial_resolver_edits(context, 1, ResolverOutcome(error=halt_error))

    assert _git(repo, "status", "--porcelain").strip() == ""
    assert (repo / "tracked.py").read_text(encoding="utf-8") == "value = 2\n"
    assert not (repo / "added.py").exists()

    patch_files = list((repo / ".git" / "holon-resolver-partial").glob("iter-1-*.patch"))
    assert len(patch_files) == 1
    patch_path = str(patch_files[0])
    assert context.review_state == {"saved_resolver_fix": patch_path}

    assert preserved.error is not None
    assert patch_path in preserved.error
    assert "git apply" in preserved.error
    assert OBJECT_ID in preserved.error
    assert f"waited {sum(RETRY_WAITS_SECONDS):g}s" in preserved.error
    assert "resumable" in preserved.error

    _git(repo, "apply", patch_path)
    assert (repo / "tracked.py").read_text(encoding="utf-8") == edited_tracked
    assert (repo / "added.py").read_text(encoding="utf-8") == new_file_text
