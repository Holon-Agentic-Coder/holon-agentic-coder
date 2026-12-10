import os
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sandbox_executor.entrypoint import git_locks
from sandbox_executor.entrypoint.git_locks import _remove_abandoned_locks, clear_abandoned_locks, git_process_running


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("HOLON_GIT_LOCK_AGE_SECONDS", raising=False)
    repo_dir = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo_dir)], check=True)
    return repo_dir


def write_lock(repo_dir: Path, relative: str, mtime: float) -> str:
    lock = repo_dir / ".git" / relative
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("left by a git command", encoding="utf-8")
    os.utime(lock, (mtime, mtime))
    return str(lock)


def run_start_reason(run_started_at: float) -> str:
    started = datetime.fromtimestamp(run_started_at, UTC).isoformat(timespec="seconds")
    return f" (modified before this run started at {started} and no git process is running)"


def listing_that_must_not_be_read() -> bool | None:
    pytest.fail("the process listing was read")


def test_a_young_lock_from_before_the_run_start_is_removed_when_no_git_process_runs(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run_started_at = time.time() - 5
    lock = write_lock(repo, "index.lock", run_started_at - 5)

    removed, still_held = _remove_abandoned_locks(str(repo), run_started_at=run_started_at, git_running=lambda: False)

    assert removed == [lock]
    assert still_held == []
    assert not os.path.exists(lock)
    expected = f"Warning: removed abandoned git lock file {lock}{run_start_reason(run_started_at)}"
    assert expected in capsys.readouterr().err


@pytest.mark.parametrize("listing", [True, None])
def test_a_young_pre_run_lock_is_kept_when_git_runs_or_the_listing_is_unreadable(
    repo: Path, listing: bool | None
) -> None:
    run_started_at = time.time() - 5
    lock = write_lock(repo, "index.lock", run_started_at - 5)

    removed, still_held = _remove_abandoned_locks(str(repo), run_started_at=run_started_at, git_running=lambda: listing)

    assert removed == []
    assert still_held == [lock]
    assert os.path.exists(lock)


def test_a_lock_modified_after_the_run_start_is_kept_without_reading_the_listing(repo: Path) -> None:
    run_started_at = time.time() - 5
    lock = write_lock(repo, "index.lock", run_started_at + 1)

    removed, still_held = _remove_abandoned_locks(
        str(repo), run_started_at=run_started_at, git_running=listing_that_must_not_be_read
    )

    assert removed == []
    assert still_held == [lock]


def test_without_a_run_start_a_ten_second_old_lock_is_kept(repo: Path) -> None:
    lock = write_lock(repo, "index.lock", time.time() - 10)

    removed, still_held = _remove_abandoned_locks(str(repo), git_running=listing_that_must_not_be_read)

    assert removed == []
    assert still_held == [lock]


def test_without_a_run_start_an_hour_old_lock_is_removed_even_while_git_runs(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lock = write_lock(repo, "index.lock", time.time() - 3600)

    removed, still_held = _remove_abandoned_locks(str(repo), git_running=lambda: True)

    assert removed == [lock]
    assert still_held == []
    stderr_lines = capsys.readouterr().err.splitlines()
    assert stderr_lines == [f"Warning: removed abandoned git lock file {lock}"]


def test_one_sweep_over_two_pre_run_locks_reads_the_listing_once(repo: Path) -> None:
    run_started_at = time.time() - 5
    index_lock = write_lock(repo, "index.lock", run_started_at - 5)
    ref_lock = write_lock(repo, "refs/heads/x.lock", run_started_at - 5)
    listing_reads: list[str] = []

    def listing() -> bool:
        listing_reads.append("read")
        return False

    removed, _ = _remove_abandoned_locks(str(repo), run_started_at=run_started_at, git_running=listing)

    assert sorted(removed) == sorted([index_lock, ref_lock])
    assert listing_reads == ["read"]


def test_clear_abandoned_locks_passes_the_run_start_through(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(git_locks, "git_process_running", lambda: False)
    run_started_at = time.time() - 5
    lock = write_lock(repo, "index.lock", run_started_at - 5)

    clear_abandoned_locks(str(repo), run_started_at=run_started_at)

    assert not os.path.exists(lock)
    stderr_lines = capsys.readouterr().err.splitlines()
    assert stderr_lines == [f"Warning: removed abandoned git lock file {lock}{run_start_reason(run_started_at)}"]


def fake_proc_root(root: Path, names: dict[str, str]) -> str:
    for pid, name in names.items():
        (root / pid).mkdir(parents=True)
        (root / pid / "comm").write_text(name, encoding="utf-8")
    return str(root)


def test_the_proc_table_without_a_git_process_reads_false(tmp_path: Path) -> None:
    proc_root = fake_proc_root(
        tmp_path / "proc", {"1": "bash\n", "2": "python3\n", "3": "git-remote-https\n", "self": "git\n"}
    )
    (tmp_path / "proc" / "5").mkdir()

    assert git_process_running(proc_root) is False


def test_the_proc_table_with_a_git_process_reads_true(tmp_path: Path) -> None:
    proc_root = fake_proc_root(tmp_path / "proc", {"1": "bash\n", "3": "git-remote-https\n", "4": "git\n"})

    assert git_process_running(proc_root) is True


def completed_ps(stdout: str, returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["ps"], returncode, stdout=stdout, stderr="")


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (completed_ps("bash\n/usr/bin/git\n"), True),
        (completed_ps("bash\npython3\ngit-remote-https\n"), False),
        (completed_ps("", returncode=1), None),
    ],
)
def test_without_proc_the_ps_listing_decides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    result: subprocess.CompletedProcess[str],
    expected: bool | None,
) -> None:
    calls: list[tuple[list[str], dict[str, object]]] = []

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((cmd, kwargs))
        return result

    monkeypatch.setattr(git_locks.subprocess, "run", fake_run)

    assert git_process_running(str(tmp_path / "missing-proc")) is expected
    [(cmd, kwargs)] = calls
    assert cmd == ["ps", "-A", "-o", "comm="]
    assert "timeout" in kwargs


@pytest.mark.parametrize("error", [OSError("no ps"), subprocess.TimeoutExpired(["ps"], 5)])
def test_an_unrunnable_ps_listing_reads_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    def failing_run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise error

    monkeypatch.setattr(git_locks.subprocess, "run", failing_run)

    assert git_process_running(str(tmp_path / "missing-proc")) is None
