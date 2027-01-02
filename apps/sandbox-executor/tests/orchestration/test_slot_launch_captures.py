from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import IO

import pytest
from sandbox_executor.orchestration.host_limits import HostReading
from sandbox_executor.orchestration.slot_card_launcher import (
    CardFlowLauncher,
    FlowTarget,
    newest_launch_capture,
)
from sandbox_executor.orchestration.slot_launch_captures import (
    LAUNCH_STDERR_DIR,
    MAX_CAPTURE_BYTES,
    MAX_CAPTURES_PER_CARD,
    bound_launch_captures,
    next_launch_capture,
)
from sandbox_executor.orchestration.slot_launcher import LaunchedChild
from sandbox_executor.orchestration.slot_orchestrator import OrchestratorSeams, SlotOrchestrator
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.work_queue import WorkEntry
from tests.orchestration.slot_rigs import SlotRig


def _write_capture(captures_dir: Path, name: str, content: bytes, mtime_sec: float) -> Path:
    captures_dir.mkdir(parents=True, exist_ok=True)
    path = captures_dir / name
    path.write_bytes(content)
    os.utime(path, (mtime_sec, mtime_sec))
    return path


def test_bounding_keeps_newest_five_per_card_plus_newest_per_slot(tmp_path: Path) -> None:
    captures = tmp_path / LAUNCH_STDERR_DIR
    for idx in range(1, 5):
        _write_capture(captures, f"slot-a-c1971.{idx}.log", b"a", 100.0 + idx)
    for idx in range(1, 5):
        _write_capture(captures, f"slot-b-c1971.{idx}.log", b"b", 200.0 + idx)
    _write_capture(captures, "slot-c-c1971.1.log", b"c1", 10.0)
    _write_capture(captures, "slot-c-c1971.2.log", b"c2", 20.0)

    bound_launch_captures(tmp_path)

    remaining = sorted(path.name for path in captures.iterdir())
    assert remaining == [
        "slot-a-c1971.4.log",
        "slot-b-c1971.1.log",
        "slot-b-c1971.2.log",
        "slot-b-c1971.3.log",
        "slot-b-c1971.4.log",
        "slot-c-c1971.2.log",
    ]
    assert len(remaining) == MAX_CAPTURES_PER_CARD + 1


def test_bounding_card_1971_never_removes_captures_of_card_197(tmp_path: Path) -> None:
    captures = tmp_path / LAUNCH_STDERR_DIR
    for idx in range(1, 4):
        _write_capture(captures, f"slot-1-c197.{idx}.log", b"card197", 50.0 + idx)
    for idx in range(1, 5):
        _write_capture(captures, f"slot-1-c1971.{idx}.log", b"card1971-s1", 100.0 + idx)
    for idx in range(1, 5):
        _write_capture(captures, f"slot-2-c1971.{idx}.log", b"card1971-s2", 200.0 + idx)

    bound_launch_captures(tmp_path)

    card_197 = sorted(path.name for path in captures.glob("*-c197.*.log"))
    card_1971 = sorted(path.name for path in captures.glob("*-c1971.*.log"))
    assert card_197 == ["slot-1-c197.1.log", "slot-1-c197.2.log", "slot-1-c197.3.log"]
    assert card_1971 == [
        "slot-1-c1971.4.log",
        "slot-2-c1971.1.log",
        "slot-2-c1971.2.log",
        "slot-2-c1971.3.log",
        "slot-2-c1971.4.log",
    ]


def test_capture_numbers_never_repeat_after_pruning(tmp_path: Path) -> None:
    captures = tmp_path / LAUNCH_STDERR_DIR
    for idx in range(1, 8):
        _write_capture(captures, f"slot-1-c42.{idx}.log", f"refusal {idx}\n".encode(), 100.0 + idx)

    bound_launch_captures(tmp_path)

    next_path = next_launch_capture(captures, "slot-1-c42")
    assert next_path == captures / "slot-1-c42.8.log"
    assert newest_launch_capture(tmp_path, "slot-1", "42") == captures / "slot-1-c42.7.log"


