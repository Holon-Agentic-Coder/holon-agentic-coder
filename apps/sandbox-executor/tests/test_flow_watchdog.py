from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import socket
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.cli import build_parser
from sandbox_executor.cli.commands import flow_watchdog as flow_watchdog_command
from sandbox_executor.flow.checkpoint import FlowCheckpoint
from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.flow.context import FlowContext, FlowStage
from sandbox_executor.flow.run_lock import RUN_LOCK_PREFIX
from sandbox_executor.flow.run_lock_record import RunLockHolder
from sandbox_executor.flow_watchdog import (
    ALL_STAGES,
    RESUME_CAP_FAILURE_CLASS,
    WATCHDOG_STATE_NAME,
    FlowState,
    ResumeRecord,
    WatchdogDeps,
    common_git_dir,
    format_finding_line,
    resume_command,
    save_state,
    scan_once,
    spawn_detached,
)

from tests.worktree_fixtures import init_feature_worktree

HOST = socket.gethostname()
FIXED_NOW = datetime(2026, 12, 4, 6, 7, 8, tzinfo=UTC)
FAKE_PID = 424242
SLUG = "hac-sample-flow"
BYPASS_FLAGS = ("--skip-review", "--allow-overlap", "--skip-preflight", "--agent", "--model")


@dataclass
class FakeSpawner:
    calls: list[tuple[list[str], str, str]] = field(default_factory=list)

    def __call__(self, argv: list[str], cwd: str, log_path: str) -> int:
        self.calls.append((argv, cwd, log_path))
        return FAKE_PID


@pytest.fixture
def common_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "common"
    directory.mkdir()
    return directory


@pytest.fixture
def worktree(tmp_path: Path) -> Path:
    directory = tmp_path / "worktree"
    directory.mkdir()
    return directory


def fake_deps(common_dir: Path, spawner: FakeSpawner, alive_pids: frozenset[int] = frozenset()) -> WatchdogDeps:
    return WatchdogDeps(
        spawn=spawner,
        now=lambda: FIXED_NOW,
        lock_dir=lambda: str(common_dir),
        pid_alive=lambda pid: pid in alive_pids,
    )


def exited_pid() -> int:
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


def lock_file(common_dir: Path, slug: str = SLUG) -> Path:
    return common_dir / f"{RUN_LOCK_PREFIX}{slug}.lock"


def write_lock_record(common_dir: Path, worktree: Path, pid: int, host: str = HOST) -> Path:
    holder = RunLockHolder(pid, host, "2026-12-04T05:00:00+00:00", SLUG, str(worktree), "run123")
    path = lock_file(common_dir)
    path.write_text(json.dumps(asdict(holder), sort_keys=True), encoding="utf-8")
    return path


def write_checkpoint(worktree: Path, current_stage: FlowStage, completed: list[str]) -> Path:
    path = Path(get_default_checkpoint_path(str(worktree), SLUG))
    path.parent.mkdir(parents=True, exist_ok=True)
    context = FlowContext(target_worktree=str(worktree))
    FlowCheckpoint(SLUG, current_stage, completed, context=context).save(path)
    return path


def lock_snapshot(path: Path) -> tuple[bytes, int]:
    return path.read_bytes(), path.stat().st_mtime_ns


def command_args(**overrides: object) -> argparse.Namespace:
    values: dict[str, object] = {"target_worktree": ".", "dry_run": False, "interval": None, "max_resumes": 3}
    values.update(overrides)
    return argparse.Namespace(**values)


def single_state(scan_dir: Path, deps: WatchdogDeps, dry_run: bool = False) -> FlowState:
    result = scan_once(str(scan_dir), deps, 3, dry_run)
    assert len(result.findings) == 1
    return result.findings[0].state


def test_orphaned_flow_is_resumed_once_with_log_beside_checkpoint(common_dir, worktree, capsys):
    spawner = FakeSpawner()
    write_lock_record(common_dir, worktree, exited_pid())
    checkpoint = write_checkpoint(worktree, FlowStage.EXECUTE, ["intent", "plan"])

    exit_code = flow_watchdog_command.run(command_args(), fake_deps(common_dir, spawner))

    log_path = str(checkpoint.parent / f"flow-watchdog-{SLUG}.log")
    expected_argv = [
        sys.executable,
        "-m",
        "sandbox_executor.cli",
        "flow",
        "--checkpoint",
        str(checkpoint),
        "--target-worktree",
        str(worktree),
    ]
    assert exit_code == 0
    assert spawner.calls == [(expected_argv, str(worktree), log_path)]
    (line,) = capsys.readouterr().out.splitlines()
    assert f"resumed slug={SLUG}" in line
    assert f"checkpoint={checkpoint}" in line
    assert f"log={log_path}" in line
    state = json.loads((common_dir / WATCHDOG_STATE_NAME).read_text(encoding="utf-8"))
    assert state[SLUG] == {
        "attempts": 1,
        "completed_stages": ["intent", "plan"],
        "last_pid": FAKE_PID,
        "last_resumed_at": "2026-12-04T06:07:08Z",
    }


