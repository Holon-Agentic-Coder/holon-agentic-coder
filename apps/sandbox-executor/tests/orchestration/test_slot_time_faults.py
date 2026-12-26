from __future__ import annotations

import errno
import json
import logging
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import cli
from sandbox_executor.cli.commands import slot_metrics
from sandbox_executor.orchestration import slot_idle_time, slot_running_time
from sandbox_executor.orchestration.slot_idle_causes import AWAITING_NEXT_PASS
from sandbox_executor.orchestration.slot_idle_time import OBSERVATION_FILE
from sandbox_executor.orchestration.slot_running_time import (
    SlotObservation,
    closed_slot_intervals,
    project_slot_time_rows,
)
from sandbox_executor.orchestration.slot_stage_budgets import METRICS_FILE
from sandbox_executor.orchestration.stage_metrics import (
    CLOCK_STEP_FIELD,
    SLOT_MISSING_ROW,
    SlotIdleInterval,
    SlotRunningInterval,
    StageMetricsLog,
)
from tests.orchestration.slot_rigs import LOOP_POLL_SECONDS, LOOP_START, TableModeLoop
from tests.orchestration.slot_time_rigs import ThreeClockLoop
from tests.orchestration.test_slot_orchestrator_card_moves import StubLauncher


def _slot_metrics_json(
    capsys: pytest.CaptureFixture[str], log_path: Path, *extra: str, now: float | None = None
) -> dict[str, Any]:
    capsys.readouterr()
    args = cli.build_parser().parse_args(["slot-metrics", "--log", str(log_path), "--json", *extra])
    clock = None if now is None else (lambda: now)
    assert slot_metrics.run(args, now=clock) == 0
    return json.loads(capsys.readouterr().out)


def _slot_metrics_text(
    capsys: pytest.CaptureFixture[str], log_path: Path, *extra: str, now: float | None = None
) -> str:
    capsys.readouterr()
    args = cli.build_parser().parse_args(["slot-metrics", "--log", str(log_path), *extra])
    clock = None if now is None else (lambda: now)
    assert slot_metrics.run(args, now=clock) == 0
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
    payload = _slot_metrics_json(capsys, loop.state_dir / METRICS_FILE, now=loop.now)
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


@pytest.mark.parametrize("fault_target", ["row_write", "observation_write"])
def test_b2_restart_3600s_after_interrupted_write_books_downtime_as_no_orchestrator(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fault_target: str,
) -> None:
    calls = {"count": 0}
    if fault_target == "row_write":
        original_record = StageMetricsLog.record

        def flaky_record(self: StageMetricsLog, measurement: Any) -> None:
            calls["count"] += 1
            if calls["count"] == 1:
                raise OSError(errno.ENOSPC, "No space left on device")
            original_record(self, measurement)

        monkeypatch.setattr(StageMetricsLog, "record", flaky_record)
    else:
        original_replace = slot_running_time.replace_state_file

        def flaky_replace(path: Path, text: str) -> None:
            calls["count"] += 1
            if calls["count"] == 2:
                raise OSError(errno.ENOSPC, "No space left on device")
            original_replace(path, text)

        monkeypatch.setattr(slot_running_time, "replace_state_file", flaky_replace)
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    loop.run(2)
    restarted = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    restarted.now = loop.now + 3600.0
    restarted.monotonic = loop.monotonic + 3600.0
    restarted.run(2)
    payload = _slot_metrics_json(capsys, loop.state_dir / METRICS_FILE, now=restarted.now)
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is True
    assert slot["no_orchestrator_seconds"] == pytest.approx(3600.0, abs=LOOP_POLL_SECONDS)
    assert slot["missing_seconds"] <= LOOP_POLL_SECONDS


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
    payload = _slot_metrics_json(capsys, log_path, now=loop.now)
    assert payload["slot_time"]["incomplete"] is True
    assert payload["slot_time"]["malformed_lines"] == 1
    assert payload["slot_time"]["per_slot"]["slot-1"]["idle_seconds"] == pytest.approx(120.0)
    assert "incomplete log: missing seconds 0.0, malformed lines 1" in _slot_metrics_text(
        capsys, log_path, now=loop.now
    )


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
        end_now = restarted.now
    else:
        loop.between_passes = [lambda: None, lambda: loop.step_wall_clock(-30.0)]
        loop.run(5)
        end_now = loop.now
    payload = _slot_metrics_json(capsys, loop.state_dir / METRICS_FILE, now=end_now)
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
    assert slot["idle_seconds"] == pytest.approx(90.0)
    assert slot["missing_seconds"] == pytest.approx(90.0)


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
    without_since = _slot_metrics_json(capsys, log_path, now=1120.0)
    assert without_since["slot_time"]["incomplete"] is False
    assert without_since["slot_time"]["window_seconds"] == pytest.approx(120.0)
    assert without_since["slot_time"]["per_slot"]["slot-1"]["missing_seconds"] == pytest.approx(0.0)