def test_in_place_truncation_keeps_tail_and_live_child_writes_without_null_gap(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    captures = state_dir / LAUNCH_STDERR_DIR
    capture = next_launch_capture(captures, "slot-1-c42")
    before_marker = tmp_path / "before.flag"
    continue_marker = tmp_path / "continue.flag"
    child_code = (
        "import pathlib, sys, time; "
        f"sys.stderr.write('A' * {MAX_CAPTURE_BYTES + 2048} + 'TAIL_BEFORE\\n'); "
        "sys.stderr.flush(); "
        f"pathlib.Path({str(before_marker)!r}).write_text('ready'); "
        f"deadline = time.monotonic() + 10.0\n"
        f"while not pathlib.Path({str(continue_marker)!r}).exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.01)\n"
        "sys.stderr.write('AFTER_CUT_LINE\\n'); "
        "sys.stderr.flush()\n"
    )
    with capture.open("ab") as launch_stderr:
        proc = subprocess.Popen([sys.executable, "-c", child_code], stderr=launch_stderr)
    try:
        deadline = time.monotonic() + 10.0
        while not before_marker.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert before_marker.exists()
        bound_launch_captures(state_dir)
        cut_bytes = capture.read_bytes()
        assert len(cut_bytes) == MAX_CAPTURE_BYTES
        assert cut_bytes.endswith(b"TAIL_BEFORE\n")
        continue_marker.write_text("go")
        assert proc.wait(timeout=10.0) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)

    final_bytes = capture.read_bytes()
    assert b"\x00" not in final_bytes
    assert final_bytes.endswith(b"TAIL_BEFORE\nAFTER_CUT_LINE\n")


def test_unremovable_or_untruncatable_capture_does_not_stop_bounding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captures = tmp_path / LAUNCH_STDERR_DIR
    for idx in range(1, 8):
        _write_capture(captures, f"slot-1-c42.{idx}.log", b"x" * (MAX_CAPTURE_BYTES + 128), 100.0 + idx)
    locked_delete = captures / "slot-1-c42.1.log"
    locked_truncate = captures / "slot-1-c42.7.log"
    real_unlink = Path.unlink
    real_open = Path.open

    def flaky_unlink(self: Path, missing_ok: bool = False) -> None:
        if self == locked_delete:
            raise OSError(errno.EACCES, "denied")
        real_unlink(self, missing_ok=missing_ok)

    def flaky_open(self: Path, mode: str = "r", *args: object, **kwargs: object) -> object:
        if self == locked_truncate and mode == "r+b":
            raise OSError(errno.EACCES, "denied")
        return real_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", flaky_unlink)
    monkeypatch.setattr(Path, "open", flaky_open)

    bound_launch_captures(tmp_path)

    assert locked_delete.exists()
    assert not (captures / "slot-1-c42.2.log").exists()
    assert (captures / "slot-1-c42.6.log").stat().st_size == MAX_CAPTURE_BYTES
    assert locked_truncate.stat().st_size == MAX_CAPTURE_BYTES + 128


def _make_orchestrator(
    tmp_path: Path,
    rig: SlotRig,
    spawn: object,
    sleep_hook: object,
    *,
    exit_code: int | None = None,
) -> SlotOrchestrator:
    flow_state_dir = tmp_path / "flow-state"
    intent = tmp_path / "intent.json"
    intent.write_text(json.dumps({"slug": "drafted"}), encoding="utf-8")
    target = FlowTarget(
        rig.state_dir / "worktree", flow_state_dir, lambda raw: flow_state_dir / f"state-{raw['slug']}.json"
    )
    launcher = CardFlowLauncher(target, lambda entry: (str(intent), "cov.json"), "owner/repo", rig.state_dir, spawn)
    seams = OrchestratorSeams(
        launcher=launcher,
        now=lambda: 1_000.0,
        sleep=sleep_hook,
        host_probe=lambda: HostReading(cpu_load=0.5, free_memory_mb=8_192.0),
        read_open_pr_files=lambda: frozenset(),
        read_intent_cards=lambda: tuple(rig.cards),
        flow_state_dir=flow_state_dir,
    )
    return SlotOrchestrator(
        slot_table_path=rig.table,
        state_dir=rig.state_dir,
        lease_dir=rig.lease_dir,
        grace_seconds=30.0,
        seams=seams,
    )


