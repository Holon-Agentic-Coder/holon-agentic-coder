from __future__ import annotations

import json
import types
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import cli
from sandbox_executor.cli.commands import slot_metrics
from sandbox_executor.orchestration.flow_exit import slot_state_path
from sandbox_executor.orchestration.slot_idle_causes import ALL_CARDS_PARKED, OVERLAP_OPEN_PR
from sandbox_executor.orchestration.slot_running_time import sleep_counting_clock
from sandbox_executor.orchestration.slot_stage_budgets import BUDGETS_FILE, METRICS_FILE
from sandbox_executor.orchestration.stage_metrics import SlotIdleInterval, StageAttempt, StageMetricsLog
from tests.orchestration.slot_rigs import (
    LOOP_POLL_SECONDS,
    LOOP_START,
    TableModeLoop,
    idle_intervals,
    running_intervals,
)
from tests.orchestration.slot_time_rigs import ThreeClockLoop
from tests.orchestration.test_slot_orchestrator_card_moves import StubLauncher

LAUNCH_READY_CARD: dict[str, object] = {"entry_id": "42", "files": ["pkg/a.py"], "launch_ready": True}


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


def test_a1_restart_mid_flow_reports_full_6000s_running_and_zero_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    loop.cards.append(LAUNCH_READY_CARD)
    loop.run(2)
    loop.now += 40.0
    loop.run(1, "--once")
    loop.now += 20.0
    restarted = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    restarted.now, restarted.monotonic = loop.now, loop.monotonic
    restarted.cards.append(LAUNCH_READY_CARD)
    restarted.run(99)
    slot_state_path(tmp_path / "state", "slot-1").write_text(json.dumps({"status": "ready"}), encoding="utf-8")
    restarted.cards.clear()
    restarted.now += LOOP_POLL_SECONDS
    restarted.run(1, "--once")
    payload = _slot_metrics_json(
        capsys, tmp_path / "state" / METRICS_FILE, "--since", str(LOOP_START), "--until", str(LOOP_START + 6000.0)
    )
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is False
    assert slot["running_seconds"] == pytest.approx(6000.0)
    assert (slot["idle_seconds"], slot["no_orchestrator_seconds"], slot["missing_seconds"]) == (0.0, 0.0, 0.0)


def test_a2_sequence_of_once_passes_covers_6000s_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    launcher = StubLauncher()
    loop = TableModeLoop(tmp_path, monkeypatch, launcher)
    loop.cards.append(LAUNCH_READY_CARD)
    for _pass in range(100):
        loop.run(1, "--once")
        loop.now += LOOP_POLL_SECONDS
    slot_state_path(tmp_path / "state", "slot-1").write_text(json.dumps({"status": "ready"}), encoding="utf-8")
    loop.cards.clear()
    loop.run(1, "--once")
    payload = _slot_metrics_json(
        capsys, tmp_path / "state" / METRICS_FILE, "--since", str(LOOP_START), "--until", str(LOOP_START + 6000.0)
    )
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is False
    assert slot["running_seconds"] == pytest.approx(6000.0, abs=LOOP_POLL_SECONDS)
    assert slot["running_seconds"] + slot["idle_seconds"] == pytest.approx(6000.0)
    assert slot["missing_seconds"] == pytest.approx(0.0)


def test_a3_resumed_flow_after_halt_accounts_for_initial_and_resumed_running_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    launcher = StubLauncher()
    loop = TableModeLoop(tmp_path, monkeypatch, launcher)
    loop.cards.append(LAUNCH_READY_CARD)
    loop.run(3)
    slot_state_path(tmp_path / "state", "slot-1").write_text(json.dumps({"status": "halted"}), encoding="utf-8")
    loop.now += LOOP_POLL_SECONDS
    loop.run(1, "--once")
    slot_state_path(tmp_path / "state", "slot-1").unlink()
    loop.now += LOOP_POLL_SECONDS
    loop.run(3)
    slot_state_path(tmp_path / "state", "slot-1").write_text(json.dumps({"status": "parked"}), encoding="utf-8")
    loop.cards.clear()
    loop.now += LOOP_POLL_SECONDS
    loop.run(2)
    payload = _slot_metrics_json(
        capsys, tmp_path / "state" / METRICS_FILE, "--since", str(LOOP_START), "--until", str(loop.now)
    )
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is False
    assert slot["missing_seconds"] == pytest.approx(0.0)
    assert slot["running_seconds"] + slot["idle_seconds"] == pytest.approx(loop.now - LOOP_START)
    assert slot["running_seconds"] == pytest.approx(420.0)
    assert slot["idle_seconds"] == pytest.approx(60.0)


