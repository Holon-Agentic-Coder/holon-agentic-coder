from __future__ import annotations

import fcntl
import json
import logging
import os
import socket
import subprocess
import time
from dataclasses import asdict
from pathlib import Path

import pytest
from sandbox_executor.exit_errors import FlowRunLockRefused
from sandbox_executor.flow import process_reaper, run_lock
from sandbox_executor.flow.run_lock import FlowRunLockHeld, acquire_flow_run_lock, release_flow_run_lock, run_lock_path
from sandbox_executor.flow.run_lock_record import RunLockHolder

from tests.flow.helpers import _dead_pid, _git


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    _git(path, "commit", "-q", "--allow-empty", "-m", "seed")
    return path


def _assert_recorded(path: str | None, field: str, expected: object) -> None:
    record = json.loads(Path(str(path)).read_text(encoding="utf-8"))
    assert record[field] == expected


def _stale_record(path: str, pid: int, run_id: str = "stale0run") -> RunLockHolder:
    holder = RunLockHolder(pid, socket.gethostname(), "2026-01-01T00:00:00+00:00", "alpha", "/gone", run_id)
    Path(path).write_text(json.dumps(asdict(holder), sort_keys=True), encoding="utf-8")
    return holder


def test_acquiring_records_the_holder_in_the_common_git_directory(repo: Path) -> None:
    held = acquire_flow_run_lock(str(repo), "alpha", "run1")

    assert held is not None
    assert held.path == os.path.join(os.path.realpath(repo / ".git"), "holon-flow-run-alpha.lock")
    assert json.loads(Path(held.path).read_text(encoding="utf-8")) == {
        "pid": os.getpid(),
        "host": socket.gethostname(),
        "started_at": held.holder.started_at,
        "slug": "alpha",
        "worktree": str(repo),
        "run_id": "run1",
    }
    assert held.stale is None


def test_a_linked_worktree_and_the_main_checkout_share_one_lock_file(repo: Path, tmp_path: Path) -> None:
    linked = tmp_path / "linked"
    _git(repo, "worktree", "add", "-q", "--detach", str(linked), "main")

    assert run_lock_path(str(linked), "alpha") == run_lock_path(str(repo), "alpha")
    assert run_lock_path(str(repo / "not-yet-provisioned"), "alpha") == run_lock_path(str(repo), "alpha")


def test_the_slug_never_leaves_the_git_directory(repo: Path) -> None:
    path = run_lock_path(str(repo), "../../etc/x y")

    assert path is not None
    assert os.path.dirname(path) == os.path.realpath(repo / ".git")
    assert os.path.basename(path) == "holon-flow-run-etc-x-y.lock"


def test_a_live_holder_in_another_process_refuses_the_second_run(repo: Path, tmp_path: Path, lock_holder) -> None:
    holder = lock_holder(repo, "alpha")
    linked = tmp_path / "linked"
    _git(repo, "worktree", "add", "-q", "--detach", str(linked), "main")

    with pytest.raises(FlowRunLockHeld) as refused:
        acquire_flow_run_lock(str(linked), "alpha", "run2")

    message = str(refused.value)
    assert f"pid {holder.pid} on {socket.gethostname()}" in message
    assert refused.value.path in message
    _assert_recorded(refused.value.path, "pid", holder.pid)


def test_different_slugs_are_held_at_the_same_time(repo: Path, lock_holder) -> None:
    holder = lock_holder(repo, "alpha")

    held = acquire_flow_run_lock(str(repo), "beta", "run2")

    assert held is not None
    _assert_recorded(held.path, "pid", os.getpid())
    _assert_recorded(run_lock_path(str(repo), "alpha"), "pid", holder.pid)


def test_the_lock_is_re_entrant_within_the_holding_process(repo: Path) -> None:
    first = acquire_flow_run_lock(str(repo), "alpha", "run1")
    again = acquire_flow_run_lock(str(repo), "alpha", "run2")

    assert again == first