def test_f6_reboot_without_boot_id_and_larger_uptime_reports_true_36000s_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(slot_running_time, "current_boot_id", lambda: None)
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    loop.run(2)
    restarted = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    restarted.now = loop.now + 36_000.0
    restarted.monotonic = loop.monotonic + 500.0
    restarted.run(2)
    payload = _slot_metrics_json(capsys, loop.state_dir / METRICS_FILE, now=restarted.now)
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    outage = slot["no_orchestrator_seconds"] + slot["missing_seconds"]
    assert outage == pytest.approx(36_000.0, abs=LOOP_POLL_SECONDS)


def _inject_measuring_fault(loop: TableModeLoop, monkeypatch: pytest.MonkeyPatch, fault_kind: str) -> None:
    if fault_kind == "clock_runtime":
        calls = {"n": 0}

        def flaky_mono() -> float:
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("monotonic clock fault")
            return loop.monotonic

        loop.seams["monotonic"] = flaky_mono
    elif fault_kind == "read_oserror":
        original_read_text = Path.read_text
        calls = {"n": 0}

        def flaky_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
            if self.name == OBSERVATION_FILE:
                calls["n"] += 1
                if calls["n"] == 2:
                    raise OSError(errno.EIO, "I/O error reading observation")
            return original_read_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", flaky_read_text)
    elif fault_kind == "deep_observation":
        loop.state_dir.mkdir(parents=True, exist_ok=True)
        (loop.state_dir / OBSERVATION_FILE).write_text(("[" * 5000) + ("]" * 5000), encoding="utf-8")
    else:
        loop.state_dir.mkdir(parents=True, exist_ok=True)
        (loop.state_dir / METRICS_FILE).write_text('{"x": ' + ("9" * 5000) + "}\n", encoding="utf-8")


@pytest.mark.parametrize("fault_kind", ["clock_runtime", "read_oserror", "deep_observation", "huge_digits_log"])
def test_f7_measuring_exceptions_log_traceback_do_not_stop_loop_and_read_as_incomplete(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    fault_kind: str,
) -> None:
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    _inject_measuring_fault(loop, monkeypatch, fault_kind)
    with caplog.at_level(logging.ERROR):
        loop.run(4)
    if fault_kind in ("clock_runtime", "read_oserror"):
        assert any(rec.exc_info is not None for rec in caplog.records)
    payload = _slot_metrics_json(
        capsys, loop.state_dir / METRICS_FILE, "--since", str(LOOP_START), "--until", str(loop.now)
    )
    assert payload["slot_time"]["incomplete"] is True
    if fault_kind == "clock_runtime":
        assert payload["slot_time"]["per_slot"]["slot-1"]["missing_seconds"] > 0.0


def test_forward_wall_clock_step_mid_pass_does_not_invent_elapsed_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    stepped = {"done": False}
    original_read = loop._card_seams

    def stepping_seams(args: object, state_dir: Path, stage: object) -> Any:
        seams = original_read(args, state_dir, stage)
        orig_cards = seams.read_intent_cards

        def cards_with_mid_pass_step() -> Any:
            if not stepped["done"]:
                stepped["done"] = True
                loop.step_wall_clock(3600.0)
            return orig_cards()

        return seams.__class__(**{**seams.__dict__, "read_intent_cards": cards_with_mid_pass_step})

    monkeypatch.setattr(slot_running_time, "current_boot_id", lambda: "boot-1")
    monkeypatch.setattr("sandbox_executor.cli.commands.watch_slots.card_seams", stepping_seams)
    loop.run(3)
    payload = _slot_metrics_json(capsys, loop.state_dir / METRICS_FILE, now=loop.now)
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is False
    assert slot["idle_seconds"] == pytest.approx(120.0)
    assert slot["missing_seconds"] == pytest.approx(0.0)