def test_lock_under_common_git_dir_pairs_with_linked_worktree_checkpoint(tmp_path):
    spawner = FakeSpawner()
    repo = init_feature_worktree(tmp_path / "repo")
    subprocess.run(["git", "-C", repo, "commit", "-q", "--allow-empty", "-m", "base"], check=True)
    linked = tmp_path / "linked"
    subprocess.run(["git", "-C", repo, "worktree", "add", "-q", "-b", "flow", str(linked)], check=True)
    directory = common_git_dir(str(linked))
    assert directory == os.path.realpath(os.path.join(repo, ".git"))
    write_lock_record(Path(directory), linked, exited_pid())
    checkpoint = write_checkpoint(linked, FlowStage.PLAN, ["intent"])

    result = scan_once(directory, fake_deps(Path(directory), spawner), 3, False)

    assert [finding.state for finding in result.findings] == [FlowState.RESUMED]
    assert spawner.calls[0][0][-3:] == [str(checkpoint), "--target-worktree", str(linked)]


def test_live_holder_is_left_alone(common_dir, worktree):
    spawner = FakeSpawner()
    write_checkpoint(worktree, FlowStage.EXECUTE, ["intent", "plan"])
    path = write_lock_record(common_dir, worktree, os.getpid())
    descriptor = os.open(path, os.O_RDWR)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        before = lock_snapshot(path)
        assert single_state(common_dir, fake_deps(common_dir, spawner)) is FlowState.LIVE
        assert lock_snapshot(path) == before
    finally:
        os.close(descriptor)
    assert spawner.calls == []

    write_lock_record(common_dir, worktree, exited_pid())
    assert single_state(common_dir, fake_deps(common_dir, spawner), dry_run=True) is FlowState.ORPHANED


def test_empty_lock_is_finished(common_dir):
    spawner = FakeSpawner()
    lock_file(common_dir).write_bytes(b"")
    assert single_state(common_dir, fake_deps(common_dir, spawner)) is FlowState.FINISHED
    assert spawner.calls == []


@pytest.mark.parametrize(
    ("record", "reason"),
    [
        pytest.param("remote", "remote host build-box.example", id="remote-host"),
        pytest.param("{not json", "unparsable record", id="unparsable"),
        pytest.param("no-checkpoint", "no checkpoint", id="missing-checkpoint"),
    ],
)
def test_unknown_flows_are_reported_and_never_touched(common_dir, worktree, record, reason):
    spawner = FakeSpawner()
    if record == "remote":
        path = write_lock_record(common_dir, worktree, exited_pid(), host="build-box.example")
    elif record == "no-checkpoint":
        path = write_lock_record(common_dir, worktree, exited_pid())
    else:
        path = lock_file(common_dir)
        path.write_text(record, encoding="utf-8")
    if record != "no-checkpoint":
        write_checkpoint(worktree, FlowStage.EXECUTE, ["intent", "plan"])
    before = lock_snapshot(path)

    result = scan_once(str(common_dir), fake_deps(common_dir, spawner), 3, False)

    (finding,) = result.findings
    assert (finding.state, finding.reason) == (FlowState.UNKNOWN, reason)
    assert spawner.calls == []
    assert lock_snapshot(path) == before


@pytest.mark.parametrize(
    ("current_stage", "completed"),
    [
        pytest.param(FlowStage.COMPLETED, ["intent", "plan"], id="current-stage-completed"),
        pytest.param(FlowStage.CALIBRATE, sorted(ALL_STAGES), id="all-five-stages-completed"),
    ],
)
def test_completed_checkpoint_is_not_resumed(common_dir, worktree, current_stage, completed):
    spawner = FakeSpawner()
    path = write_lock_record(common_dir, worktree, exited_pid())
    write_checkpoint(worktree, current_stage, completed)
    before = lock_snapshot(path)

    assert single_state(common_dir, fake_deps(common_dir, spawner)) is FlowState.COMPLETED
    assert spawner.calls == []
    assert lock_snapshot(path) == before


