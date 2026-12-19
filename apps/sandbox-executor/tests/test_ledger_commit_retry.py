import subprocess
from pathlib import Path

import pytest
from sandbox_executor.entrypoint.ledger_commit_retry import Backoff, commit_paths_with_backoff
from sandbox_executor.git_repository import GitRepository

LEDGER = "holon-knowledge/ledger/executions.jsonl"
FRAGMENT = "holon-knowledge/ledger/pending/executions/E-1-z.jsonl"
MESSAGE = "execute: record sync failure for E-1"


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> GitRepository:
    git(tmp_path, "init", "-q", "-b", "main")
    for key, value in (("user.email", "t@holon.com"), ("user.name", "T"), ("commit.gpgsign", "false")):
        git(tmp_path, "config", key, value)
    (tmp_path / LEDGER).parent.mkdir(parents=True)
    (tmp_path / LEDGER).write_text('{"execution_id": "E-0"}\n', encoding="utf-8")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "base")
    return GitRepository(str(tmp_path))


def _write_rows(repo: GitRepository) -> list[str]:
    root = Path(repo.repo_dir)
    (root / FRAGMENT).parent.mkdir(parents=True, exist_ok=True)
    (root / FRAGMENT).write_text('{"execution_id": "E-1"}\n', encoding="utf-8")
    with (root / LEDGER).open("a", encoding="utf-8") as handle:
        handle.write('{"execution_id": "E-1"}\n')
    return [LEDGER, FRAGMENT]


def _commit_failing(repo: GitRepository, monkeypatch: pytest.MonkeyPatch, failures: int) -> list[str]:
    calls: list[str] = []
    real_commit = repo.commit

    def flaky_commit(message: str, **kwargs: bool) -> subprocess.CompletedProcess[str]:
        calls.append(message)
        if len(calls) <= failures:
            return subprocess.CompletedProcess(["git", "commit"], 128, "", "fatal: Unable to create index.lock: EAGAIN")
        return real_commit(message, **kwargs)

    monkeypatch.setattr(repo, "commit", flaky_commit)
    return calls


def _recording_backoff(sleeps: list[float]) -> Backoff:
    return Backoff(sleep=sleeps.append)


def test_a_commit_that_fails_once_is_retried_and_leaves_a_clean_tree(
    repo: GitRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _write_rows(repo)
    calls = _commit_failing(repo, monkeypatch, failures=1)
    sleeps: list[float] = []

    assert commit_paths_with_backoff(repo, paths, MESSAGE, _recording_backoff(sleeps)) is True

    assert len(calls) == 2
    assert sleeps == [0.5]
    assert repo.is_clean()


def test_an_always_failing_commit_returns_false_after_every_attempt(
    repo: GitRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _write_rows(repo)
    calls = _commit_failing(repo, monkeypatch, failures=10)
    sleeps: list[float] = []

    assert commit_paths_with_backoff(repo, paths, MESSAGE, _recording_backoff(sleeps)) is False

    assert len(calls) == Backoff().attempts
    assert sleeps == [0.5, 1.0]


def test_nothing_to_commit_returns_true_without_committing(
    repo: GitRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    head_before = git(Path(repo.repo_dir), "rev-parse", "HEAD")
    calls = _commit_failing(repo, monkeypatch, failures=0)

    assert commit_paths_with_backoff(repo, [LEDGER], MESSAGE, _recording_backoff([])) is True

    assert calls == []
    assert git(Path(repo.repo_dir), "rev-parse", "HEAD") == head_before


def test_the_message_and_paths_are_passed_through(repo: GitRepository) -> None:
    paths = _write_rows(repo)

    assert commit_paths_with_backoff(repo, paths, MESSAGE, _recording_backoff([])) is True

    root = Path(repo.repo_dir)
    assert git(root, "log", "-1", "--format=%s") == MESSAGE
    assert sorted(git(root, "show", "--name-only", "--format=", "HEAD").splitlines()) == sorted(paths)


def test_an_add_that_fails_once_is_retried_and_commits_the_rows(
    repo: GitRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _write_rows(repo)
    adds: list[list[str]] = []
    real_add = repo.add

    def flaky_add(add_paths: list[str], **kwargs: bool) -> subprocess.CompletedProcess[str]:
        adds.append(list(add_paths))
        if len(adds) == 1:
            return subprocess.CompletedProcess(["git", "add"], 128, "", "fatal: Unable to create index.lock: EAGAIN")
        return real_add(add_paths, **kwargs)

    monkeypatch.setattr(repo, "add", flaky_add)
    sleeps: list[float] = []

    assert commit_paths_with_backoff(repo, paths, MESSAGE, _recording_backoff(sleeps)) is True

    assert len(adds) == 2
    assert sleeps == [0.5]
    assert git(Path(repo.repo_dir), "log", "-1", "--format=%s") == MESSAGE
    assert repo.is_clean()