def test_a4_flow_still_running_at_window_end_reports_full_running_seconds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    loop.cards.append(LAUNCH_READY_CARD)
    loop.run(6)
    assert running_intervals(loop.state_dir)
    payload = _slot_metrics_json(
        capsys, loop.state_dir / METRICS_FILE, "--since", str(LOOP_START), "--until", str(loop.now)
    )
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is False
    assert slot["running_seconds"] == pytest.approx(300.0)
    assert slot["missing_seconds"] == pytest.approx(0.0)


def test_a5_since_and_until_cut_through_running_and_idle_intervals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    loop.between_passes = [lambda: None, lambda: loop.cards.append(LAUNCH_READY_CARD)]
    loop.run(6)
    payload = _slot_metrics_json(
        capsys,
        loop.state_dir / METRICS_FILE,
        "--since",
        str(LOOP_START + 30.0),
        "--until",
        str(LOOP_START + 240.0),
    )
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is False
    assert slot["idle_seconds"] == pytest.approx(90.0)
    assert slot["running_seconds"] == pytest.approx(120.0)
    assert slot["missing_seconds"] == pytest.approx(0.0)


def test_a6_no_orchestrator_gap_while_flow_running_is_counted_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    loop.cards.append(LAUNCH_READY_CARD)
    loop.run(2)
    loop.now += 1000.0
    loop.run(2)
    payload = _slot_metrics_json(
        capsys, loop.state_dir / METRICS_FILE, "--since", str(LOOP_START), "--until", str(loop.now)
    )
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is False
    assert slot["running_seconds"] == pytest.approx(120.0)
    assert slot["no_orchestrator_seconds"] == pytest.approx(1000.0)
    assert slot["idle_seconds"] == pytest.approx(0.0)
    assert slot["missing_seconds"] == pytest.approx(0.0)
    assert slot["running_seconds"] + slot["idle_seconds"] + slot["no_orchestrator_seconds"] == pytest.approx(
        loop.now - LOOP_START
    )


def test_c1_budget_parked_card_is_not_queue_empty_while_empty_queue_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    loop.cards.append(LAUNCH_READY_CARD)
    loop.run(1, "--once")
    (loop.state_dir / BUDGETS_FILE).write_text(json.dumps([{"stage": "flow", "max_tokens": 1000}]), encoding="utf-8")
    slot_state_path(loop.state_dir, "slot-1").write_text(
        json.dumps({"status": "parked", "tokens_in": 600, "tokens_out": 600}), encoding="utf-8"
    )
    loop.now += LOOP_POLL_SECONDS
    loop.run(2)
    assert idle_intervals(loop.state_dir)[-1][3] == ALL_CARDS_PARKED
    loop.cards.clear()
    loop.now += LOOP_POLL_SECONDS
    loop.run(2)
    assert idle_intervals(loop.state_dir)[-1][3] == "queue_empty"


@pytest.mark.parametrize("reverse_order", [False, True], ids=["blocked_first", "overlap_first"])
def test_c2_blocked_and_overlapping_cards_give_same_documented_cause_in_both_orders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reverse_order: bool
) -> None:
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    blocked: dict[str, object] = {"entry_id": "41", "files": ["pkg/b.py"], "launch_ready": True, "blocked_by": ["I-9"]}
    overlapping: dict[str, object] = {"entry_id": "42", "files": ["pkg/a.py"], "launch_ready": True}
    loop.cards.extend([overlapping, blocked] if reverse_order else [blocked, overlapping])
    loop.seams["read_open_pr_files"] = lambda: frozenset({"pkg/a.py"})
    loop.run(2)
    assert idle_intervals(loop.state_dir) == [("slot-1", LOOP_START, LOOP_START + LOOP_POLL_SECONDS, OVERLAP_OPEN_PR)]


