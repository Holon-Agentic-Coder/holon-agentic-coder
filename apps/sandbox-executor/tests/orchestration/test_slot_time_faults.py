from __future__ import annotations

import errno
import json
import logging
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import cli
from sandbox_executor.orchestration import slot_running_time
from sandbox_executor.orchestration.slot_stage_budgets import METRICS_FILE
from sandbox_executor.orchestration.stage_metrics import SlotIdleInterval, StageMetricsLog
from tests.orchestration.slot_rigs import LOOP_POLL_SECONDS, LOOP_START, TableModeLoop
from tests.orchestration.test_slot_orchestrator_card_moves import StubLauncher


def _slot_metrics_json(capsys: pytest.CaptureFixture[str], log_path: Path, *extra: str) -> dict[str, Any]:
    capsys.readouterr()
    args = cli.build_parser().parse_args(["slot-metrics", "--log", str(log_path), "--json", *extra])
    assert args._run(args) == 0
    return json.loads(capsys.readouterr().out)


def _slot_metrics_text(capsys: pytest.CaptureFixture[str], log_path: Path, *extra: str) -> str:
    capsys.readouterr()
    args = cli.build_parser().parse_args(["slot-metrics", "--log", str(log_path), *extra])
    assert args._run(args) == 0
    return capsys.readouterr().out


def test_b1_enospc_on_metrics_row_append_logs_continues_and_reports_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    original_record = StageMetricsLog.record
    calls = {"count": 0}

    def flaky_record(self: StageMetricsLog, measurement: Any) -> None:
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError(errno.ENOSPC, "No space left on device")
        original_record(self, measurement)

    monkeypatch.setattr(StageMetricsLog, "record", flaky_record)
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    with caplog.at_level(logging.WARNING):
        loop.run(4)
    assert calls["count"] == 4
    assert any("No space left on device" in rec.message for rec in caplog.records)
    payload = _slot_metrics_json(
        capsys, loop.state_dir / METRICS_FILE, "--since", str(LOOP_START), "--until", str(loop.now)
    )
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is True
    assert slot["idle_seconds"] == pytest.approx(120.0)
    assert slot["running_seconds"] == pytest.approx(0.0)
    assert slot["missing_seconds"] == pytest.approx(60.0)


