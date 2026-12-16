from __future__ import annotations

import contextlib
import json
import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from sandbox_executor import turn_process_table
from sandbox_executor.flow import process_reaper, run_lock
from sandbox_executor.flow.process_reaper import ReapSeams
from sandbox_executor.launcher import run_tracking

from tests.flow.conftest import child_python_env, wait_for_line
from tests.flow.helpers import _git

_FAKE_DOCKER = """#!/bin/sh
echo "$*" >> "$FAKE_DOCKER_LOG"
case "$1" in
  run) exec sleep 300 ;;
  ps) echo c0ffee ;;
esac
exit 0
"""

_RUN_LOCK_HOLDER_WITH_TRACKED_AND_UNTRACKED_CHILDREN = """
import json, os, subprocess, sys, threading, time
from pathlib import Path
from sandbox_executor.flow import run_lock
from sandbox_executor.launcher import run_tracking
run_lock.hold_flow_run_lock(sys.argv[1], "alpha")
cmd = ["docker", "run", *run_tracking.container_identity_args("executor"), "img"]
# why: the docker thread is non-daemon in the signal cases, so interpreter shutdown would wait for it
threading.Thread(target=run_tracking.run_tracked, args=(cmd,), daemon=sys.argv[2] == "exit").start()
sleeper = subprocess.Popen(["sleep", "300"])
log_path = Path(os.environ["FAKE_DOCKER_LOG"])
deadline = time.monotonic() + 30
# why: wait for the fake docker run log so halt never beats /bin/sh logging its run command under CPU load
while time.monotonic() < deadline:
    run = run_tracking.active_run()
    if run and run.clients and log_path.exists() and "run --name " in log_path.read_text(encoding="utf-8"):
        break
    time.sleep(0.02)
else:
    raise RuntimeError("timed out waiting for tracked fake docker client to log run command")
run = run_tracking.active_run()
print(json.dumps({"client": next(iter(run.clients)), "sleep": sleeper.pid, "run_id": run.run_id}), flush=True)
sys.stdin.readline()
sys.exit(1)
"""


def _pid_is_gone_or_zombie(pid: int) -> bool:
    # why: a zombie counts as gone; it is an orphan whose reaper has not collected it yet
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as handle:
            return handle.read().rsplit(")", 1)[1].split()[0] == "Z"
    except FileNotFoundError:
        return True
    except OSError:
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def _wait_gone(pids: list[int], timeout: float = 30.0) -> list[int]:
    deadline = time.monotonic() + timeout
    alive = list(pids)
    while alive and time.monotonic() < deadline:
        alive = [pid for pid in alive if not _pid_is_gone_or_zombie(pid)]
        time.sleep(0.05)
    return alive


@pytest.fixture
def fake_docker_logging_argv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(_FAKE_DOCKER, encoding="utf-8")
    docker.chmod(0o755)
    log = tmp_path / "docker.log"
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_DOCKER_LOG", str(log))
    return log


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    return path


def _force_kill_pids(pids: list[int | object]) -> None:
    for pid in pids:
        if isinstance(pid, int) and not _pid_is_gone_or_zombie(pid):
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


def _read_available_stderr(proc: subprocess.Popen[str], timeout: float = 0.2) -> str:
    if proc.stderr is None:
        return ""
    fd = proc.stderr.fileno()
    chunks: list[bytes] = []
    deadline = time.monotonic() + timeout
    while True:
        remaining = max(0.0, deadline - time.monotonic())
        ready, _, _ = select.select([fd], [], [], remaining)
        if not ready:
            break
        chunk = os.read(fd, 4096)
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks).decode("utf-8", errors="replace")


def _run_victim(repo: Path, mode: str, halt) -> tuple[int, dict[str, object]]:
    victim = subprocess.Popen(
        [sys.executable, "-c", _RUN_LOCK_HOLDER_WITH_TRACKED_AND_UNTRACKED_CHILDREN, str(repo), mode],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=child_python_env(),
    )
    pids: dict[str, object] = {}
    failed = True
    try:
        line = wait_for_line(victim, timeout=30.0)
        if not line:
            stderr = _read_available_stderr(victim)
            raise AssertionError(f"victim exited early without readiness line: {stderr}")
        pids = json.loads(line)
        halt(victim)
        code = victim.wait(timeout=60)
        failed = False
        return code, pids
    except Exception as exc:
        _force_kill_pids([victim.pid, pids.get("client"), pids.get("sleep")])
        with contextlib.suppress(subprocess.TimeoutExpired):
            victim.wait(timeout=10)
        stderr = _read_available_stderr(victim)
        if stderr and stderr not in str(exc):
            raise AssertionError(f"{exc}\nvictim stderr:\n{stderr}") from exc
        raise
    finally:
        if failed:
            _force_kill_pids([victim.pid, pids.get("client"), pids.get("sleep")])
            with contextlib.suppress(subprocess.TimeoutExpired):
                victim.wait(timeout=10)