def test_e1_legacy_log_keeps_attempt_totals_and_reports_unrecorded_running_as_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log_path = tmp_path / METRICS_FILE
    log = StageMetricsLog(log_path)
    log.record(
        StageAttempt("slot-1", "card-x", "flow", "codex", "gpt-5", 0.0, 100.0, "ok", tokens_in=50, tokens_out=25)
    )
    log.record(SlotIdleInterval("slot-1", 100.0, 160.0, "queue_empty"))
    payload = _slot_metrics_json(capsys, log_path, "--since", "0.0", "--until", "160.0")
    assert payload["per_slot"]["slot-1"]["attempts"] == 1
    assert payload["per_slot"]["slot-1"]["seconds"] == pytest.approx(100.0)
    assert payload["per_agent_model"]["codex/gpt-5"]["tokens_in"] == 50
    assert payload["per_card"]["card-x"]["tokens_out"] == 25
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is True
    assert slot["idle_seconds"] == pytest.approx(60.0)
    assert slot["running_seconds"] == pytest.approx(0.0)
    assert slot["missing_seconds"] == pytest.approx(100.0)
    text = _slot_metrics_text(capsys, log_path, "--since", "0.0", "--until", "160.0")
    assert "slot time slot-1: running 0.0, idle 60.0, no_orchestrator 0.0, missing 100.0" in text
    assert "incomplete log: missing seconds 100.0, malformed lines 0" in text


@pytest.mark.parametrize(
    ("mode", "restart"),
    [("sleep", False), ("forward_step", False), ("forward_step", True)],
    ids=["host_sleep", "forward_step_3600", "forward_step_3600_restart"],
)
def test_f1_after_sleep_or_forward_step_last_wall_hour_reads_3600s_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str, restart: bool
) -> None:
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    loop.cards.append(LAUNCH_READY_CARD)
    loop.run(2)
    if mode == "sleep":
        loop.now += 3600.0
    else:
        loop.step_wall_clock(3600.0)
    active = TableModeLoop(tmp_path, monkeypatch, StubLauncher()) if restart else loop
    if restart:
        active.now = loop.now + LOOP_POLL_SECONDS
        active.monotonic = loop.monotonic + LOOP_POLL_SECONDS
        active.cards.append(LAUNCH_READY_CARD)
    else:
        active.now += LOOP_POLL_SECONDS
    wall_hour_start = active.now
    active.run(61)
    payload = _slot_metrics_json(
        capsys, loop.state_dir / METRICS_FILE, "--since", str(wall_hour_start), "--until", str(active.now)
    )
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is False
    assert slot["running_seconds"] == pytest.approx(3600.0, abs=LOOP_POLL_SECONDS)
    assert slot["missing_seconds"] == pytest.approx(0.0)


def test_f2_two_hour_host_sleep_with_no_bounds_reports_full_elapsed_wall_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    loop.run(2)
    loop.now += 7200.0
    loop.run(2)
    payload = _slot_metrics_json(capsys, loop.state_dir / METRICS_FILE, now=loop.now)
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is False
    assert payload["slot_time"]["window_seconds"] == pytest.approx(7320.0)
    assert slot["no_orchestrator_seconds"] == pytest.approx(7200.0)
    assert slot["idle_seconds"] == pytest.approx(120.0)
    assert slot["missing_seconds"] == pytest.approx(0.0)


@pytest.mark.parametrize("restart", [False, True], ids=["single_process", "across_restart"])
def test_f3_backward_step_3600s_reports_540s_running_and_600s_until_now_matches_elapsed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], restart: bool
) -> None:
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    loop.run(2)
    loop.step_wall_clock(-3600.0)
    active = TableModeLoop(tmp_path, monkeypatch, StubLauncher()) if restart else loop
    if restart:
        active.now = loop.now + LOOP_POLL_SECONDS
        active.monotonic = loop.monotonic + LOOP_POLL_SECONDS
    else:
        active.now += LOOP_POLL_SECONDS
    active.cards.append(LAUNCH_READY_CARD)
    flow_start = active.now
    active.run(10)
    payload = _slot_metrics_json(
        capsys, loop.state_dir / METRICS_FILE, "--since", str(flow_start), "--until", str(active.now)
    )
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is False
    assert slot["running_seconds"] == pytest.approx(540.0)
    assert slot["missing_seconds"] == pytest.approx(0.0)
    active.step_wall_clock(-600.0)
    active.now += LOOP_POLL_SECONDS
    active.run(2)
    until_now = _slot_metrics_json(capsys, loop.state_dir / METRICS_FILE, "--until", str(active.now))
    assert until_now["slot_time"]["incomplete"] is False
    assert until_now["slot_time"]["window_seconds"] == pytest.approx(780.0)


