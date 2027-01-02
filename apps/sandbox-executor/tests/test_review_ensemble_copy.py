from __future__ import annotations

import json
import logging
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from sandbox_executor.git import GitCommandError, run_git
from sandbox_executor.review_ensemble_copy import (
    COPY_MAX_ATTEMPTS,
    COPY_RETRY_WAITS_SECONDS,
    CopyConfig,
    prepare_reviewer_copy,
)
from sandbox_executor.review_request import ReviewRequest


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True)
    return result.stdout.strip()


def _commit_file(repo: Path, rel_path: str, content: str, message: str) -> str:
    path = repo / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    _git(repo, "add", rel_path)
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _make_request(repo: Path, head_sha: str, base_ref: str = "origin/main") -> ReviewRequest:
    return ReviewRequest(
        repo_dir=str(repo),
        head_sha=head_sha,
        base_ref=base_ref,
        pr_title="Title",
        pr_body="Body",
        diff_text="",
        iteration=1,
    )


def _init_repo_with_lineage(tmp_path: Path) -> tuple[Path, str]:
    remote = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", "--initial-branch=main", str(remote))

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "--initial-branch=main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "remote", "add", "origin", str(remote))
    _commit_file(repo, "README.md", "base\n", "base commit")
    _git(repo, "push", "-u", "origin", "main")

    _git(repo, "checkout", "-b", "unrelated-a")
    _commit_file(repo, "unrelated.txt", "noise\n", "unrelated a")

    _git(repo, "checkout", "main")
    _git(repo, "checkout", "-b", "unrelated-b")
    _commit_file(repo, "unrelated_b.txt", "noise b\n", "unrelated b")
    _git(repo, "push", "origin", "unrelated-b")

    _git(repo, "checkout", "main")
    _git(repo, "checkout", "-b", "I-999/P-999/E-999/_")
    _commit_file(repo, "other.txt", "other intent\n", "other intent")

    _git(repo, "checkout", "main")
    _git(repo, "checkout", "-b", "ancestor-recorded")
    _commit_file(repo, "ancestor.txt", "ancestor\n", "recorded ancestor")

    _git(repo, "checkout", "-b", "I-100/_")
    _commit_file(repo, "intent.txt", "intent\n", "intent commit")

    _git(repo, "checkout", "-b", "I-100/P-200/_")
    _commit_file(repo, "plan.txt", "plan\n", "plan commit")

    _git(repo, "checkout", "-b", "I-100/P-200/E-300/_")
    _commit_file(
        repo,
        "holon-knowledge/ledger/intents.jsonl",
        json.dumps({"intent_id": "I-100", "branch": "I-100/_", "parent_branch": "ancestor-recorded"}) + "\n",
        "record intent lineage",
    )
    _commit_file(
        repo,
        "holon-knowledge/ledger/plans.jsonl",
        json.dumps({"plan_id": "P-200", "plan_branch": "I-100/P-200/_", "intent_branch": "I-100/_"}) + "\n",
        "record plan lineage",
    )
    head_sha = _commit_file(
        repo,
        "holon-knowledge/ledger/executions.jsonl",
        json.dumps(
            {
                "execution_id": "E-300",
                "branch": "I-100/P-200/E-300/_",
                "plan_branch": "I-100/P-200/_",
            }
        )
        + "\n",
        "record execution lineage",
    )
    return repo, head_sha


def test_copy_fetches_only_needed_refs_and_supports_diff_and_log(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    repo, head_sha = _init_repo_with_lineage(tmp_path)
    tree = tmp_path / "copy"

    with caplog.at_level(logging.INFO, logger="sandbox_executor.review_ensemble_copy"):
        elapsed = prepare_reviewer_copy(_make_request(repo, head_sha), str(tree))

    assert isinstance(elapsed, float)
    assert elapsed >= 0.0
    assert any("Prepared reviewer copy in" in record.message for record in caplog.records)

    refs = set(_git(tree, "for-each-ref", "--format=%(refname)").splitlines())
    assert refs == {
        "refs/heads/main",
        "refs/remotes/origin/main",
        "refs/heads/ancestor-recorded",
        "refs/heads/I-100/_",
        "refs/heads/I-100/P-200/_",
        "refs/heads/I-100/P-200/E-300/_",
    }
    assert "refs/heads/unrelated-a" not in refs
    assert "refs/heads/unrelated-b" not in refs
    assert "refs/remotes/origin/unrelated-b" not in refs
    assert "refs/heads/I-999/P-999/E-999/_" not in refs

    assert _git(tree, "rev-parse", "HEAD") == head_sha
    diff_out = _git(tree, "diff", "--name-only", "origin/main...HEAD")
    assert "plan.txt" in diff_out
    assert "ancestor.txt" in diff_out
    log_out = _git(tree, "log", "--oneline", "origin/main..HEAD")
    assert "record execution lineage" in log_out


def test_copy_serializes_concurrent_reviewers_and_isolates_files(tmp_path: Path) -> None:
    repo, head_sha = _init_repo_with_lineage(tmp_path)
    lock = threading.Lock()
    state_lock = threading.Lock()
    active = 0
    peak = 0

    def tracking_git(args: list[str], **kwargs):
        nonlocal active, peak
        if args and args[0] == "fetch":
            with state_lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.05)
            try:
                return run_git(args, **kwargs)
            finally:
                with state_lock:
                    active -= 1
        return run_git(args, **kwargs)

    config = CopyConfig(copy_lock=lock, git=tracking_git)
    trees = [tmp_path / f"copy_{idx}" for idx in range(3)]
    request = _make_request(repo, head_sha)

    with ThreadPoolExecutor(max_workers=3) as pool:
        durations = list(pool.map(lambda target: prepare_reviewer_copy(request, str(target), config=config), trees))

    assert len(durations) == 3
    assert all(d >= 0.0 for d in durations)
    assert peak == 1

    (trees[0] / "plan.txt").write_text("mutated by reviewer 0\n", encoding="utf-8")
    (trees[0] / "intent.txt").unlink()
    assert (trees[1] / "plan.txt").read_text(encoding="utf-8") == "plan\n"
    assert (trees[1] / "intent.txt").exists()
    assert (trees[2] / "plan.txt").read_text(encoding="utf-8") == "plan\n"
    assert (repo / "plan.txt").read_text(encoding="utf-8") == "plan\n"
    assert (repo / "intent.txt").exists()