def test_resume_cap_prints_diagnostic_and_exits_non_zero(common_dir, worktree, capsys):
    spawner = FakeSpawner()
    path = write_lock_record(common_dir, worktree, exited_pid())
    checkpoint = write_checkpoint(worktree, FlowStage.EXECUTE, ["intent", "plan"])
    save_state(str(common_dir), {SLUG: ResumeRecord(3, ("intent", "plan"), None, "2026-12-04T05:30:00Z")})
    before = lock_snapshot(path)

    exit_code = flow_watchdog_command.run(command_args(), fake_deps(common_dir, spawner))

    assert exit_code == 1
    assert spawner.calls == []
    assert lock_snapshot(path) == before
    lines = capsys.readouterr().out.splitlines()
    assert f"capped slug={SLUG}" in lines[0]
    (diagnostic,) = [json.loads(line) for line in lines if line.startswith("{")]
    assert diagnostic["failure_class"] == RESUME_CAP_FAILURE_CLASS
    assert diagnostic["slug"] == SLUG
    assert diagnostic["checkpoint"] == str(checkpoint)
    assert diagnostic["completed_stages"] == ["intent", "plan"]
    assert diagnostic["attempts"] == 3
    assert diagnostic["resume_command"].endswith(f"flow --checkpoint {checkpoint} --target-worktree {worktree}")


def test_attempts_reset_when_completed_stages_advance(common_dir, worktree):
    spawner = FakeSpawner()
    write_lock_record(common_dir, worktree, exited_pid())
    write_checkpoint(worktree, FlowStage.REVIEW, ["intent", "plan", "execute"])
    save_state(str(common_dir), {SLUG: ResumeRecord(3, ("intent", "plan"), None, "2026-12-04T05:30:00Z")})

    assert single_state(common_dir, fake_deps(common_dir, spawner)) is FlowState.RESUMED

    assert len(spawner.calls) == 1
    state = json.loads((common_dir / WATCHDOG_STATE_NAME).read_text(encoding="utf-8"))
    assert state[SLUG]["attempts"] == 1
    assert state[SLUG]["completed_stages"] == ["intent", "plan", "execute"]


def test_recent_resume_still_running_is_not_respawned(common_dir, worktree):
    spawner = FakeSpawner()
    write_lock_record(common_dir, worktree, exited_pid())
    write_checkpoint(worktree, FlowStage.EXECUTE, ["intent", "plan"])
    save_state(str(common_dir), {SLUG: ResumeRecord(1, ("intent", "plan"), FAKE_PID, "2026-12-04T06:00:00Z")})

    deps = fake_deps(common_dir, spawner, alive_pids=frozenset({FAKE_PID}))
    assert single_state(common_dir, deps) is FlowState.RESUMING
    assert spawner.calls == []


def test_unreleased_record_under_free_lock_is_orphaned_even_if_pid_alive(common_dir, worktree):
    spawner = FakeSpawner()
    path = write_lock_record(common_dir, worktree, os.getpid())
    write_checkpoint(worktree, FlowStage.EXECUTE, ["intent", "plan"])
    before = lock_snapshot(path)

    assert single_state(common_dir, fake_deps(common_dir, spawner)) is FlowState.RESUMED
    assert len(spawner.calls) == 1
    assert lock_snapshot(path) == before


def test_resume_pid_past_grace_window_is_not_trusted(common_dir, worktree):
    spawner = FakeSpawner()
    write_lock_record(common_dir, worktree, exited_pid())
    write_checkpoint(worktree, FlowStage.EXECUTE, ["intent", "plan"])
    deps = fake_deps(common_dir, spawner, alive_pids=frozenset({FAKE_PID}))
    save_state(str(common_dir), {SLUG: ResumeRecord(1, ("intent", "plan"), FAKE_PID, "2026-12-04T05:30:00Z")})

    assert single_state(common_dir, deps) is FlowState.RESUMED

    save_state(str(common_dir), {SLUG: ResumeRecord(3, ("intent", "plan"), FAKE_PID, "2026-12-04T05:30:00Z")})
    result = scan_once(str(common_dir), deps, 3, False)
    assert result.findings[0].state is FlowState.CAPPED
    assert [d["failure_class"] for d in result.diagnostics] == [RESUME_CAP_FAILURE_CLASS]
    assert len(spawner.calls) == 1


def test_dry_run_spawns_nothing_and_writes_no_state(common_dir, worktree, capsys):
    spawner = FakeSpawner()
    write_lock_record(common_dir, worktree, exited_pid())
    write_checkpoint(worktree, FlowStage.EXECUTE, ["intent", "plan"])

    exit_code = flow_watchdog_command.run(command_args(dry_run=True), fake_deps(common_dir, spawner))

    assert exit_code == 0
    assert spawner.calls == []
    assert not (common_dir / WATCHDOG_STATE_NAME).exists()
    assert f"orphaned slug={SLUG}" in capsys.readouterr().out