@pytest.mark.parametrize("exit_code", [None, 1])
def test_capture_path_prints_to_stderr_before_grace_and_leaves_stdout_clean(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], exit_code: int | None
) -> None:
    rig = SlotRig(tmp_path, [{"entry_id": "1971", "files": [], "launch_ready": True}])
    rig.table.write_text(
        json.dumps([{"slot_id": "slot-1", "agent": "a", "model": "m", "runner_class": "local"}]),
        encoding="utf-8",
    )
    seen_during_sleep: list[tuple[str, str]] = []

    def spawn(argv: Sequence[str], env: dict[str, str], stderr: IO[bytes]) -> LaunchedChild:
        stderr.write(b"child stderr line\n")
        return LaunchedChild(poll=lambda: exit_code)

    def sleep_hook(seconds: float) -> None:
        captured = capsys.readouterr()
        seen_during_sleep.append((captured.out, captured.err))

    orchestrator = _make_orchestrator(tmp_path, rig, spawn, sleep_hook, exit_code=exit_code)
    payload = orchestrator.run_pass()
    after = capsys.readouterr()

    expected_path = (rig.state_dir / LAUNCH_STDERR_DIR / "slot-1-c1971.1.log").resolve()
    assert len(seen_during_sleep) == 1
    out_before_grace, err_before_grace = seen_during_sleep[0]
    assert out_before_grace == ""
    assert after.out == ""
    assert "slot-1" in err_before_grace
    assert "1971" in err_before_grace
    assert str(expected_path) in err_before_grace
    assert json.loads(json.dumps(payload))["slots"][0]["slot_id"] == "slot-1"


def test_detached_child_keeps_writing_after_launcher_releases_capture_handle(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    flow_state_dir = tmp_path / "flow-state"
    intent = tmp_path / "intent.json"
    intent.write_text(json.dumps({"slug": "drafted"}), encoding="utf-8")
    continue_marker = tmp_path / "continue.flag"
    children: list[subprocess.Popen[bytes]] = []
    child_code = (
        "import pathlib, sys, time; "
        f"deadline = time.monotonic() + 10.0\n"
        f"while not pathlib.Path({str(continue_marker)!r}).exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.01)\n"
        "sys.stderr.write('LATE_DETACHED_OUTPUT\\n'); "
        "sys.stderr.flush()\n"
    )

    def spawn(argv: Sequence[str], env: dict[str, str], stderr: IO[bytes]) -> subprocess.Popen[bytes]:
        proc = subprocess.Popen([sys.executable, "-c", child_code], stderr=stderr)
        children.append(proc)
        return proc

    target = FlowTarget(
        state_dir / "worktree", flow_state_dir, lambda raw: flow_state_dir / f"state-{raw['slug']}.json"
    )
    launcher = CardFlowLauncher(target, lambda entry: (str(intent), "cov.json"), "owner/repo", state_dir, spawn)
    row = SlotRow("slot-1", "a", "m", "local", (), True)
    entry = WorkEntry("42", "launch_ready")
    launched = launcher.launch_card(row, entry, {})
    assert launched is not None
    del launcher
    continue_marker.write_text("go")
    assert children[0].wait(timeout=10.0) == 0
    capture = newest_launch_capture(state_dir, "slot-1", "42")
    assert capture is not None
    assert capture.read_text(encoding="utf-8") == "LATE_DETACHED_OUTPUT\n"