def _send(signum: int):
    return lambda victim: victim.send_signal(signum)


def _finish(victim: subprocess.Popen[str]) -> None:
    assert victim.stdin is not None
    victim.stdin.write("halt\n")
    victim.stdin.flush()


@pytest.mark.parametrize(
    ("mode", "halt", "codes"),
    [
        ("signal", _send(signal.SIGTERM), {143}),
        ("signal", _send(signal.SIGINT), {-signal.SIGINT, 130}),
        ("exit", _finish, {1}),
    ],
    ids=["sigterm", "sigint", "halt"],
)
def test_a_halted_run_leaves_no_child_and_stops_its_container(
    repo, fake_docker_logging_argv, mode, halt, codes
) -> None:
    code, pids = _run_victim(repo, mode, halt)
    child_pids = [int(pids["client"]), int(pids["sleep"])]
    try:
        assert code in codes
        assert _wait_gone(child_pids) == []
        log = fake_docker_logging_argv.read_text(encoding="utf-8").splitlines()
        name = f"holon-alpha-executor-{pids['run_id']}-1"
        assert f"run --name {name} --label holon.flow.run={pids['run_id']} img" in log
        assert f"stop --time 10 {name}" in log
        assert f"ps -aq --filter label=holon.flow.run={pids['run_id']}" in log
        assert "rm -f c0ffee" in log
        assert not Path(str(run_lock.run_lock_path(str(repo), "alpha"))).exists()
    finally:
        _force_kill_pids(child_pids)


def test_without_an_active_run_launches_are_plain_and_reaping_calls_nothing() -> None:
    calls: list[list[str]] = []

    assert run_tracking.container_identity_args("executor") == []
    process_reaper.reap_flow_run(ReapSeams(docker=lambda args: calls.append(args), process_table=dict))

    assert calls == []


def test_run_tracked_returns_the_exit_code_and_forgets_a_container_that_exited() -> None:
    run_tracking.start_run("alpha", "run1")
    name = run_tracking.container_identity_args("executor")[1]

    assert run_tracking.run_tracked(["sh", "-c", "exit 3", "--name", name]) == 3

    run = run_tracking.active_run()
    assert run is not None and run.container_names == [] and run.clients == {}


def test_container_names_follow_the_docker_grammar_and_stay_short() -> None:
    run_tracking.start_run("a/very long slug!" * 6, "abc123")

    args = run_tracking.container_identity_args("conflict resolver")

    name = args[1]
    assert len(name) <= run_tracking.MAX_CONTAINER_NAME_LENGTH
    assert name.endswith("-conflict-resolver-abc123-1")
    assert all(ch.isalnum() or ch in "_.-" for ch in name)
    assert args[2:] == ["--label", "holon.flow.run=abc123"]


def test_reaping_never_signals_the_flow_process_its_group_or_init() -> None:
    owner = os.getpid()
    owner_group = os.getpgid(owner)
    run_tracking.start_run("alpha", "run1")
    run = run_tracking.active_run()
    assert run is not None
    run.clients.update({owner_group: True, 1: True, owner: False, 0: False, 999_991: True})
    table = {
        owner: (owner_group, owner_group, 0.0, 0.0),
        999_992: (owner, owner_group, 0.0, 0.0),
        999_993: (999_992, owner_group, 0.0, 0.0),
        999_994: (1, 1, 0.0, 0.0),
    }
    signals: list[tuple[str, int, int]] = []
    seams = ReapSeams(
        docker=lambda args: None,
        kill=lambda pid, sig: signals.append(("kill", pid, sig)),
        killpg=lambda pid, sig: signals.append(("killpg", pid, sig)),
        process_table=lambda: table,
        grace_seconds=0.0,
    )

    process_reaper.reap_flow_run(seams)

    targets = {(how, pid) for how, pid, _sig in signals}
    assert targets == {("killpg", 999_991), ("kill", 999_992), ("kill", 999_993)}
    assert {sig for _how, _pid, sig in signals} <= {signal.SIGTERM, signal.SIGKILL}


