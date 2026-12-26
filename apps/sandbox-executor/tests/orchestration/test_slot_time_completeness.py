from __future__ import annotations

import json
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import cli
from sandbox_executor.cli.commands import slot_metrics
from sandbox_executor.orchestration.launch_ledger import LaunchLedger
from sandbox_executor.orchestration.metrics_summary import summarise
from sandbox_executor.orchestration.slot_idle_time import SlotIdleTime, SlotPass, record_slot_pass
from sandbox_executor.orchestration.slot_running_time import ClockSource
from sandbox_executor.orchestration.slot_stage_budgets import METRICS_FILE
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.stage_metrics import (
    ALLOWED_GAP_FIELD,
    CLOCK_NOISE_TOLERANCE_SECONDS,
    CLOCK_STEP_FIELD,
    DEFAULT_ALLOWED_SILENCE_SECONDS,
    OrchestratorGap,
    SlotIdleInterval,
    StageAttempt,
    StageMetricsLog,
)
from tests.orchestration.slot_rigs import LEDGER_FILE, LOOP_POLL_SECONDS, LOOP_START, SLOT_A
from tests.orchestration.slot_time_rigs import ThreeClockLoop
from tests.orchestration.test_slot_orchestrator_card_moves import StubLauncher

_BASE_WALL = 1_700_000_000.123456
_BASE_MONO = 50_000.654321


@dataclass
class _NoisyClockPair:
    wall: float = _BASE_WALL
    mono: float = _BASE_MONO
    drift_per_pass: float = 0.000_137
    read_jitter: float = 0.000_041
    _reads: int = 0

    def read_wall(self) -> float:
        self._reads += 1
        return self.wall + (self._reads % 3) * self.read_jitter

    def read_mono(self) -> float:
        self._reads += 1
        return self.mono + ((self._reads + 1) % 3) * self.read_jitter

    def advance(self, seconds: float) -> None:
        self.wall += seconds + self.drift_per_pass
        self.mono += seconds

    def step_wall(self, delta: float) -> None:
        self.wall += delta

    def sleep_host(self, seconds: float) -> None:
        self.wall += seconds
        self.mono += seconds


def _eight_slots() -> tuple[SlotRow, ...]:
    return tuple(replace(SLOT_A, slot_id=f"slot-{i}") for i in range(1, 9))


def _run_noisy_passes(
    state_dir: Path,
    clocks: _NoisyClockPair,
    slots: tuple[SlotRow, ...],
    count: int,
    poll_seconds: float = 60.0,
) -> SlotIdleTime:
    ledger = LaunchLedger(state_dir / LEDGER_FILE)
    source = ClockSource(clocks.read_wall, clocks.read_mono, lambda: "boot-1")
    idle_time = SlotIdleTime(state_dir, poll_seconds, clocks.read_wall, clocks=source)
    idle_map = {row.slot_id: "queue_empty" for row in slots}
    for index in range(count):
        if index > 0:
            clocks.advance(poll_seconds)
        idle_time.begin_pass()
        record_slot_pass(ledger, idle_time, SlotPass(slots, {}, idle_map, (), {}), clocks.read_wall())
    return idle_time


def _cli_json(
    capsys: pytest.CaptureFixture[str], log_path: Path, *extra: str, now: float | None = None
) -> dict[str, Any]:
    capsys.readouterr()
    args = cli.build_parser().parse_args(["slot-metrics", "--log", str(log_path), "--json", *extra])
    assert slot_metrics.run(args, now=(None if now is None else (lambda: now))) == 0
    return json.loads(capsys.readouterr().out)


def _cli_text(capsys: pytest.CaptureFixture[str], log_path: Path, *extra: str, now: float | None = None) -> str:
    capsys.readouterr()
    args = cli.build_parser().parse_args(["slot-metrics", "--log", str(log_path), *extra])
    assert slot_metrics.run(args, now=(None if now is None else (lambda: now))) == 0
    return capsys.readouterr().out