def test_f4_disabled_late_enabled_and_draining_slot_report_complete_and_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    loop.use_slots({"slot_id": "slot-1", "enabled": True}, {"slot_id": "slot-2", "enabled": False})
    loop.cards.append(LAUNCH_READY_CARD)
    loop.run(3)
    loop.use_slots(
        {"slot_id": "slot-1", "enabled": False},
        {"slot_id": "slot-2", "enabled": True},
        {"slot_id": "slot-3", "enabled": True},
    )
    loop.now += LOOP_POLL_SECONDS
    loop.run(3)
    payload = _slot_metrics_json(
        capsys, loop.state_dir / METRICS_FILE, "--since", str(LOOP_START), "--until", str(loop.now)
    )
    assert payload["slot_time"]["incomplete"] is True
    per_slot = payload["slot_time"]["per_slot"]
    assert per_slot["slot-1"]["running_seconds"] == pytest.approx(300.0)
    assert per_slot["slot-1"]["missing_seconds"] == pytest.approx(0.0)
    assert per_slot["slot-2"]["idle_seconds"] == pytest.approx(120.0)
    assert per_slot["slot-2"]["missing_seconds"] == pytest.approx(0.0)
    assert per_slot["slot-3"]["idle_seconds"] == pytest.approx(120.0)
    assert per_slot["slot-3"]["missing_seconds"] == pytest.approx(180.0)
    late_entries = [e for e in payload["slot_time"]["unaccounted"] if e["kind"] == "slot_recorded_late"]
    assert len(late_entries) == 1
    assert late_entries[0]["slot_id"] == "slot-3"
    assert late_entries[0]["recorded_from"] == pytest.approx(LOOP_START + 180.0)


def test_f5_pass_with_no_flow_exit_does_not_read_metrics_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reads = {"count": 0}
    original_read_log = StageMetricsLog.read_log

    def spy_read_log(self: StageMetricsLog) -> Any:
        if self._path.name == METRICS_FILE:
            reads["count"] += 1
        return original_read_log(self)

    monkeypatch.setattr(StageMetricsLog, "read_log", spy_read_log)
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    loop.run(3)
    loop.cards.append(LAUNCH_READY_CARD)
    loop.now += LOOP_POLL_SECONDS
    loop.run(3)
    assert reads["count"] == 0


def test_g1_sleep_counting_clock_selects_platform_clock_and_none_reads_missing_after_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    linux_mod = types.SimpleNamespace(CLOCK_BOOTTIME=7, clock_gettime=lambda cid: 111.0 if cid == 7 else 0.0)
    darwin_raw = types.SimpleNamespace(
        CLOCK_MONOTONIC_RAW=4, CLOCK_MONOTONIC=6, clock_gettime=lambda cid: 222.0 if cid == 4 else 333.0
    )
    darwin_mono = types.SimpleNamespace(CLOCK_MONOTONIC=6, clock_gettime=lambda cid: 333.0 if cid == 6 else 0.0)
    empty_mod = types.SimpleNamespace(monotonic=lambda: 999.0)
    linux_clock = sleep_counting_clock("linux", linux_mod)
    darwin_raw_clock = sleep_counting_clock("darwin", darwin_raw)
    darwin_mono_clock = sleep_counting_clock("darwin", darwin_mono)
    assert linux_clock is not None and linux_clock() == 111.0
    assert darwin_raw_clock is not None and darwin_raw_clock() == 222.0
    assert darwin_mono_clock is not None and darwin_mono_clock() == 333.0
    assert sleep_counting_clock("linux", empty_mod) is None
    assert sleep_counting_clock("darwin", empty_mod) is None
    assert sleep_counting_clock("freebsd", linux_mod) is None
    loop = ThreeClockLoop(tmp_path, monkeypatch, StubLauncher())
    loop.simulate_platform("none")
    loop.run(2)
    loop.advance(600.0)
    loop.run(2)
    payload = loop.slot_metrics_json(capsys)
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is True
    assert slot["missing_seconds"] == pytest.approx(600.0)
    assert slot["no_orchestrator_seconds"] == pytest.approx(0.0)