@pytest.mark.parametrize("split_first", [True, False], ids=["split_then_full", "full_then_split"])
@pytest.mark.parametrize("step_delta", [3600.0, -3600.0], ids=["forward_step", "backward_step"])
def test_project_slot_time_rows_deduplicates_step_with_split_exit_and_sibling_slot(
    split_first: bool, step_delta: float
) -> None:
    pass1_end = 1000.0 + 60.0 + step_delta
    earlier = [
        SlotIdleInterval("slot-1", 940.0, 1000.0, "queue_empty", idle_seconds=60.0).to_row(),
        SlotRunningInterval("slot-2", 940.0, 1000.0, "card-1", running_seconds=60.0).to_row(),
    ]
    split_rows = [
        SlotRunningInterval("slot-2", 1000.0, 1020.0, "card-1", running_seconds=20.0).to_row(),
        SlotIdleInterval("slot-2", 1020.0, pass1_end, AWAITING_NEXT_PASS, idle_seconds=40.0).to_row(),
    ]
    full_row = [SlotIdleInterval("slot-1", 1000.0, pass1_end, "queue_empty", idle_seconds=60.0).to_row()]
    pass_rows = [*split_rows, *full_row] if split_first else [*full_row, *split_rows]
    projected = project_slot_time_rows([*earlier, *pass_rows])
    expected_earlier_start = 940.0 + step_delta
    expected_earlier_end = 1000.0 + step_delta
    assert (projected[0]["started_at"], projected[0]["ended_at"]) == pytest.approx(
        (expected_earlier_start, expected_earlier_end)
    )
    assert (projected[1]["started_at"], projected[1]["ended_at"]) == pytest.approx(
        (expected_earlier_start, expected_earlier_end)
    )
    for row in projected[2:]:
        assert row["started_at"] >= expected_earlier_end - 1e-6
        assert row["ended_at"] <= pass1_end + 1e-6


def test_backward_step_zero_running_part_preserves_clock_step_seconds() -> None:
    previous = SlotObservation(1000.0, 1000.0, {}, {"slot-1": "card-1"}, 1000.0, 1000.0, "boot-1")
    current = SlotObservation(-2540.0, -2540.0, {"slot-1": "queue_empty"}, {}, 1060.0, 1060.0, "boot-1")
    intervals = closed_slot_intervals(previous, current, {"slot-1": 1000.0}, 180.0, same_process=True)
    assert len(intervals) == 1
    row = intervals[0].to_row()
    assert row["started_at"] == pytest.approx(1000.0)
    assert row["ended_at"] == pytest.approx(-2540.0)
    assert row["idle_seconds"] == pytest.approx(60.0)
    assert row[CLOCK_STEP_FIELD] == pytest.approx(-3600.0)


@pytest.mark.parametrize("step_delta", [-3600.0, 3600.0], ids=["backward_step", "forward_step"])
def test_metrics_write_failure_recovers_using_monotonic_elapsed_across_wall_clock_step(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    step_delta: float,
) -> None:
    original_record = StageMetricsLog.record
    calls = {"count": 0}

    def fail_first_write(self: StageMetricsLog, measurement: Any) -> None:
        calls["count"] += 1
        if calls["count"] == 1:
            raise OSError(errno.ENOSPC, "No space left on device")
        original_record(self, measurement)

    monkeypatch.setattr(StageMetricsLog, "record", fail_first_write)
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    loop.between_passes = [lambda: loop.step_wall_clock(step_delta)]
    loop.run(4)
    saved = json.loads((loop.state_dir / OBSERVATION_FILE).read_text(encoding="utf-8"))
    assert saved["failed_intervals_from"] is None
    assert saved["failed_intervals_mono"] is None
    payload = _slot_metrics_json(capsys, loop.state_dir / METRICS_FILE, now=loop.now)
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is True
    assert slot["missing_seconds"] == pytest.approx(60.0)
    assert slot["idle_seconds"] == pytest.approx(120.0)