def test_a_record_under_a_free_lock_is_taken_over_and_logged(repo: Path, caplog) -> None:
    path = str(run_lock_path(str(repo), "alpha"))
    stale = _stale_record(path, 4242)

    with caplog.at_level(logging.WARNING, logger="sandbox_executor.flow.run_lock"):
        held = acquire_flow_run_lock(str(repo), "alpha", "run1")

    assert held is not None and held.stale == stale
    assert f"Taking over flow run lock {path} from pid 4242" in caplog.text
    _assert_recorded(path, "pid", os.getpid())


def test_a_dead_holder_whose_lock_a_fork_still_holds_is_taken_over(repo: Path, caplog) -> None:
    path = str(run_lock_path(str(repo), "alpha"))
    dead = _dead_pid()
    _stale_record(path, dead)
    descriptor = os.open(path, os.O_RDWR)
    fcntl.flock(descriptor, fcntl.LOCK_EX)
    inheritor = subprocess.Popen(["sleep", "30"], pass_fds=(descriptor,))
    os.close(descriptor)
    try:
        with caplog.at_level(logging.WARNING, logger="sandbox_executor.flow.run_lock"):
            held = acquire_flow_run_lock(str(repo), "alpha", "run1")
    finally:
        inheritor.kill()
        inheritor.wait()

    assert held is not None and held.stale is not None and held.stale.pid == dead
    assert f"from pid {dead}" in caplog.text
    assert "its pid is dead" in caplog.text
    _assert_recorded(path, "pid", os.getpid())


def test_a_live_pid_is_never_taken_over_even_by_a_record_check(repo: Path, lock_holder) -> None:
    holder = lock_holder(repo, "alpha")
    path = str(run_lock_path(str(repo), "alpha"))

    with pytest.raises(FlowRunLockHeld):
        acquire_flow_run_lock(str(repo), "alpha", "run2")

    _assert_recorded(path, "pid", holder.pid)


def test_a_holder_on_another_host_is_never_taken_over(repo: Path) -> None:
    path = str(run_lock_path(str(repo), "alpha"))
    remote = RunLockHolder(_dead_pid(), "elsewhere.invalid", "2026-01-01T00:00:00+00:00", "alpha", "/w", "r")
    Path(path).write_text(json.dumps(asdict(remote), sort_keys=True), encoding="utf-8")
    descriptor = os.open(path, os.O_RDWR)
    fcntl.flock(descriptor, fcntl.LOCK_EX)
    inheritor = subprocess.Popen(["sleep", "30"], pass_fds=(descriptor,))
    os.close(descriptor)
    try:
        with pytest.raises(FlowRunLockHeld, match=r"on elsewhere\.invalid"):
            acquire_flow_run_lock(str(repo), "alpha", "run1")
    finally:
        inheritor.kill()
        inheritor.wait()


def test_a_clean_release_removes_the_file_so_the_next_run_logs_no_takeover(repo: Path, caplog) -> None:
    held = acquire_flow_run_lock(str(repo), "alpha", "run1")
    assert held is not None
    release_flow_run_lock()

    assert not Path(held.path).exists()
    with caplog.at_level(logging.WARNING, logger="sandbox_executor.flow.run_lock"):
        again = acquire_flow_run_lock(str(repo), "alpha", "run2")
    assert again is not None and again.stale is None
    assert "Taking over" not in caplog.text


def test_a_holder_that_exits_releases_through_its_exit_hook(repo: Path, lock_holder, caplog) -> None:
    holder = lock_holder(repo, "alpha", mode="hold")
    assert holder.stdin is not None
    holder.stdin.close()
    assert holder.wait(timeout=10) == 0

    assert not Path(str(run_lock_path(str(repo), "alpha"))).exists()
    with caplog.at_level(logging.WARNING, logger="sandbox_executor.flow.run_lock"):
        assert acquire_flow_run_lock(str(repo), "alpha", "run2") is not None
    assert "Taking over" not in caplog.text


