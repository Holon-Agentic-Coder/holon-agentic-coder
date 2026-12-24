from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor.cli import build_parser
from sandbox_executor.cli.commands import watch_slots
from sandbox_executor.orchestration import SlotTableError

SECRET_VALUE = "ghp_super_secret_value"
PAYLOAD = {
    "slots": [
        {"slot_id": "slot-1", "state": "running", "entry_id": "card-1", "runner_class": "local"},
        {"slot_id": "slot-2", "state": "open", "entry_id": "", "runner_class": "hosted"},
    ],
    "queue": [{"entry_id": "card-2", "pick_class": "launch_ready", "reason": "waiting"}],
}


def _write_table(tmp_path: Path, rows: list[dict[str, object]] | None = None) -> Path:
    path = tmp_path / "slots.json"
    default = [
        {"slot_id": "slot-1", "agent": "a", "model": "m", "runner_class": "local", "env_var_names": [], "enabled": True}
    ]
    path.write_text(json.dumps(rows if rows is not None else default), encoding="utf-8")
    return path


class HubAbsentListener:
    def __init__(self, hub: object = None, repo: str | None = None) -> None:
        self.repo = repo

    def wait(self, seconds: float, sleep: Callable[[float], None]) -> bool:
        sleep(seconds)
        return False


class _RecordingOrchestrator:
    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs
        self.passes = 0

    def run_pass(self) -> dict[str, object]:
        self.passes += 1
        return PAYLOAD


@pytest.fixture
def recording(monkeypatch: pytest.MonkeyPatch) -> list[_RecordingOrchestrator]:
    built: list[_RecordingOrchestrator] = []

    def build(**kwargs: object) -> _RecordingOrchestrator:
        orchestrator = _RecordingOrchestrator(**kwargs)
        built.append(orchestrator)
        return orchestrator

    monkeypatch.setattr(watch_slots, "SlotOrchestrator", build)
    monkeypatch.setattr(watch_slots, "PushWakeListener", HubAbsentListener)
    monkeypatch.setattr(watch_slots, "time", type("Clock", (), {"sleep": staticmethod(lambda seconds: None)})())
    return built


def _run_cli(argv: list[str]) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args._run(args)


def test_the_parser_accepts_the_table_mode_options() -> None:
    args = build_parser().parse_args(
        ["watch-slots", "--slot-table", "slots.json", "--state-dir", "state", "--grace-seconds", "12", "--status"]
    )
    assert args.slot_table == "slots.json"
    assert args.state_dir == "state"
    assert args.grace_seconds == 12.0
    assert args.status is True


def test_table_mode_runs_one_pass_with_defaults_derived_from_the_table_directory(
    tmp_path: Path, recording: list[_RecordingOrchestrator], capsys: pytest.CaptureFixture[str]
) -> None:
    table = _write_table(tmp_path)
    rc = _run_cli(["watch-slots", "--slot-table", str(table), "--once"])
    assert rc == 0
    assert len(recording) == 1
    assert recording[0].kwargs["state_dir"] == tmp_path / "slot-state"
    assert recording[0].kwargs["lease_dir"] == tmp_path / "slot-leases"
    assert recording[0].kwargs["grace_seconds"] == 30.0
    assert "slot-1: running (card-1)" in capsys.readouterr().out


def test_status_with_json_prints_the_payload_shape_without_running_a_pass(
    tmp_path: Path,
    recording: list[_RecordingOrchestrator],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(watch_slots, "SlotStatusReader", lambda **kwargs: SimpleNamespace(read_status=lambda: PAYLOAD))
    table = _write_table(tmp_path)
    rc = _run_cli(["watch-slots", "--slot-table", str(table), "--status", "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == PAYLOAD
    assert recording == []


def test_watch_mode_keeps_running_passes_until_stopped(
    tmp_path: Path, recording: list[_RecordingOrchestrator], monkeypatch: pytest.MonkeyPatch
) -> None:
    sleeps: list[float] = []

    class _StopClock:
        @staticmethod
        def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) >= 2:
                raise KeyboardInterrupt

    monkeypatch.setattr(watch_slots, "time", _StopClock())
    table = _write_table(tmp_path)
    with pytest.raises(KeyboardInterrupt):
        _run_cli(["watch-slots", "--slot-table", str(table)])
    assert recording[0].passes == 2
    assert sleeps == [watch_slots._POLL_SECONDS, watch_slots._POLL_SECONDS]


def test_a_malformed_table_is_refused_with_a_watch_slots_message(tmp_path: Path) -> None:
    path = tmp_path / "slots.json"
    path.write_text(json.dumps([{"slot_id": "bad/../escape"}]), encoding="utf-8")
    with pytest.raises(SystemExit) as exit_info:
        _run_cli(["watch-slots", "--slot-table", str(path)])
    assert "watch-slots:" in str(exit_info.value)
    assert "bad/../escape" in str(exit_info.value)


def test_a_table_corrupted_after_startup_exits_with_the_watch_slots_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    table = _write_table(tmp_path)
    passes = {"count": 0}

    class _CorruptingOrchestrator:
        def __init__(self, **kwargs: object) -> None:
            pass

        def run_pass(self) -> dict[str, object]:
            passes["count"] += 1
            if passes["count"] > 1:
                raise SlotTableError("slot table: is not valid JSON")
            return PAYLOAD

    monkeypatch.setattr(watch_slots, "SlotOrchestrator", _CorruptingOrchestrator)
    monkeypatch.setattr(watch_slots, "PushWakeListener", HubAbsentListener)
    monkeypatch.setattr(watch_slots, "time", type("Clock", (), {"sleep": staticmethod(lambda seconds: None)})())
    with pytest.raises(SystemExit) as exit_info:
        _run_cli(["watch-slots", "--slot-table", str(table)])
    assert "watch-slots:" in str(exit_info.value)


def test_neither_queue_nor_table_errors_with_a_clear_message(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        _run_cli(["watch-slots"])
    assert "one of --queue or --slot-table is required" in str(exit_info.value)


def test_env_values_never_leak_into_table_mode_output(
    tmp_path: Path,
    recording: list[_RecordingOrchestrator],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RUNNER_TOKEN", SECRET_VALUE)
    table = _write_table(tmp_path)
    _run_cli(["watch-slots", "--slot-table", str(table), "--status", "--json"])
    output = capsys.readouterr().out
    assert SECRET_VALUE not in output
    ledger_path = tmp_path / "slot-state" / "launch-ledger.jsonl"
    assert not ledger_path.exists() or SECRET_VALUE not in ledger_path.read_text(encoding="utf-8")


def test_the_legacy_queue_path_is_unchanged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    queue_path = tmp_path / "queue.json"
    queue_path.write_text(json.dumps([{"slot_id": "slot-1", "files": ["a.py"]}]), encoding="utf-8")
    launched = SimpleNamespace(run=lambda command, check: SimpleNamespace(returncode=0))
    monkeypatch.setattr(watch_slots, "subprocess", launched)
    rc = _run_cli(
        [
            "watch-slots",
            "--queue",
            str(queue_path),
            "--cap",
            "1",
            "--lease-dir",
            str(tmp_path / "leases"),
            "--once",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == [{"slot_id": "slot-1", "status": "launched", "detail": ""}]


def test_the_slot_table_error_type_is_the_orchestration_one(tmp_path: Path) -> None:
    assert issubclass(SlotTableError, ValueError)