def test_sustained_multi_pass_enospc_reports_missing_not_no_orchestrator(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    original_record = StageMetricsLog.record
    original_replace = slot_running_time.replace_state_file
    enospc = {"active": False}

    def flaky_record(self: StageMetricsLog, measurement: Any) -> None:
        if enospc["active"]:
            raise OSError(errno.ENOSPC, "No space left on device")
        original_record(self, measurement)

    def flaky_replace(path: Path, text: str) -> None:
        if enospc["active"]:
            raise OSError(errno.ENOSPC, "No space left on device")
        original_replace(path, text)

    monkeypatch.setattr(StageMetricsLog, "record", flaky_record)
    monkeypatch.setattr(slot_running_time, "replace_state_file", flaky_replace)
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    loop.between_passes = [
        lambda: enospc.__setitem__("active", True),
        lambda: None,
        lambda: None,
        lambda: None,
        lambda: None,
        lambda: enospc.__setitem__("active", False),
    ]
    loop.run(8)
    payload = _slot_metrics_json(
        capsys, loop.state_dir / METRICS_FILE, "--since", str(LOOP_START), "--until", str(loop.now)
    )
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is True
    assert slot["no_orchestrator_seconds"] == pytest.approx(0.0)
    assert slot["missing_seconds"] == pytest.approx(360.0)
    assert slot["idle_seconds"] == pytest.approx(60.0)


def test_once_five_failed_passes_in_a_row_read_as_missing_not_no_orchestrator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    loop = ThreeClockLoop(tmp_path, monkeypatch, StubLauncher())
    loop.run(1, "--once")
    for _ in range(5):
        loop.advance(LOOP_POLL_SECONDS)
        failing = ThreeClockLoop(tmp_path, monkeypatch, StubLauncher())
        failing._now, failing.sleep_clock, failing.uptime_clock = loop.now, loop.sleep_clock, loop.uptime_clock
        failing.seams["monotonic"] = lambda: (_ for _ in ()).throw(RuntimeError("clock error"))
        failing.run(1, "--once")
    loop.advance(LOOP_POLL_SECONDS)
    recovered = ThreeClockLoop(tmp_path, monkeypatch, StubLauncher())
    recovered._now, recovered.sleep_clock, recovered.uptime_clock = loop.now, loop.sleep_clock, loop.uptime_clock
    recovered.run(1, "--once")
    payload = recovered.slot_metrics_json(capsys, "--since", str(LOOP_START), "--until", str(recovered.now))
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is True
    assert slot["missing_seconds"] == pytest.approx(360.0)
    assert slot["no_orchestrator_seconds"] == pytest.approx(0.0)


@pytest.mark.parametrize("fail_all_state_writes", [False, True], ids=["obs_only", "all_state_writes"])
def test_once_single_failed_observation_write_reads_as_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fail_all_state_writes: bool,
) -> None:
    loop = ThreeClockLoop(tmp_path, monkeypatch, StubLauncher())
    loop.run(1, "--once")
    original_replace = slot_running_time.replace_state_file
    original_idle_replace = slot_idle_time.replace_state_file

    def fail_obs(path: Path, text: str) -> None:
        if fail_all_state_writes or path.name == OBSERVATION_FILE:
            raise OSError(errno.ENOSPC, "No space left on device")
        original_replace(path, text)

    loop.advance(LOOP_POLL_SECONDS)
    monkeypatch.setattr(slot_running_time, "replace_state_file", fail_obs)
    if fail_all_state_writes:
        monkeypatch.setattr(slot_idle_time, "replace_state_file", fail_obs)
    pass1 = ThreeClockLoop(tmp_path, monkeypatch, StubLauncher())
    pass1._now, pass1.sleep_clock, pass1.uptime_clock = loop.now, loop.sleep_clock, loop.uptime_clock
    pass1.run(1, "--once")
    monkeypatch.setattr(slot_running_time, "replace_state_file", original_replace)
    monkeypatch.setattr(slot_idle_time, "replace_state_file", original_idle_replace)
    loop.advance(LOOP_POLL_SECONDS)
    pass2 = ThreeClockLoop(tmp_path, monkeypatch, StubLauncher())
    pass2._now, pass2.sleep_clock, pass2.uptime_clock = loop.now, loop.sleep_clock, loop.uptime_clock
    pass2.run(1, "--once")
    payload = pass2.slot_metrics_json(capsys, "--since", str(LOOP_START), "--until", str(pass2.now))
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is True
    assert slot["missing_seconds"] == pytest.approx(60.0)
    assert slot["idle_seconds"] == pytest.approx(60.0)


