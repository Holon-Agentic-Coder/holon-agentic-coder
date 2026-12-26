from __future__ import annotations

import json
import types
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import cli
from sandbox_executor.cli.commands import slot_metrics, watch_slots_time
from sandbox_executor.orchestration import slot_running_time
from sandbox_executor.orchestration.slot_launcher import FlowLauncher
from sandbox_executor.orchestration.slot_stage_budgets import METRICS_FILE
from tests.orchestration.slot_rigs import LOOP_START, TableModeLoop


class ThreeClockLoop(TableModeLoop):
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, launcher: FlowLauncher) -> None:
        self.sleep_clock = LOOP_START
        self.uptime_clock = LOOP_START
        self._boot_id: str | None = "boot-1"
        self._monkeypatch = monkeypatch
        super().__init__(tmp_path, monkeypatch, launcher)

    @property
    def now(self) -> float:
        return self._now

    @now.setter
    def now(self, value: float) -> None:
        delta = value - self._now
        self._now = value
        self.sleep_clock += delta
        self.uptime_clock += delta

    @property
    def monotonic(self) -> float:
        return self.sleep_clock

    @monotonic.setter
    def monotonic(self, value: float) -> None:
        self.sleep_clock = value

    def advance(self, seconds: float) -> None:
        self._now += seconds
        self.sleep_clock += seconds
        self.uptime_clock += seconds

    def sleep_host(self, seconds: float) -> None:
        self._now += seconds
        self.sleep_clock += seconds

    def reboot_host(self, outage_seconds: float, new_uptime: float, new_boot_id: str | None) -> None:
        self._now += outage_seconds
        self.sleep_clock = new_uptime
        self.uptime_clock = new_uptime
        self._boot_id = new_boot_id

    def simulate_platform(self, platform: str, *, with_boot_id: str | None = None, use_raw: bool = True) -> None:
        self._boot_id = with_boot_id
        ns: dict[str, Any] = {"monotonic": lambda: self.uptime_clock}
        if platform.startswith("linux"):
            ns["CLOCK_BOOTTIME"] = 7
            ns["clock_gettime"] = lambda cid: self.sleep_clock if cid == 7 else self.uptime_clock
        elif platform == "darwin":
            if use_raw:
                ns["CLOCK_MONOTONIC_RAW"] = 4
            ns["CLOCK_MONOTONIC"] = 6
            ns["clock_gettime"] = lambda cid: self.sleep_clock if cid in (4, 6) else self.uptime_clock
        fake_time = types.SimpleNamespace(**ns)

        def wall_fn() -> float:
            return self.now

        real_select = slot_running_time.sleep_counting_clock
        self._monkeypatch.setattr(watch_slots_time, "_DEFAULT_WALL_CLOCK", wall_fn)
        self._monkeypatch.setattr(watch_slots_time, "sleep_counting_clock", lambda: real_select(platform, fake_time))
        self._monkeypatch.setattr(slot_running_time, "current_boot_id", lambda platform=None: self._boot_id)
        self.seams["now"] = wall_fn
        self.seams["monotonic"] = None

    def slot_metrics_json(
        self, capsys: pytest.CaptureFixture[str], *extra: str, now: float | None = None
    ) -> dict[str, Any]:
        capsys.readouterr()
        args = cli.build_parser().parse_args(
            ["slot-metrics", "--log", str(self.state_dir / METRICS_FILE), "--json", *extra]
        )
        present = self.now if now is None else now
        assert slot_metrics.run(args, now=lambda: present) == 0
        return json.loads(capsys.readouterr().out)

    def slot_metrics_text(self, capsys: pytest.CaptureFixture[str], *extra: str, now: float | None = None) -> str:
        capsys.readouterr()
        args = cli.build_parser().parse_args(["slot-metrics", "--log", str(self.state_dir / METRICS_FILE), *extra])
        present = self.now if now is None else now
        assert slot_metrics.run(args, now=lambda: present) == 0
        return capsys.readouterr().out