def test_outside_a_repository_the_run_is_not_locked(tmp_path: Path, caplog) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()

    with caplog.at_level(logging.WARNING, logger="sandbox_executor.flow.run_lock"):
        assert acquire_flow_run_lock(str(plain), "alpha", "run1") is None
    assert "the flow run lock of 'alpha' is not taken" in caplog.text


def test_hold_refuses_with_exit_1_naming_the_holder_and_the_lock_file(repo: Path, lock_holder) -> None:
    holder = lock_holder(repo, "alpha")

    with pytest.raises(FlowRunLockRefused) as refused:
        run_lock.hold_flow_run_lock(str(repo), "alpha")

    assert refused.value.exit_code == 1
    assert refused.value.message.startswith("Error: ")
    assert f"pid {holder.pid}" in refused.value.message
    assert str(run_lock_path(str(repo), "alpha")) in refused.value.message


def test_hold_starts_the_reaper_run_with_the_stale_run_id(repo: Path, monkeypatch) -> None:
    started: list[tuple[str, str, list[str]]] = []
    monkeypatch.setattr(
        process_reaper, "start_reaper_run", lambda slug, run_id, stale: started.append((slug, run_id, stale))
    )
    _stale_record(str(run_lock_path(str(repo), "alpha")), 4242, run_id="oldrun")

    assert run_lock.hold_flow_run_lock(str(repo), "alpha") is True

    ((slug, run_id, stale),) = started
    assert (slug, stale) == ("alpha", ["oldrun"])
    _assert_recorded(run_lock_path(str(repo), "alpha"), "run_id", run_id)


def test_hold_sweeps_stale_locks_after_starting_the_reaper(repo: Path, monkeypatch) -> None:
    events: list[str] = []
    monkeypatch.setattr(process_reaper, "start_reaper_run", lambda slug, run_id, stale: events.append("reaper"))
    monkeypatch.setattr(run_lock, "sweep_stale_flow_run_locks", lambda worktree: events.append("sweep") or 0)

    assert run_lock.hold_flow_run_lock(str(repo), "alpha") is True

    assert events == ["reaper", "sweep"]
    release_flow_run_lock()


def test_acquire_retries_when_the_path_is_unlinked_between_open_and_flock(repo: Path, monkeypatch) -> None:
    real_try_lock = run_lock._try_lock
    recreated = {"done": False}

    def try_lock_after_unlink(descriptor: int, path: str) -> bool:
        if not recreated["done"]:
            recreated["done"] = True
            os.unlink(path)
            os.close(os.open(path, os.O_RDWR | os.O_CREAT, 0o644))
        return real_try_lock(descriptor, path)

    monkeypatch.setattr(run_lock, "_try_lock", try_lock_after_unlink)

    held = acquire_flow_run_lock(str(repo), "alpha", "run1")

    assert held is not None and held.stale is None
    _assert_recorded(held.path, "pid", os.getpid())


def test_sweep_removes_a_free_lock_holding_a_dead_holder_record(repo: Path) -> None:
    path = str(run_lock_path(str(repo), "alpha"))
    _stale_record(path, _dead_pid())

    assert run_lock.sweep_stale_flow_run_locks(str(repo)) == 1
    assert not Path(path).exists()


def test_sweep_removes_a_dead_holder_whose_child_still_inherits_the_flock(repo: Path) -> None:
    path = str(run_lock_path(str(repo), "alpha"))
    dead = _dead_pid()
    _stale_record(path, dead)
    descriptor = os.open(path, os.O_RDONLY)
    fcntl.flock(descriptor, fcntl.LOCK_EX)
    inheritor = subprocess.Popen(["sleep", "30"], pass_fds=(descriptor,))
    os.close(descriptor)
    try:
        assert run_lock.sweep_stale_flow_run_locks(str(repo)) == 1
    finally:
        inheritor.kill()
        inheritor.wait()

    assert not Path(path).exists()


