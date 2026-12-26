from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import git_object_retry
from sandbox_executor.flow.review.approval_fingerprint import (
    _adds_amendment_row,
    _git_bytes,
    approval_fingerprint_of,
    pr_change_fingerprint,
    reviewable_pathspecs,
)
from sandbox_executor.git_object_retry import (
    MAX_ATTEMPTS,
    RETRY_WAITS_SECONDS,
    WaitBudget,
    lasting_failure_note,
    run_completed_with_object_retry,
)
from sandbox_executor.git_retry_state import subprocess_probe

from tests.flow.helpers import _git

UNREADABLE_LINE = "unable to open loose object"
INTENTS_LEDGER = "holon-knowledge/ledger/intents.jsonl"
OBJECT_ID = "1234567890abcdef1234567890abcdef12345678"

skip_if_root = pytest.mark.skipif(os.geteuid() == 0, reason="root can read a mode-000 loose object")


@pytest.fixture(autouse=True)
def fresh_wait_budget(monkeypatch: pytest.MonkeyPatch) -> WaitBudget:
    budget = WaitBudget()
    monkeypatch.setattr(git_object_retry, "retry_wait_budget", budget)
    return budget


def _loose_object(repo: Path, object_id: str) -> Path:
    return repo / ".git" / "objects" / object_id[:2] / object_id[2:]


@pytest.fixture
def readable_after_first_wait(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[Path], list[float]]]:
    blocked: list[Path] = []
    recorded: list[float] = []

    def restore_after_wait(seconds: float) -> None:
        recorded.append(seconds)
        for path in blocked:
            path.chmod(0o444)

    def block(path: Path) -> list[float]:
        recorded.clear()
        path.chmod(0o000)
        if path not in blocked:
            blocked.append(path)
        return recorded

    monkeypatch.setattr(git_object_retry, "wait_before_retry", restore_after_wait)
    try:
        yield block
    finally:
        for path in blocked:
            path.chmod(0o444)


def _repo_with_reviewable_change(tmp_path: Path) -> tuple[Path, str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "assets").mkdir()
    (repo / "assets" / "blob.bin").write_bytes(b"\x00\x01base")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repo, "checkout", "-q", "-b", "feature")
    (repo / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
    (repo / "assets" / "blob.bin").write_bytes(b"\x00\x02head")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "change")
    head = _git(repo, "rev-parse", "HEAD").strip()
    changed_blob = _git(repo, "rev-parse", "HEAD:src/app.py").strip()
    return repo, head, changed_blob


@skip_if_root
def test_real_git_pr_change_and_approval_fingerprint_retry_denied_loose_object(
    tmp_path: Path, readable_after_first_wait: Callable[[Path], list[float]]
) -> None:
    repo, head, changed_blob = _repo_with_reviewable_change(tmp_path)
    baseline = pr_change_fingerprint(str(repo), head, "refs/remotes/origin/main")
    assert baseline is not None

    recorded = readable_after_first_wait(_loose_object(repo, changed_blob))
    assert pr_change_fingerprint(str(repo), head, "refs/remotes/origin/main") == baseline
    assert recorded == [0.5]

    recorded = readable_after_first_wait(_loose_object(repo, changed_blob))
    assert approval_fingerprint_of(str(repo), head, "main") == baseline
    assert recorded == [0.5]


@skip_if_root
def test_real_git_raw_diff_fails_without_retry_and_succeeds_with_retry_on_denied_tree_object(
    tmp_path: Path, readable_after_first_wait: Callable[[Path], list[float]]
) -> None:
    repo, head, _changed_blob = _repo_with_reviewable_change(tmp_path)
    baseline = pr_change_fingerprint(str(repo), head, "refs/remotes/origin/main")
    assert baseline is not None
    changed_tree = _git(repo, "rev-parse", "HEAD:src").strip()
    base_sha = _git(repo, "merge-base", head, "refs/remotes/origin/main").strip()
    tree_object = _loose_object(repo, changed_tree)

    tree_object.chmod(0o000)
    try:
        unretried = subprocess.run(
            ["git", "diff", "--raw", "--no-abbrev", "-z", "--no-renames", base_sha, head, *reviewable_pathspecs()],
            cwd=str(repo),
            capture_output=True,
            check=False,
        )
    finally:
        tree_object.chmod(0o444)

    assert unretried.returncode != 0
    assert UNREADABLE_LINE.encode() in unretried.stderr
    assert b"Permission denied" in unretried.stderr
    assert changed_tree.encode() in unretried.stderr

    recorded = readable_after_first_wait(tree_object)
    assert pr_change_fingerprint(str(repo), head, "refs/remotes/origin/main") == baseline
    assert recorded == [0.5]

    recorded = readable_after_first_wait(tree_object)
    assert approval_fingerprint_of(str(repo), head, "main") == baseline
    assert recorded == [0.5]