@pytest.mark.parametrize("use_raw", [True, False], ids=["monotonic_raw", "monotonic"])
def test_g2_macos_two_hour_sleep_in_running_orchestrator_keeps_earlier_hour_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], use_raw: bool
) -> None:
    loop = ThreeClockLoop(tmp_path, monkeypatch, StubLauncher())
    loop.simulate_platform("darwin", with_boot_id="mac-boot-1", use_raw=use_raw)
    loop.cards.append(LAUNCH_READY_CARD)
    loop.between_passes = [lambda: None] * 12 + [lambda: loop.sleep_host(7200.0)]
    loop.run(15, "--poll-seconds", "300")
    before_sleep = loop.slot_metrics_json(capsys, "--since", str(LOOP_START), "--until", str(LOOP_START + 3600.0))
    before_slot = before_sleep["slot_time"]["per_slot"]["slot-1"]
    assert before_sleep["slot_time"]["incomplete"] is False
    assert before_slot["running_seconds"] == pytest.approx(3600.0)
    assert before_slot["missing_seconds"] == pytest.approx(0.0)
    full = loop.slot_metrics_json(capsys)
    full_slot = full["slot_time"]["per_slot"]["slot-1"]
    assert full["slot_time"]["incomplete"] is False
    assert full_slot["no_orchestrator_seconds"] == pytest.approx(7500.0, abs=300.0)
    assert full_slot["missing_seconds"] == pytest.approx(0.0)
    assert full_slot["running_seconds"] + full_slot["no_orchestrator_seconds"] == pytest.approx(
        full["slot_time"]["window_seconds"]
    )


def test_g3_macos_forward_step_3600s_at_restart_does_not_inflate_window_or_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    loop = ThreeClockLoop(tmp_path, monkeypatch, StubLauncher())
    loop.simulate_platform("darwin", with_boot_id="mac-boot-1")
    loop.cards.append(LAUNCH_READY_CARD)
    loop.run(13, "--poll-seconds", "300")
    loop.advance(60.0)
    loop.step_wall_clock(3600.0)
    restarted = ThreeClockLoop(tmp_path, monkeypatch, StubLauncher())
    restarted.simulate_platform("darwin", with_boot_id="mac-boot-1")
    restarted._now = loop.now
    restarted.sleep_clock = loop.sleep_clock
    restarted.uptime_clock = loop.uptime_clock
    restarted.cards.append(LAUNCH_READY_CARD)
    restarted.run(12, "--poll-seconds", "300")
    payload = restarted.slot_metrics_json(capsys)
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is False
    assert payload["slot_time"]["window_seconds"] == pytest.approx(6960.0, abs=300.0)
    assert slot["no_orchestrator_seconds"] == pytest.approx(0.0)
    assert slot["missing_seconds"] == pytest.approx(0.0)
    assert slot["running_seconds"] == pytest.approx(payload["slot_time"]["window_seconds"])


def test_g4_no_boot_id_backward_step_3600s_at_restart_preserves_window_and_marks_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    loop = ThreeClockLoop(tmp_path, monkeypatch, StubLauncher())
    loop.simulate_platform("linux", with_boot_id=None)
    loop.run(13, "--poll-seconds", "300")
    loop.advance(60.0)
    loop.step_wall_clock(-3600.0)
    restarted = ThreeClockLoop(tmp_path, monkeypatch, StubLauncher())
    restarted.simulate_platform("linux", with_boot_id=None)
    restarted._now = loop.now
    restarted.sleep_clock = loop.sleep_clock
    restarted.uptime_clock = loop.uptime_clock
    restarted.run(13, "--poll-seconds", "300")
    payload = restarted.slot_metrics_json(capsys)
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is True
    assert payload["slot_time"]["window_seconds"] == pytest.approx(7260.0, abs=300.0)
    assert slot["missing_seconds"] == pytest.approx(60.0)
    assert slot["idle_seconds"] == pytest.approx(7200.0)
    assert slot["idle_seconds"] + slot["missing_seconds"] == pytest.approx(slot["window_seconds"])