def test_interval_repeats_until_interrupted(common_dir, monkeypatch):
    spawner = FakeSpawner()
    scans: list[str] = []
    real_scan_once = flow_watchdog_command.scan_once

    def counting_scan_once(directory, deps, max_resumes, dry_run):
        scans.append(directory)
        return real_scan_once(directory, deps, max_resumes, dry_run)

    sleeps: list[float] = []

    def interrupting_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 3:
            raise KeyboardInterrupt

    monkeypatch.setattr(flow_watchdog_command, "scan_once", counting_scan_once)
    exit_code = flow_watchdog_command.run(
        command_args(interval=5.0), fake_deps(common_dir, spawner), sleep=interrupting_sleep
    )

    assert exit_code == 0
    assert scans == [str(common_dir)] * 3
    assert sleeps == [5.0, 5.0, 5.0]


def test_resume_argv_never_bypasses_review_or_admission(common_dir, worktree):
    spawner = FakeSpawner()
    write_lock_record(common_dir, worktree, exited_pid())
    write_checkpoint(worktree, FlowStage.PLAN, ["intent"])

    result = scan_once(str(common_dir), fake_deps(common_dir, spawner), 3, False)

    (argv, _, _) = spawner.calls[0]
    assert argv == resume_command(result.findings[0])
    assert "flow" in argv
    assert "--checkpoint" in argv
    assert not set(BYPASS_FLAGS) & set(argv)


def test_parser_registers_flow_watchdog():
    args = build_parser().parse_args(["flow-watchdog", "--dry-run", "--interval", "5", "--max-resumes", "2"])

    assert (args.dry_run, args.interval, args.max_resumes, args.target_worktree) == (True, 5.0, 2, ".")
    assert args._run is flow_watchdog_command.run


@pytest.mark.parametrize("bad_flag", [["--interval", "0"], ["--max-resumes", "0"]])
def test_parser_rejects_non_positive_interval_and_cap(bad_flag):
    with pytest.raises(SystemExit) as exc_info:
        build_parser().parse_args(["flow-watchdog", *bad_flag])
    assert exc_info.value.code == 2


def test_outside_git_repository_exits_two(tmp_path, capsys):
    spawner = FakeSpawner()
    deps = WatchdogDeps(spawn=spawner, lock_dir=lambda: None)
    assert flow_watchdog_command.run(command_args(target_worktree=str(tmp_path)), deps) == 2
    assert "is not inside a git repository" in capsys.readouterr().err


def _keep_spawned_children(
    monkeypatch: pytest.MonkeyPatch, *, exit_before_return: bool
) -> list[subprocess.Popen[bytes]]:
    kept: list[subprocess.Popen[bytes]] = []

    class KeptPopen(subprocess.Popen[bytes]):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            kept.append(self)
            if exit_before_return:
                self.wait(timeout=30)

    # why: a dropped Popen reaps its already-exited child in __del__, so a bare os.waitpid(pid) can find no child
    monkeypatch.setattr(subprocess, "Popen", KeptPopen)
    return kept


def test_spawn_detached_runs_child_in_worktree_and_appends_log(worktree, tmp_path, monkeypatch):
    log_path = tmp_path / "flow-watchdog-sample.log"
    log_path.write_text("earlier line\n", encoding="utf-8")
    kept = _keep_spawned_children(monkeypatch, exit_before_return=False)

    pid = spawn_detached([sys.executable, "-c", "import os; print(os.getcwd())"], str(worktree), str(log_path))
    (child,) = kept

    assert child.pid == pid
    assert child.wait(timeout=30) == 0
    lines = log_path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "earlier line"
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ flow-watchdog resume: .+", lines[1])
    assert os.path.realpath(lines[2]) == os.path.realpath(worktree)


def test_spawn_detached_child_that_exits_before_return_is_already_reaped(worktree, tmp_path, monkeypatch):
    log_path = tmp_path / "flow-watchdog-sample.log"
    kept = _keep_spawned_children(monkeypatch, exit_before_return=True)

    pid = spawn_detached([sys.executable, "-c", "pass"], str(worktree), str(log_path))
    (child,) = kept

    assert child.pid == pid
    assert child.returncode == 0
    with pytest.raises(ChildProcessError):
        os.waitpid(pid, os.WNOHANG)
    assert "flow-watchdog resume:" in log_path.read_text(encoding="utf-8")


def test_printed_timestamp_is_utc_iso(common_dir):
    spawner = FakeSpawner()
    lock_file(common_dir).write_bytes(b"")
    (finding,) = scan_once(str(common_dir), fake_deps(common_dir, spawner), 3, True).findings

    line = format_finding_line(finding, FIXED_NOW)

    assert re.match(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ ", line)
    assert line == f"2026-12-04T06:07:08Z flow-watchdog finished slug={SLUG}"