def _reap_exited_group_leader(table_extra: dict, grace_seconds: float) -> tuple[list[tuple[str, int, int]], float]:
    owner = os.getpid()
    owner_group = os.getpgid(owner)
    run_tracking.start_run("alpha", "run1")
    run = run_tracking.active_run()
    assert run is not None
    run.clients[999_981] = True
    table = {owner: (owner_group, owner_group, 0.0, 0.0), 999_981: (1, 999_981, 0.0, 0.0), **table_extra}
    signals: list[tuple[str, int, int]] = []
    seams = ReapSeams(
        docker=lambda args: None,
        kill=lambda pid, sig: signals.append(("kill", pid, sig)),
        killpg=lambda pid, sig: signals.append(("killpg", pid, sig)),
        process_table=lambda: table,
        grace_seconds=grace_seconds,
        zombie=lambda pid: pid == 999_981,
    )
    started = time.monotonic()
    process_reaper.reap_flow_run(seams)
    return signals, time.monotonic() - started


def test_reaping_does_not_wait_out_the_grace_for_an_exited_group_leader() -> None:
    signals, elapsed = _reap_exited_group_leader({}, grace_seconds=30.0)

    assert elapsed < 2.0
    assert ("killpg", 999_981, signal.SIGTERM) in signals
    assert all(sig != signal.SIGKILL for _how, _pid, sig in signals)


def test_reaping_still_kills_a_live_member_of_an_exited_leaders_group() -> None:
    signals, _elapsed = _reap_exited_group_leader({999_982: (1, 999_981, 0.0, 0.0)}, grace_seconds=0.2)

    assert ("killpg", 999_981, signal.SIGKILL) in signals


def test_reaping_returns_promptly_for_a_real_unreaped_group_leader() -> None:
    run_tracking.start_run("alpha", "run1")
    run = run_tracking.active_run()
    assert run is not None
    sleeper = subprocess.Popen(["sleep", "300"], process_group=0)
    try:
        run.clients[sleeper.pid] = True

        # why: the real table also lists unrelated children of this worker, which the descendant sweep would signal.
        def sleeper_group_table():
            table = turn_process_table.process_table() or {}
            return {pid: row for pid, row in table.items() if row[1] == sleeper.pid}

        started = time.monotonic()
        process_reaper.reap_flow_run(
            ReapSeams(docker=lambda args: None, process_table=sleeper_group_table, grace_seconds=30.0)
        )

        assert time.monotonic() - started < 5.0
        assert sleeper.wait(timeout=10) == -signal.SIGTERM
    finally:
        sleeper.kill()
        sleeper.wait()
        run_tracking.end_run()