def test_g5_disabled_slot_across_one_hour_downtime_is_not_no_orchestrator_or_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    loop = ThreeClockLoop(tmp_path, monkeypatch, StubLauncher())
    loop.simulate_platform("linux", with_boot_id="boot-1")
    loop.use_slots({"slot_id": "slot-1", "enabled": True}, {"slot_id": "slot-2", "enabled": False})
    loop.run(2)
    loop.advance(3660.0)
    loop.use_slots({"slot_id": "slot-1", "enabled": True}, {"slot_id": "slot-2", "enabled": True})
    loop.run(2)
    payload = loop.slot_metrics_json(capsys)
    assert payload["slot_time"]["incomplete"] is False
    slot_2 = payload["slot_time"]["per_slot"]["slot-2"]
    assert slot_2["no_orchestrator_seconds"] == pytest.approx(0.0)
    assert slot_2["missing_seconds"] == pytest.approx(0.0)
    assert slot_2["idle_seconds"] == pytest.approx(60.0)


def _carry_clocks(src: ThreeClockLoop, dst: ThreeClockLoop) -> None:
    dst._now = src.now
    dst.sleep_clock = src.sleep_clock
    dst.uptime_clock = src.uptime_clock


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_j_24h_eight_slot_simulation_sums_to_window_on_both_platforms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], platform: str
) -> None:
    poll = 600.0
    slots = tuple({"slot_id": f"slot-{i}", "enabled": True} for i in range(1, 9))
    cards = [{"entry_id": str(i), "files": [f"pkg/f{i}.py"], "launch_ready": True} for i in range(1, 5)]
    loop = ThreeClockLoop(tmp_path, monkeypatch, StubLauncher())
    loop.simulate_platform(platform, with_boot_id=f"{platform}-boot-1")
    loop.use_slots(*slots)
    loop.cards.extend(cards)
    loop.between_passes = [lambda: None] * 10 + [lambda: loop.sleep_host(7200.0)]
    loop.run(37, "--poll-seconds", str(int(poll)))
    loop.advance(poll)
    loop.step_wall_clock(3600.0)
    part2 = ThreeClockLoop(tmp_path, monkeypatch, StubLauncher())
    part2.simulate_platform(platform, with_boot_id=f"{platform}-boot-1")
    _carry_clocks(loop, part2)
    part2.use_slots(*slots)
    part2.cards.extend(cards)
    part2.between_passes = [lambda: None] * 10 + [lambda: part2.step_wall_clock(-3600.0)]
    part2.run(50, "--poll-seconds", str(int(poll)))
    part2.advance(poll)
    part3 = ThreeClockLoop(tmp_path, monkeypatch, StubLauncher())
    part3.simulate_platform(platform, with_boot_id=f"{platform}-boot-1")
    _carry_clocks(part2, part3)
    part3.use_slots(*slots)
    part3.cards.extend(cards)
    part3.run(46, "--poll-seconds", str(int(poll)))
    payload = part3.slot_metrics_json(capsys)
    assert payload["slot_time"]["incomplete"] is False
    assert payload["slot_time"]["window_seconds"] == pytest.approx(86_400.0, abs=poll)
    per_slot = payload["slot_time"]["per_slot"]
    assert set(per_slot) == {f"slot-{i}" for i in range(1, 9)}
    for totals in per_slot.values():
        total = (
            totals["idle_seconds"]
            + totals["running_seconds"]
            + totals["no_orchestrator_seconds"]
            + totals["missing_seconds"]
        )
        assert total == pytest.approx(totals["window_seconds"], abs=1e-6)
        assert totals["window_seconds"] == pytest.approx(86_400.0, abs=poll)
        assert totals["missing_seconds"] == pytest.approx(0.0)