def test_400_passes_over_8_slots_on_noisy_fractional_clocks_read_complete(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    clocks = _NoisyClockPair()
    slots = _eight_slots()
    _run_noisy_passes(tmp_path, clocks, slots, count=400, poll_seconds=60.0)
    log_path = tmp_path / METRICS_FILE
    rows = StageMetricsLog(log_path).rows()
    assert len(rows) == 399 * 8
    assert all(CLOCK_STEP_FIELD not in row for row in rows)
    assert all(row[ALLOWED_GAP_FIELD] == 180.0 for row in rows)
    payload = _cli_json(capsys, log_path, now=clocks.read_wall())
    slot_time = payload["slot_time"]
    assert slot_time["incomplete"] is False
    assert slot_time["unaccounted"] == []
    assert set(slot_time["per_slot"]) == {row.slot_id for row in slots}
    for totals in slot_time["per_slot"].values():
        assert totals["missing_seconds"] == 0.0


def test_real_gap_longer_than_one_pass_between_noisy_readings_reads_as_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    clocks = _NoisyClockPair()
    slots = _eight_slots()[:2]
    _run_noisy_passes(tmp_path, clocks, slots, count=10, poll_seconds=60.0)
    log_path = tmp_path / METRICS_FILE
    rows = StageMetricsLog(log_path).rows()
    slot2_rows = [r for r in rows if r.get("slot_id") == "slot-2"]
    dropped = slot2_rows[4]
    kept = [r for r in rows if r is not dropped]
    log_path.write_text("\n".join(json.dumps(r) for r in kept) + "\n", encoding="utf-8")
    payload = _cli_json(capsys, log_path, now=clocks.read_wall())
    text = _cli_text(capsys, log_path, now=clocks.read_wall())
    slot_time = payload["slot_time"]
    assert slot_time["incomplete"] is True
    assert slot_time["per_slot"]["slot-1"]["missing_seconds"] == 0.0
    assert slot_time["per_slot"]["slot-2"]["missing_seconds"] == pytest.approx(
        dropped["ended_at"] - dropped["started_at"], abs=0.01
    )
    gaps = [e for e in slot_time["unaccounted"] if e["kind"] == "slot_gap" and e["slot_id"] == "slot-2"]
    assert len(gaps) == 1
    assert gaps[0]["started_at"] == pytest.approx(dropped["started_at"])
    assert gaps[0]["ended_at"] == pytest.approx(dropped["ended_at"])
    assert "unaccounted slot slot-2:" in text
    assert f"{round(dropped['started_at'], 3)}..{round(dropped['ended_at'], 3)}" in text


def test_real_clock_steps_and_host_sleep_on_noisy_clocks_stay_complete(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    clocks = _NoisyClockPair()
    slots = _eight_slots()[:2]
    ledger = LaunchLedger(tmp_path / LEDGER_FILE)
    source = ClockSource(clocks.read_wall, clocks.read_mono, lambda: "boot-1")
    idle_time = SlotIdleTime(tmp_path, 60.0, clocks.read_wall, clocks=source)
    idle_map = {row.slot_id: "queue_empty" for row in slots}

    def tick(step: float = 0.0, sleep: float = 0.0) -> None:
        if sleep:
            clocks.sleep_host(sleep)
        else:
            clocks.advance(60.0)
        if step:
            clocks.step_wall(step)
        idle_time.begin_pass()
        record_slot_pass(ledger, idle_time, SlotPass(slots, {}, idle_map, (), {}), clocks.read_wall())

    idle_time.begin_pass()
    record_slot_pass(ledger, idle_time, SlotPass(slots, {}, idle_map, (), {}), clocks.read_wall())
    tick()
    tick(step=3600.0)
    tick()
    tick(step=-1800.0)
    tick()
    tick(sleep=600.0)
    tick()
    payload = _cli_json(capsys, tmp_path / METRICS_FILE, now=clocks.read_wall())
    slot_time = payload["slot_time"]
    assert slot_time["incomplete"] is False
    assert slot_time["unaccounted"] == []
    assert slot_time["no_orchestrator_seconds"] == pytest.approx(600.0, abs=1.0)
    for slot_id in ("slot-1", "slot-2"):
        assert slot_time["per_slot"][slot_id]["missing_seconds"] == 0.0


def test_slot_whose_first_rows_are_lost_is_incomplete_and_named(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    clocks = _NoisyClockPair(drift_per_pass=0.0, read_jitter=0.0)
    slots = _eight_slots()[:2]
    _run_noisy_passes(tmp_path, clocks, slots, count=6, poll_seconds=60.0)
    log_path = tmp_path / METRICS_FILE
    rows = StageMetricsLog(log_path).rows()
    slot2_rows = [r for r in rows if r.get("slot_id") == "slot-2"]
    lost = {id(r) for r in slot2_rows[:2]}
    kept = [r for r in rows if id(r) not in lost]
    log_path.write_text("\n".join(json.dumps(r) for r in kept) + "\n", encoding="utf-8")
    payload = _cli_json(capsys, log_path, now=clocks.read_wall())
    text = _cli_text(capsys, log_path, now=clocks.read_wall())
    slot_time = payload["slot_time"]
    assert slot_time["incomplete"] is True
    assert slot_time["per_slot"]["slot-1"]["missing_seconds"] == 0.0
    assert slot_time["per_slot"]["slot-2"]["missing_seconds"] == pytest.approx(120.0)
    late = [e for e in slot_time["unaccounted"] if e["kind"] == "slot_recorded_late"]
    assert len(late) == 1
    assert late[0]["slot_id"] == "slot-2"
    assert late[0]["recorded_from"] == pytest.approx(slot2_rows[2]["started_at"])
    assert "unaccounted slot slot-2: recorded from" in text


def test_slot_added_mid_run_is_incomplete_and_named_with_recorded_from(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    loop = ThreeClockLoop(tmp_path, monkeypatch, StubLauncher())
    loop.use_slots({"slot_id": "slot-1", "enabled": True})
    loop.run(3)
    added_at = loop.now + LOOP_POLL_SECONDS
    loop.use_slots({"slot_id": "slot-1", "enabled": True}, {"slot_id": "slot-2", "enabled": True})
    loop.advance(LOOP_POLL_SECONDS)
    loop.run(3)
    payload = loop.slot_metrics_json(capsys, "--since", str(LOOP_START), "--until", str(loop.now))
    text = loop.slot_metrics_text(capsys, "--since", str(LOOP_START), "--until", str(loop.now))
    slot_time = payload["slot_time"]
    assert slot_time["incomplete"] is True
    assert slot_time["per_slot"]["slot-1"]["missing_seconds"] == 0.0
    assert slot_time["per_slot"]["slot-2"]["missing_seconds"] == pytest.approx(added_at - LOOP_START)
    late = [e for e in slot_time["unaccounted"] if e["kind"] == "slot_recorded_late"]
    assert len(late) == 1
    assert late[0]["slot_id"] == "slot-2"
    assert late[0]["recorded_from"] == pytest.approx(added_at)
    assert f"unaccounted slot slot-2: recorded from {round(added_at, 3)}" in text


def test_orchestrator_stopped_before_window_end_with_until_is_incomplete_and_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    loop = ThreeClockLoop(tmp_path, monkeypatch, StubLauncher())
    loop.run(3)
    last_recorded = loop.now
    window_end = last_recorded + 300.0
    payload = loop.slot_metrics_json(capsys, "--since", str(LOOP_START), "--until", str(window_end))
    text = loop.slot_metrics_text(capsys, "--since", str(LOOP_START), "--until", str(window_end))
    slot_time = payload["slot_time"]
    assert slot_time["incomplete"] is True
    stopped = [e for e in slot_time["unaccounted"] if e["kind"] == "orchestrator_stopped"]
    assert len(stopped) == 1
    assert stopped[0]["started_at"] == pytest.approx(last_recorded)
    assert stopped[0]["ended_at"] == pytest.approx(window_end)
    assert f"unaccounted orchestrator stopped: {round(last_recorded, 3)}..{round(window_end, 3)}" in text


def test_orchestrator_stopped_without_until_compares_with_injected_now(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    loop = ThreeClockLoop(tmp_path, monkeypatch, StubLauncher())
    loop.run(3)
    last_recorded = loop.now
    stopped_now = last_recorded + 250.0
    payload = loop.slot_metrics_json(capsys, now=stopped_now)
    text = loop.slot_metrics_text(capsys, now=stopped_now)
    slot_time = payload["slot_time"]
    assert slot_time["incomplete"] is True
    stopped = [e for e in slot_time["unaccounted"] if e["kind"] == "orchestrator_stopped"]
    assert len(stopped) == 1
    assert stopped[0]["started_at"] == pytest.approx(last_recorded)
    assert stopped[0]["ended_at"] == pytest.approx(stopped_now)
    assert f"unaccounted orchestrator stopped: {round(last_recorded, 3)}..{round(stopped_now, 3)}" in text


def test_running_orchestrator_whose_next_pass_is_not_yet_due_reads_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    loop = ThreeClockLoop(tmp_path, monkeypatch, StubLauncher())
    loop.run(3)
    due_now = loop.now + 120.0
    payload = loop.slot_metrics_json(capsys, now=due_now)
    assert payload["slot_time"]["incomplete"] is False
    assert payload["slot_time"]["unaccounted"] == []
    assert payload["slot_time"]["per_slot"]["slot-1"]["missing_seconds"] == 0.0


def test_allowed_silence_uses_recorded_field_or_documented_default_and_preserves_legacy_totals(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    custom_path = tmp_path / "custom.jsonl"
    custom_log = StageMetricsLog(custom_path)
    custom_log.record(SlotIdleInterval("slot-1", 100.0, 130.0, "queue_empty", allowed_gap_seconds=60.0))
    assert _cli_json(capsys, custom_path, now=180.0)["slot_time"]["incomplete"] is False
    assert _cli_json(capsys, custom_path, now=200.0)["slot_time"]["incomplete"] is True

    legacy_path = tmp_path / "legacy.jsonl"
    legacy_log = StageMetricsLog(legacy_path)
    attempt = StageAttempt(
        "slot-1", "card-1", "flow", "codex", "gpt-5", 100.0, 160.0, "ok", tokens_in=40, tokens_out=20
    )
    legacy_log.record(attempt)
    legacy_log.record(SlotIdleInterval("slot-1", 160.0, 220.0, "queue_empty"))
    legacy_rows = legacy_log.rows()
    assert ALLOWED_GAP_FIELD not in legacy_rows[1]
    within_default = _cli_json(capsys, legacy_path, now=220.0 + DEFAULT_ALLOWED_SILENCE_SECONDS - 10.0)
    past_default = _cli_json(capsys, legacy_path, now=220.0 + DEFAULT_ALLOWED_SILENCE_SECONDS + 10.0)
    assert within_default["slot_time"]["incomplete"] is False
    assert past_default["slot_time"]["incomplete"] is True
    baseline = summarise(legacy_rows)
    for key in ("per_slot", "per_agent_model", "per_card", "slot_idle"):
        assert within_default[key] == baseline[key]
    assert CLOCK_NOISE_TOLERANCE_SECONDS == 0.5


def test_leading_orchestrator_gap_is_not_reported_as_slot_recorded_late(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    clean_path = tmp_path / "leading_gap_clean.jsonl"
    clean_log = StageMetricsLog(clean_path)
    clean_log.record(OrchestratorGap(100.0, 200.0))
    clean_log.record(SlotIdleInterval("slot-1", 200.0, 300.0, "queue_empty"))
    clean = _cli_json(capsys, clean_path, now=300.0)["slot_time"]
    assert clean["incomplete"] is False
    assert clean["unaccounted"] == []
    assert clean["no_orchestrator_seconds"] == pytest.approx(100.0)
    assert clean["per_slot"]["slot-1"]["missing_seconds"] == 0.0

    late_path = tmp_path / "leading_gap_late_slot.jsonl"
    late_log = StageMetricsLog(late_path)
    late_log.record(OrchestratorGap(100.0, 150.0))
    late_log.record(SlotIdleInterval("slot-1", 150.0, 300.0, "queue_empty"))
    late_log.record(SlotIdleInterval("slot-2", 200.0, 300.0, "queue_empty"))
    late = _cli_json(capsys, late_path, now=300.0)["slot_time"]
    assert late["incomplete"] is True
    assert late["per_slot"]["slot-1"]["missing_seconds"] == 0.0
    assert late["per_slot"]["slot-2"]["missing_seconds"] == pytest.approx(50.0)
    assert late["unaccounted"] == [
        {
            "kind": "slot_recorded_late",
            "started_at": 150.0,
            "ended_at": 200.0,
            "seconds": 50.0,
            "slot_id": "slot-2",
            "recorded_from": 200.0,
        }
    ]