def test_start_sweeps_the_containers_of_a_dead_holder_by_its_run_label() -> None:
    calls: list[list[str]] = []

    def docker(args: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(["docker", *args], 0, "dead1\n" if args[0] == "ps" else "", "")

    process_reaper.start_reaper_run("alpha", "run1", ["oldrun"], ReapSeams(docker=docker))

    assert calls == [["ps", "-aq", "--filter", "label=holon.flow.run=oldrun"], ["rm", "-f", "dead1"]]
    assert signal.getsignal(signal.SIGTERM) is process_reaper._on_signal
    process_reaper.reset_reaper()
    assert signal.getsignal(signal.SIGTERM) is not process_reaper._on_signal


_FAKE_BOUNDED_DOCKER = """#!/bin/sh
echo "$*" >> "$FAKE_DOCKER_LOG"
case "$1" in
  run)
    if [ -n "${FAKE_DOCKER_PID_FILE:-}" ]; then
      echo "$$" > "$FAKE_DOCKER_PID_FILE"
    fi
    if [ "${FAKE_DOCKER_RUN_MODE:-hang}" = "delay" ]; then
      sleep "${FAKE_DOCKER_DELAY_SECONDS:-0.15}"
      exit "${FAKE_DOCKER_RUN_EXIT:-0}"
    fi
    exec sleep 300
    ;;
  inspect)
    printf '%s\\n' "${FAKE_DOCKER_INSPECT_OUTPUT:-false|dead|0}"
    exit 0
    ;;
  rm)
    if [ -n "${FAKE_DOCKER_RM_FAIL_ONCE_FILE:-}" ] && [ -f "$FAKE_DOCKER_RM_FAIL_ONCE_FILE" ]; then
      rm -f "$FAKE_DOCKER_RM_FAIL_ONCE_FILE"
      exit 1
    fi
    exit 0
    ;;
  ps)
    exit 0
    ;;
esac
exit 0
"""


def _install_fake_bounded_docker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    inspect_output: str,
    delay_seconds: str | None = None,
) -> tuple[Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    docker = bin_dir / "docker"
    docker.write_text(_FAKE_BOUNDED_DOCKER, encoding="utf-8")
    docker.chmod(0o755)
    log = tmp_path / "docker.log"
    pid_file = tmp_path / "client.pid"
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_DOCKER_LOG", str(log))
    monkeypatch.setenv("FAKE_DOCKER_PID_FILE", str(pid_file))
    monkeypatch.setenv("FAKE_DOCKER_INSPECT_OUTPUT", inspect_output)
    monkeypatch.setenv("FAKE_DOCKER_RUN_MODE", "delay" if delay_seconds is not None else "hang")
    if delay_seconds is not None:
        monkeypatch.setenv("FAKE_DOCKER_DELAY_SECONDS", delay_seconds)
    return log, pid_file


def _wait_until(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


@pytest.mark.parametrize(
    ("status", "exit_code"),
    [
        ("dead", 0),
        ("removing", 7),
        ("exited", 2),
    ],
)
def test_run_tracked_detaches_hung_client_after_dead_or_removing_exit_and_hands_off_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    exit_code: int,
) -> None:
    log, pid_file = _install_fake_bounded_docker(
        tmp_path,
        monkeypatch,
        inspect_output=f"false|{status}|{exit_code}",
    )
    monkeypatch.setattr(run_tracking, "DOCKER_POLL_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(run_tracking, "REMOVAL_GRACE_SECONDS", 0.2)
    process_reaper.start_reaper_run("alpha", f"bounded-{status}")
    client_pids: list[int | object] = []
    try:
        identity_args = run_tracking.container_identity_args("executor")
        name = identity_args[1]
        started = time.monotonic()
        code = run_tracking.run_tracked(["docker", "run", "--rm", *identity_args, "img"])
        elapsed = time.monotonic() - started
        assert elapsed < 5.0
        assert code == exit_code
        client_pid = int(pid_file.read_text(encoding="utf-8").strip())
        client_pids.append(client_pid)
        assert _wait_gone([client_pid], timeout=5.0) == []
        run = run_tracking.active_run()
        assert run is not None
        assert _wait_until(
            lambda: (
                log.exists()
                and f"rm -f {name}" in log.read_text(encoding="utf-8").splitlines()
                and run.pending_removal_containers == []
            ),
            timeout=5.0,
        )
        assert run.container_names == []
    finally:
        process_reaper.reset_reaper()
        _force_kill_pids(client_pids)


def test_reap_flow_run_sweeps_pending_removal_container_when_out_of_band_rm_failed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log, pid_file = _install_fake_bounded_docker(
        tmp_path,
        monkeypatch,
        inspect_output="false|dead|0",
    )
    fail_once = tmp_path / "rm_fail_once"
    fail_once.write_text("1", encoding="utf-8")
    monkeypatch.setenv("FAKE_DOCKER_RM_FAIL_ONCE_FILE", str(fail_once))
    monkeypatch.setattr(run_tracking, "DOCKER_POLL_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(run_tracking, "REMOVAL_GRACE_SECONDS", 0.2)
    process_reaper.start_reaper_run("alpha", "bounded-sweep")
    client_pids: list[int | object] = []
    try:
        identity_args = run_tracking.container_identity_args("executor")
        name = identity_args[1]
        code = run_tracking.run_tracked(["docker", "run", "--rm", *identity_args, "img"])
        assert code == 0
        client_pids.append(int(pid_file.read_text(encoding="utf-8").strip()))
        assert _wait_until(lambda: not fail_once.exists(), timeout=5.0)
        run = run_tracking.active_run()
        assert run is not None
        assert name in run.pending_removal_containers
        process_reaper.reap_flow_run()
        assert run.pending_removal_containers == []
        assert log.read_text(encoding="utf-8").splitlines().count(f"rm -f {name}") >= 2
    finally:
        process_reaper.reset_reaper()
        _force_kill_pids(client_pids)


def test_run_tracked_waits_for_delayed_removal_within_grace_window_without_detaching(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log, _pid_file = _install_fake_bounded_docker(
        tmp_path,
        monkeypatch,
        inspect_output="false|removing|0",
        delay_seconds="0.15",
    )
    monkeypatch.setattr(run_tracking, "DOCKER_POLL_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(run_tracking, "REMOVAL_GRACE_SECONDS", 1.0)
    process_reaper.start_reaper_run("alpha", "bounded-delay")
    try:
        identity_args = run_tracking.container_identity_args("executor")
        name = identity_args[1]
        started = time.monotonic()
        code = run_tracking.run_tracked(["docker", "run", "--rm", *identity_args, "img"])
        elapsed = time.monotonic() - started
        assert code == 0
        assert elapsed < 5.0
        run = run_tracking.active_run()
        assert run is not None
        assert run.container_names == []
        assert run.pending_removal_containers == []
        assert f"rm -f {name}" not in log.read_text(encoding="utf-8").splitlines()
    finally:
        process_reaper.reset_reaper()


def test_run_tracked_does_not_disturb_still_running_container(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log, _pid_file = _install_fake_bounded_docker(
        tmp_path,
        monkeypatch,
        inspect_output="true|running|0",
        delay_seconds="0.25",
    )
    monkeypatch.setattr(run_tracking, "DOCKER_POLL_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(run_tracking, "REMOVAL_GRACE_SECONDS", 0.1)
    process_reaper.start_reaper_run("alpha", "bounded-running")
    try:
        identity_args = run_tracking.container_identity_args("executor")
        name = identity_args[1]
        started = time.monotonic()
        code = run_tracking.run_tracked(["docker", "run", "--rm", *identity_args, "img"])
        elapsed = time.monotonic() - started
        assert code == 0
        assert 0.2 <= elapsed < 5.0
        run = run_tracking.active_run()
        assert run is not None
        assert run.container_names == []
        assert run.pending_removal_containers == []
        lines = log.read_text(encoding="utf-8").splitlines()
        assert any(line.startswith("inspect ") for line in lines)
        assert f"rm -f {name}" not in lines
    finally:
        process_reaper.reset_reaper()


_HOLD_LOCK_THEN_SLEEP = """
import sys, time
from sandbox_executor.flow import run_lock
run_lock.hold_flow_run_lock(sys.argv[1], sys.argv[2])
time.sleep(300)
"""


def _spawn_lock_holder(repo: Path, slug: str) -> subprocess.Popen[str]:
    return subprocess.Popen([sys.executable, "-c", _HOLD_LOCK_THEN_SLEEP, str(repo), slug], env=child_python_env())


def _kill_and_confirm(holder: subprocess.Popen[str], lock_file: Path) -> None:
    assert _wait_until(lambda: lock_file.exists() and lock_file.stat().st_size > 0)
    os.kill(holder.pid, signal.SIGKILL)
    holder.wait(timeout=10)
    assert lock_file.exists()


def test_a_sigkilled_run_leaves_its_lock_file_for_a_sweep_to_remove(repo: Path) -> None:
    holder = _spawn_lock_holder(repo, "alpha")
    lock_file = Path(str(run_lock.run_lock_path(str(repo), "alpha")))
    try:
        _kill_and_confirm(holder, lock_file)

        assert run_lock.sweep_stale_flow_run_locks(str(repo)) == 1
        assert not lock_file.exists()
    finally:
        _force_kill_pids([holder.pid])
        holder.wait(timeout=10)


def test_hold_flow_run_lock_sweeps_the_lock_file_of_a_sigkilled_run(repo: Path) -> None:
    holder = _spawn_lock_holder(repo, "alpha")
    lock_file = Path(str(run_lock.run_lock_path(str(repo), "alpha")))
    try:
        _kill_and_confirm(holder, lock_file)

        assert run_lock.hold_flow_run_lock(str(repo), "beta") is True
        assert not lock_file.exists()
        release_path = run_lock.run_lock_path(str(repo), "beta")
        run_lock.release_flow_run_lock(release_path)
    finally:
        _force_kill_pids([holder.pid])
        holder.wait(timeout=10)
        process_reaper.reset_reaper()