@pytest.mark.parametrize(
    "raw_observation",
    [
        '{"pass_time": ' + ("9" * 400) + ', "pass_ended_at": 10000.0, "idle": {}, "running": {}}',
        '{"pass_time": 10000.0, "pass_ended_at": 10000.0, "idle": {}, "running": {}, "monotonic_time": '
        + ("9" * 400)
        + "}",
        '{"pass_time": NaN, "pass_ended_at": 10000.0, "idle": {}, "running": {}}',
        '{"pass_time": true, "pass_ended_at": 10000.0, "idle": {}, "running": {}}',
        '{"pass_time": "bad", "pass_ended_at": 10000.0, "idle": {}, "running": {}}',
    ],
    ids=["overflow_pass_time", "overflow_mono", "nan_pass_time", "bool_pass_time", "str_pass_time"],
)
def test_corrupt_observation_values_reported_once_replaced_and_measuring_continues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    raw_observation: str,
) -> None:
    loop = ThreeClockLoop(tmp_path, monkeypatch, StubLauncher())
    loop.state_dir.mkdir(parents=True, exist_ok=True)
    (loop.state_dir / OBSERVATION_FILE).write_text(raw_observation, encoding="utf-8")
    loop.run(3)
    rows = StageMetricsLog(loop.state_dir / METRICS_FILE).rows()
    unreadable = [r for r in rows if r.get("kind") == SLOT_MISSING_ROW and r.get("reason") == "observation_unreadable"]
    assert len(unreadable) == 1
    saved = json.loads((loop.state_dir / OBSERVATION_FILE).read_text(encoding="utf-8"))
    assert saved["pass_time"] == pytest.approx(LOOP_START + 120.0)
    payload = loop.slot_metrics_json(capsys)
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is True
    assert slot["idle_seconds"] == pytest.approx(120.0)


def test_interrupted_write_followed_by_downtime_keeps_already_written_rows_valid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    loop = ThreeClockLoop(tmp_path, monkeypatch, StubLauncher())
    loop.use_slots({"slot_id": "slot-1", "enabled": True}, {"slot_id": "slot-2", "enabled": True})
    loop.run(2)
    original_record = StageMetricsLog.record
    calls = {"n": 0}

    def kill_after_first_slot(self: StageMetricsLog, measurement: Any) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise KeyboardInterrupt
        original_record(self, measurement)

    loop.advance(LOOP_POLL_SECONDS)
    monkeypatch.setattr(StageMetricsLog, "record", kill_after_first_slot)
    crashed = ThreeClockLoop(tmp_path, monkeypatch, StubLauncher())
    crashed._now, crashed.sleep_clock, crashed.uptime_clock = loop.now, loop.sleep_clock, loop.uptime_clock
    crashed.use_slots({"slot_id": "slot-1", "enabled": True}, {"slot_id": "slot-2", "enabled": True})
    with pytest.raises(KeyboardInterrupt):
        crashed.run(1, "--once")
    monkeypatch.setattr(StageMetricsLog, "record", original_record)
    restarted = ThreeClockLoop(tmp_path, monkeypatch, StubLauncher())
    restarted._now = crashed.now + 3600.0
    restarted.sleep_clock = crashed.sleep_clock + 3600.0
    restarted.uptime_clock = crashed.uptime_clock + 3600.0
    restarted.use_slots({"slot_id": "slot-1", "enabled": True}, {"slot_id": "slot-2", "enabled": True})
    restarted.run(2)
    payload = restarted.slot_metrics_json(capsys)
    slot_1 = payload["slot_time"]["per_slot"]["slot-1"]
    slot_2 = payload["slot_time"]["per_slot"]["slot-2"]
    assert payload["slot_time"]["incomplete"] is True
    assert slot_1["idle_seconds"] == pytest.approx(180.0)
    assert slot_1["no_orchestrator_seconds"] == pytest.approx(3600.0)
    assert slot_1["missing_seconds"] == pytest.approx(0.0)
    assert slot_2["idle_seconds"] == pytest.approx(120.0)
    assert slot_2["no_orchestrator_seconds"] == pytest.approx(3600.0)
    assert slot_2["missing_seconds"] == pytest.approx(60.0)


@pytest.mark.parametrize(
    "error",
    [
        OSError(errno.EIO, "io fault"),
        RuntimeError("runtime fault"),
        ValueError("value fault"),
        TypeError("type fault"),
        KeyError("lookup fault"),
        AttributeError("attribute fault"),
        ZeroDivisionError("arithmetic fault"),
    ],
    ids=["OSError", "RuntimeError", "ValueError", "TypeError", "LookupError", "AttributeError", "ArithmeticError"],
)
def test_each_measuring_error_family_is_logged_and_reads_as_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    error: BaseException,
) -> None:
    loop = ThreeClockLoop(tmp_path, monkeypatch, StubLauncher())
    calls = {"n": 0}

    def flaky_mono() -> float:
        calls["n"] += 1
        if calls["n"] == 2:
            raise error
        return loop.sleep_clock

    loop.seams["monotonic"] = flaky_mono
    with caplog.at_level(logging.ERROR):
        loop.run(4)
    assert any(rec.exc_info is not None for rec in caplog.records)
    payload = loop.slot_metrics_json(capsys, "--since", str(LOOP_START), "--until", str(loop.now))
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is True
    assert slot["missing_seconds"] > 0.0