def test_sweep_preserves_a_lock_recorded_to_another_host(repo: Path) -> None:
    path = str(run_lock_path(str(repo), "alpha"))
    remote = RunLockHolder(_dead_pid(), "elsewhere.invalid", "2026-01-01T00:00:00+00:00", "alpha", "/w", "r")
    Path(path).write_text(json.dumps(asdict(remote), sort_keys=True), encoding="utf-8")

    assert run_lock.sweep_stale_flow_run_locks(str(repo)) == 0
    _assert_recorded(path, "host", "elsewhere.invalid")


def test_sweep_preserves_an_unparsable_non_empty_record(repo: Path) -> None:
    path = str(run_lock_path(str(repo), "alpha"))
    Path(path).write_text("not json", encoding="utf-8")

    assert run_lock.sweep_stale_flow_run_locks(str(repo)) == 0
    assert Path(path).read_text(encoding="utf-8") == "not json"


def test_sweep_removes_an_empty_lock_file_older_than_the_grace_window(repo: Path) -> None:
    path = str(run_lock_path(str(repo), "alpha"))
    Path(path).touch()
    old = time.time() - 60
    os.utime(path, (old, old))

    assert run_lock.sweep_stale_flow_run_locks(str(repo)) == 1
    assert not Path(path).exists()


def test_sweep_survives_a_concurrent_release_unlinking_during_the_grace_check(repo: Path, monkeypatch) -> None:
    path = str(run_lock_path(str(repo), "alpha"))
    Path(path).touch()
    old = time.time() - 60
    os.utime(path, (old, old))
    real_read_text = run_lock._read_text

    def read_text_then_unlink(descriptor: int) -> str:
        real_read_text(descriptor)
        os.unlink(path)
        return ""

    monkeypatch.setattr(run_lock, "_read_text", read_text_then_unlink)

    assert run_lock.sweep_stale_flow_run_locks(str(repo)) == 0
    assert not Path(path).exists()


def test_sweep_preserves_a_fresh_empty_lock_file(repo: Path) -> None:
    path = str(run_lock_path(str(repo), "alpha"))
    Path(path).touch()

    assert run_lock.sweep_stale_flow_run_locks(str(repo)) == 0
    assert Path(path).exists()


def test_sweep_preserves_a_lock_a_live_holder_still_holds(repo: Path, lock_holder) -> None:
    holder = lock_holder(repo, "alpha")
    path = str(run_lock_path(str(repo), "alpha"))

    assert run_lock.sweep_stale_flow_run_locks(str(repo)) == 0
    _assert_recorded(path, "pid", holder.pid)


def test_sweep_preserves_a_lock_this_process_already_holds(repo: Path) -> None:
    held = acquire_flow_run_lock(str(repo), "alpha", "run1")
    assert held is not None

    assert run_lock.sweep_stale_flow_run_locks(str(repo)) == 0
    _assert_recorded(held.path, "pid", os.getpid())
    release_flow_run_lock()


def test_sweep_never_unlinks_a_live_lock_recreated_between_its_open_and_flock(repo: Path, monkeypatch) -> None:
    path = str(run_lock_path(str(repo), "alpha"))
    _stale_record(path, _dead_pid())
    real_read_text = run_lock._read_text
    recreated = {"done": False}

    def read_text_after_recreation(descriptor: int) -> str:
        if not recreated["done"]:
            recreated["done"] = True
            os.unlink(path)
            live = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
            os.write(
                live,
                json.dumps(asdict(RunLockHolder.current("alpha", str(repo), "live1")), sort_keys=True).encode("utf-8"),
            )
            os.close(live)
        return real_read_text(descriptor)

    monkeypatch.setattr(run_lock, "_read_text", read_text_after_recreation)

    assert run_lock.sweep_stale_flow_run_locks(str(repo)) == 0
    _assert_recorded(path, "run_id", "live1")


def test_sweep_outside_a_repository_removes_nothing(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()

    assert run_lock.sweep_stale_flow_run_locks(str(plain)) == 0