def test_copy_retries_timeout_cleans_partial_tree_and_succeeds(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    repo, head_sha = _init_repo_with_lineage(tmp_path)
    tree = tmp_path / "copy_retry"
    fetch_attempts = 0
    waits: list[float] = []
    tree_existed_before_init: list[bool] = []

    def flaky_git(args: list[str], **kwargs):
        nonlocal fetch_attempts
        if args and args[0] == "init":
            tree_existed_before_init.append(tree.exists())
        if args and args[0] == "fetch":
            fetch_attempts += 1
            if fetch_attempts <= 2:
                raise TimeoutError("Git command timed out after 300s: git fetch")
        return run_git(args, **kwargs)

    config = CopyConfig(
        max_attempts=3,
        retry_waits=COPY_RETRY_WAITS_SECONDS,
        sleep=waits.append,
        git=flaky_git,
    )

    with caplog.at_level(logging.WARNING, logger="sandbox_executor.review_ensemble_copy"):
        elapsed = prepare_reviewer_copy(_make_request(repo, head_sha), str(tree), config=config)

    assert elapsed >= 0.0
    assert fetch_attempts == 3
    assert tree_existed_before_init == [False, False, False]
    assert waits == list(COPY_RETRY_WAITS_SECONDS)
    assert len(caplog.records) == 2
    assert "waiting 5.0s" in caplog.records[0].message
    assert "timed out after 300s" in caplog.records[0].message
    assert "waiting 15.0s" in caplog.records[1].message


def test_copy_raises_naming_attempts_when_timeouts_exhausted(tmp_path: Path) -> None:
    repo, head_sha = _init_repo_with_lineage(tmp_path)
    tree = tmp_path / "copy_exhausted"
    fetch_attempts = 0
    waits: list[float] = []

    def always_timeout_git(args: list[str], **kwargs):
        nonlocal fetch_attempts
        if args and args[0] == "fetch":
            fetch_attempts += 1
            raise TimeoutError("Git command timed out after 300s: git fetch")
        return run_git(args, **kwargs)

    config = CopyConfig(max_attempts=COPY_MAX_ATTEMPTS, sleep=waits.append, git=always_timeout_git)

    with pytest.raises(TimeoutError, match=f"copy timed out after {COPY_MAX_ATTEMPTS} attempts"):
        prepare_reviewer_copy(_make_request(repo, head_sha), str(tree), config=config)

    assert fetch_attempts == COPY_MAX_ATTEMPTS
    assert len(waits) == COPY_MAX_ATTEMPTS - 1
    assert not tree.exists()


def test_copy_retries_a_git_error_and_names_it_after_the_last_attempt(tmp_path: Path) -> None:
    repo, head_sha = _init_repo_with_lineage(tmp_path)
    tree = tmp_path / "copy_git_error"
    fetch_attempts = 0
    waits: list[float] = []

    def failing_git(args: list[str], **kwargs):
        nonlocal fetch_attempts
        if args and args[0] == "fetch":
            fetch_attempts += 1
            raise GitCommandError(128, "fetch", "fatal: bad object")
        return run_git(args, **kwargs)

    config = CopyConfig(max_attempts=3, sleep=waits.append, git=failing_git)

    with pytest.raises(RuntimeError, match=r"copy failed after 3 attempts \(waited 20s .*\): fatal: bad object"):
        prepare_reviewer_copy(_make_request(repo, head_sha), str(tree), config=config)

    assert fetch_attempts == 3
    assert waits == list(COPY_RETRY_WAITS_SECONDS)
    assert not tree.exists()


def test_copy_excludes_unrelated_intents_targeting_main_and_siblings(tmp_path: Path) -> None:
    remote = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", "--initial-branch=main", str(remote))

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "--initial-branch=main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "remote", "add", "origin", str(remote))
    _commit_file(repo, "README.md", "base\n", "base commit")
    _git(repo, "push", "-u", "origin", "main")

    for branch, filename in (
        ("I-999/_", "other_intent.txt"),
        ("I-999/P-999/_", "other_plan.txt"),
        ("I-999/P-999/E-999/_", "other_exec.txt"),
        ("parent-intent-recorded", "parent_intent.txt"),
        ("deciding-recorded", "deciding.txt"),
    ):
        _git(repo, "checkout", "main")
        _git(repo, "checkout", "-b", branch)
        _commit_file(repo, filename, f"{branch}\n", f"commit {branch}")

    _git(repo, "checkout", "main")
    _git(repo, "checkout", "-b", "I-100/_")
    _commit_file(repo, "intent.txt", "intent\n", "intent commit")

    _git(repo, "checkout", "-b", "I-100/P-201/_")
    _commit_file(repo, "sibling_plan.txt", "sibling plan\n", "sibling plan")

    _git(repo, "checkout", "I-100/_")
    _git(repo, "checkout", "-b", "I-100/P-200/_")
    _commit_file(repo, "plan.txt", "plan\n", "plan commit")

    _git(repo, "checkout", "-b", "I-100/P-200/E-301/_")
    _commit_file(repo, "sibling_exec.txt", "sibling exec\n", "sibling exec")

    _git(repo, "checkout", "I-100/P-200/_")
    _git(repo, "checkout", "-b", "I-100/P-200/I-102/_")
    _commit_file(repo, "child_sub_intent.txt", "child sub-intent\n", "child sub-intent")

    _git(repo, "checkout", "I-100/P-200/_")
    _git(repo, "checkout", "-b", "I-100/P-200/E-300/_")
    intents_rows = [
        {
            "intent_id": "I-999",
            "branch": "I-999/_",
            "target_branch": "main",
        },
        {
            "intent_id": "I-100",
            "branch": "I-100/_",
            "target_branch": "main",
            "parent_intent_branch": "parent-intent-recorded",
            "deciding_branch": "deciding-recorded",
        },
        {
            "intent_id": "I-102",
            "branch": "I-100/P-200/I-102/_",
            "parent_intent_id": "I-100",
            "parent_intent_branch": "I-100/_",
            "target_branch": "I-100/P-200/_",
        },
    ]
    plans_rows = [
        {"plan_id": "P-999", "plan_branch": "I-999/P-999/_", "intent_branch": "I-999/_"},
        {"plan_id": "P-201", "plan_branch": "I-100/P-201/_", "intent_branch": "I-100/_"},
        {"plan_id": "P-200", "plan_branch": "I-100/P-200/_", "intent_branch": "I-100/_"},
    ]
    exec_rows = [
        {"execution_id": "E-999", "execution_branch": "I-999/P-999/E-999/_", "plan_branch": "I-999/P-999/_"},
        {"execution_id": "E-301", "execution_branch": "I-100/P-200/E-301/_", "plan_branch": "I-100/P-200/_"},
        {"execution_id": "E-300", "execution_branch": "I-100/P-200/E-300/_", "plan_branch": "I-100/P-200/_"},
    ]
    _commit_file(
        repo,
        "holon-knowledge/ledger/intents.jsonl",
        "".join(json.dumps(row) + "\n" for row in intents_rows),
        "record intents",
    )
    _commit_file(
        repo,
        "holon-knowledge/ledger/plans.jsonl",
        "".join(json.dumps(row) + "\n" for row in plans_rows),
        "record plans",
    )
    head_sha = _commit_file(
        repo,
        "holon-knowledge/ledger/executions.jsonl",
        "".join(json.dumps(row) + "\n" for row in exec_rows),
        "record executions",
    )

    tree = tmp_path / "copy"
    prepare_reviewer_copy(_make_request(repo, head_sha), str(tree))
    refs = set(_git(tree, "for-each-ref", "--format=%(refname)").splitlines())
    assert refs == {
        "refs/heads/main",
        "refs/remotes/origin/main",
        "refs/heads/parent-intent-recorded",
        "refs/heads/deciding-recorded",
        "refs/heads/I-100/_",
        "refs/heads/I-100/P-200/_",
        "refs/heads/I-100/P-200/E-300/_",
    }


def test_copy_seconds_excludes_initial_copy_lock_queue_wait(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sandbox_executor import review_ensemble_copy

    now = [100.0]

    class _QueuedLock:
        def __enter__(self) -> None:
            now[0] += 10.0

        def __exit__(self, *_exc: object) -> None:
            return None

    def fake_create(_source: str, _request: ReviewRequest, _tree: str, _timeout: int, _git: object) -> int:
        now[0] += 0.25
        return 4

    monkeypatch.setattr(review_ensemble_copy.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(review_ensemble_copy, "_create_copy_once", fake_create)
    config = CopyConfig(copy_lock=_QueuedLock())  # type: ignore[arg-type]
    elapsed = prepare_reviewer_copy(_make_request(tmp_path, "deadbeef"), str(tmp_path / "copy"), config=config)
    assert elapsed == 0.25