@skip_if_root
def test_real_git_adds_amendment_row_retries_denied_loose_object(
    tmp_path: Path, readable_after_first_wait: Callable[[Path], list[float]]
) -> None:
    repo = tmp_path / "ledger-repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    ledger_path = repo / INTENTS_LEDGER
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    base_row = json.dumps({"branch": "feature", "status": "proposed"}) + "\n"
    ledger_path.write_text(base_row, encoding="utf-8")
    _git(repo, "add", INTENTS_LEDGER)
    _git(repo, "commit", "-q", "-m", "approved")
    approved = _git(repo, "rev-parse", "HEAD").strip()

    amended_row = json.dumps({"branch": "feature", "status": "amended"}) + "\n"
    ledger_path.write_text(base_row + amended_row, encoding="utf-8")
    _git(repo, "add", INTENTS_LEDGER)
    _git(repo, "commit", "-q", "-m", "amend")
    head = _git(repo, "rev-parse", "HEAD").strip()
    amended_blob = _git(repo, "rev-parse", f"HEAD:{INTENTS_LEDGER}").strip()

    recorded = readable_after_first_wait(_loose_object(repo, amended_blob))
    assert _adds_amendment_row(str(repo), approved, head, {"feature"}) is True
    assert recorded == [0.5]


def test_bytes_retry_preserves_stdin_stdout_and_bytes_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    waits: list[float] = []
    monkeypatch.setattr(git_object_retry, "wait_before_retry", waits.append)
    seen_inputs: list[bytes] = []
    payload = b"HEAD\n\x00binary\n"
    denied = f"error: {UNREADABLE_LINE} {OBJECT_ID}: Permission denied\n".encode()

    def attempt(data: bytes) -> subprocess.CompletedProcess[bytes]:
        seen_inputs.append(data)
        if len(seen_inputs) == 1:
            return subprocess.CompletedProcess(["git", "cat-file", "--batch-check"], 128, b"", denied)
        return subprocess.CompletedProcess(["git", "cat-file", "--batch-check"], 0, b"abcd1234 commit 123\n", b"")

    res = run_completed_with_object_retry(["git", "cat-file", "--batch-check"], attempt, stdin_text=payload)
    assert seen_inputs == [payload, payload]
    assert waits == [0.5]
    assert res.returncode == 0
    assert res.stdout == b"abcd1234 commit 123\n"
    assert isinstance(res.stderr, bytes)


def test_bytes_retry_keeps_empty_bytes_stdin_and_annotates_bytes_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    waits: list[float] = []
    monkeypatch.setattr(git_object_retry, "wait_before_retry", waits.append)
    seen_inputs: list[bytes] = []
    denied = f"error: {UNREADABLE_LINE} {OBJECT_ID}: Permission denied\n".encode()

    def attempt(data: bytes) -> subprocess.CompletedProcess[bytes]:
        seen_inputs.append(data)
        return subprocess.CompletedProcess(["git", "cat-file", "--batch-check"], 128, b"", denied)

    res = run_completed_with_object_retry(["git", "cat-file", "--batch-check"], attempt, stdin_text=b"")
    assert seen_inputs == [b""] * MAX_ATTEMPTS
    assert waits == list(RETRY_WAITS_SECONDS)
    assert res.returncode == 128
    assert isinstance(res.stderr, bytes)
    assert lasting_failure_note(OBJECT_ID, MAX_ATTEMPTS, sum(RETRY_WAITS_SECONDS)).encode() in res.stderr


def test_git_bytes_does_not_retry_non_denied_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "plain"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("hi\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "base")

    waits: list[float] = []
    monkeypatch.setattr(git_object_retry, "wait_before_retry", waits.append)
    calls: list[list[str]] = []
    real_run = subprocess.run

    def spy(command: list[str], *args: Any, **kwargs: Any) -> Any:
        calls.append(list(command))
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy)
    assert _git_bytes(str(repo), ["diff", "refs/heads/no-such-ref", "HEAD"]) is None
    assert waits == []
    assert [cmd for cmd in calls if "diff" in cmd] == [["git", "diff", "refs/heads/no-such-ref", "HEAD"]]


def test_git_bytes_propagates_timeout_without_retrying(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    waits: list[float] = []
    monkeypatch.setattr(git_object_retry, "wait_before_retry", waits.append)
    calls = 0

    def raise_timeout(command: list[str], *args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", raise_timeout)
    with pytest.raises(subprocess.TimeoutExpired):
        _git_bytes(str(tmp_path), ["diff", "HEAD"])
    assert calls == 1
    assert waits == []


def test_bytes_stdin_missing_object_detection_handles_binary_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits: list[float] = []
    monkeypatch.setattr(git_object_retry, "wait_before_retry", waits.append)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    missing_stderr = f"fatal: bad object {OBJECT_ID}\n".encode()
    seen_inputs: list[bytes] = []

    def attempt(data: bytes) -> subprocess.CompletedProcess[bytes]:
        seen_inputs.append(data)
        return subprocess.CompletedProcess(["git", "cat-file", "--batch-check"], 128, b"", missing_stderr)

    payload = f"{OBJECT_ID}\n".encode()
    res = run_completed_with_object_retry(
        ["git", "cat-file", "--batch-check"],
        attempt,
        subprocess_probe(str(repo), None),
        stdin_text=payload,
    )
    assert seen_inputs == [payload]
    assert waits == []
    assert res.returncode == 128
    assert isinstance(res.stderr, bytes)