def test_b1_failed_first_interval_write_reports_missing_without_since_or_until(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    original_record = StageMetricsLog.record
    calls = {"count": 0}

    def flaky_record(self: StageMetricsLog, measurement: Any) -> None:
        calls["count"] += 1
        if calls["count"] == 1:
            raise OSError(errno.ENOSPC, "No space left on device")
        original_record(self, measurement)

    monkeypatch.setattr(StageMetricsLog, "record", flaky_record)
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    loop.run(3)
    payload = _slot_metrics_json(capsys, loop.state_dir / METRICS_FILE)
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is True
    assert payload["slot_time"]["window_seconds"] == pytest.approx(120.0)
    assert slot["idle_seconds"] == pytest.approx(60.0)
    assert slot["running_seconds"] == pytest.approx(0.0)
    assert slot["missing_seconds"] == pytest.approx(60.0)


def test_b2_enospc_on_observation_replace_logs_continues_and_reports_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    original_replace = slot_running_time.replace_state_file
    calls = {"count": 0}

    def flaky_replace(path: Path, text: str) -> None:
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError(errno.ENOSPC, "No space left on device")
        original_replace(path, text)

    monkeypatch.setattr(slot_running_time, "replace_state_file", flaky_replace)
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    with caplog.at_level(logging.WARNING):
        loop.run(4)
    assert calls["count"] == 4
    assert any("No space left on device" in rec.message for rec in caplog.records)
    payload = _slot_metrics_json(
        capsys, loop.state_dir / METRICS_FILE, "--since", str(LOOP_START), "--until", str(loop.now)
    )
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is True
    assert slot["idle_seconds"] == pytest.approx(120.0)
    assert slot["running_seconds"] == pytest.approx(0.0)
    assert slot["missing_seconds"] == pytest.approx(60.0)


def test_b2_enospc_on_observation_replace_across_restart_reports_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    original_replace = slot_running_time.replace_state_file
    calls = {"count": 0}

    def flaky_replace(path: Path, text: str) -> None:
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError(errno.ENOSPC, "No space left on device")
        original_replace(path, text)

    monkeypatch.setattr(slot_running_time, "replace_state_file", flaky_replace)
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    loop.run(2)
    restarted = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    restarted.now = loop.now + LOOP_POLL_SECONDS
    restarted.monotonic = loop.monotonic + LOOP_POLL_SECONDS
    restarted.run(2)
    payload = _slot_metrics_json(capsys, loop.state_dir / METRICS_FILE)
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is True
    assert payload["slot_time"]["window_seconds"] == pytest.approx(180.0)
    assert slot["idle_seconds"] == pytest.approx(120.0)
    assert slot["running_seconds"] == pytest.approx(0.0)
    assert slot["missing_seconds"] == pytest.approx(60.0)


def test_d1_truncated_last_line_keeps_later_appends_and_marks_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    loop.state_dir.mkdir(parents=True, exist_ok=True)
    log_path = loop.state_dir / METRICS_FILE
    log_path.write_text('{"kind": "slot_idle", "slot_id": "slot-1"', encoding="utf-8")
    loop.run(3)
    log_read = StageMetricsLog(log_path).read_log()
    assert log_read.malformed_lines == 1
    assert len(log_read.rows) == 2
    payload = _slot_metrics_json(capsys, log_path)
    assert payload["slot_time"]["incomplete"] is True
    assert payload["slot_time"]["malformed_lines"] == 1
    assert payload["slot_time"]["per_slot"]["slot-1"]["idle_seconds"] == pytest.approx(120.0)
    assert "incomplete log: missing seconds 0.0, malformed lines 1" in _slot_metrics_text(capsys, log_path)


@pytest.mark.parametrize("restart", [False, True], ids=["single_process", "across_restart"])
def test_d2_backward_wall_clock_step_of_30s_over_240s_reports_240s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], restart: bool
) -> None:
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    if restart:
        loop.run(2)
        loop.now += LOOP_POLL_SECONDS
        loop.step_wall_clock(-30.0)
        restarted = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
        restarted.now = loop.now
        restarted.monotonic = loop.monotonic
        restarted.run(3)
    else:
        loop.between_passes = [lambda: None, lambda: loop.step_wall_clock(-30.0)]
        loop.run(5)
    payload = _slot_metrics_json(capsys, loop.state_dir / METRICS_FILE)
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is False
    assert slot["idle_seconds"] == pytest.approx(240.0)
    assert slot["missing_seconds"] == pytest.approx(0.0)


def test_d3_backward_wall_clock_step_with_incomparable_boot_id_reports_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    boot = {"id": "boot-1"}
    monkeypatch.setattr(slot_running_time, "current_boot_id", lambda: boot["id"])
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    loop.run(2)
    boot["id"] = "boot-2"
    loop.now += LOOP_POLL_SECONDS
    loop.step_wall_clock(-90.0)
    loop.monotonic = 10.0
    loop.run(2)
    payload = _slot_metrics_json(
        capsys, loop.state_dir / METRICS_FILE, "--since", str(LOOP_START), "--until", str(LOOP_START + 180.0)
    )
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is True
    assert slot["idle_seconds"] == pytest.approx(120.0)
    assert slot["missing_seconds"] == pytest.approx(60.0)


def test_d4_rotated_log_with_since_before_first_row_is_incomplete_and_without_since_assumes_no_start(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log_path = tmp_path / METRICS_FILE
    log = StageMetricsLog(log_path)
    log.record(SlotIdleInterval("slot-1", 1000.0, 1060.0, "queue_empty"))
    log.record(SlotIdleInterval("slot-1", 1060.0, 1120.0, "queue_empty"))
    with_since = _slot_metrics_json(capsys, log_path, "--since", "900.0", "--until", "1120.0")
    assert with_since["slot_time"]["incomplete"] is True
    assert with_since["slot_time"]["per_slot"]["slot-1"]["missing_seconds"] == pytest.approx(100.0)
    assert with_since["slot_time"]["per_slot"]["slot-1"]["idle_seconds"] == pytest.approx(120.0)
    without_since = _slot_metrics_json(capsys, log_path)
    assert without_since["slot_time"]["incomplete"] is False
    assert without_since["slot_time"]["window_seconds"] == pytest.approx(120.0)
    assert without_since["slot_time"]["per_slot"]["slot-1"]["missing_seconds"] == pytest.approx(0.0)
