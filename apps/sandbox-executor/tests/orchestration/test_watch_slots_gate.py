from __future__ import annotations

import json
from pathlib import Path

import pytest
from sandbox_executor.cli import build_parser
from sandbox_executor.cli.commands import watch_slots
from sandbox_executor.orchestration.slot_gate import GATE_FILE_NAME, close_all_slots

STUB_PAYLOAD = {
    "slots": [{"slot_id": "slot-1", "state": "open", "entry_id": "", "runner_class": "local"}],
    "queue": [],
}


def _write_table(tmp_path: Path) -> Path:
    path = tmp_path / "slots.json"
    rows = [
        {"slot_id": slot_id, "agent": "a", "model": "m", "runner_class": "local", "env_var_names": []}
        for slot_id in ("slot-1", "slot-2")
    ]
    path.write_text(json.dumps(rows), encoding="utf-8")
    return path


def _run_cli(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    return args._run(args)


def _gate(state_dir: Path) -> dict[str, object]:
    return json.loads((state_dir / GATE_FILE_NAME).read_text(encoding="utf-8"))


@pytest.fixture
def no_orchestrator(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(**kwargs: object) -> None:
        pytest.fail("no orchestrator may be built for --close or --open")

    monkeypatch.setattr(watch_slots, "SlotOrchestrator", refuse)


def _stub_orchestrator(monkeypatch: pytest.MonkeyPatch, payload: dict[str, object]) -> None:
    stub = type("StubOrchestrator", (), {"run_pass": lambda self: payload})
    monkeypatch.setattr(watch_slots, "SlotOrchestrator", lambda **kwargs: stub())


def test_the_parser_accepts_repeated_close_and_open_options() -> None:
    args = build_parser().parse_args(
        ["watch-slots", "--slot-table", "slots.json", "--close", "a", "--close", "b", "--open", "all"]
    )
    assert args.close_slots == ["a", "b"]
    assert args.open_slots == ["all"]


@pytest.mark.usefixtures("no_orchestrator")
def test_closing_and_opening_a_named_slot_writes_and_clears_the_gate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    table = _write_table(tmp_path)
    state_dir = tmp_path / "custom-state"
    assert (
        _run_cli(["watch-slots", "--slot-table", str(table), "--state-dir", str(state_dir), "--close", "slot-1"]) == 0
    )
    assert _gate(state_dir) == {"closed": ["slot-1"], "all": False}
    assert capsys.readouterr().out == "closed: slot-1\n"
    assert _run_cli(["watch-slots", "--slot-table", str(table), "--state-dir", str(state_dir), "--open", "slot-1"]) == 0
    assert _gate(state_dir) == {"closed": [], "all": False}
    assert capsys.readouterr().out == "all slots open\n"


@pytest.mark.usefixtures("no_orchestrator")
def test_closing_and_opening_all_slots_uses_the_default_state_dir(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    table = _write_table(tmp_path)
    state_dir = tmp_path / "slot-state"
    assert _run_cli(["watch-slots", "--slot-table", str(table), "--close", "all"]) == 0
    assert _gate(state_dir) == {"closed": [], "all": True}
    assert capsys.readouterr().out == "all slots closed\n"
    assert _run_cli(["watch-slots", "--slot-table", str(table), "--open", "all"]) == 0
    assert _gate(state_dir) == {"closed": [], "all": False}
    assert capsys.readouterr().out == "all slots open\n"


@pytest.mark.usefixtures("no_orchestrator")
def test_several_closed_slots_print_sorted_on_one_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    table = _write_table(tmp_path)
    assert _run_cli(["watch-slots", "--slot-table", str(table), "--close", "slot-2", "--close", "slot-1"]) == 0
    assert capsys.readouterr().out == "closed: slot-1, slot-2\n"


@pytest.mark.usefixtures("no_orchestrator")
def test_an_unknown_slot_exits_without_writing_the_gate(tmp_path: Path) -> None:
    table = _write_table(tmp_path)
    with pytest.raises(SystemExit, match=r"^watch-slots: unknown slot nope$"):
        _run_cli(["watch-slots", "--slot-table", str(table), "--close", "slot-1", "--close", "nope"])
    assert not (tmp_path / "slot-state" / GATE_FILE_NAME).exists()


def test_close_without_a_slot_table_exits_with_the_documented_message() -> None:
    with pytest.raises(SystemExit, match=r"^watch-slots: --close and --open require --slot-table$"):
        _run_cli(["watch-slots", "--close", "slot-1"])


def test_a_missing_slot_table_exits_with_the_table_message(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match=r"^watch-slots: slot table .* cannot be read"):
        _run_cli(["watch-slots", "--slot-table", str(tmp_path / "missing.json"), "--open", "slot-1"])


@pytest.mark.usefixtures("no_orchestrator")
def test_reopening_one_slot_while_all_are_closed_exits_with_the_gate_message(tmp_path: Path) -> None:
    table = _write_table(tmp_path)
    close_all_slots(tmp_path / "slot-state")
    with pytest.raises(SystemExit, match=r"^watch-slots: slot gate .*reopen all first$"):
        _run_cli(["watch-slots", "--slot-table", str(table), "--open", "slot-1"])


def test_a_corrupt_gate_file_during_a_pass_exits_cleanly(tmp_path: Path) -> None:
    table = _write_table(tmp_path)
    state_dir = tmp_path / "slot-state"
    state_dir.mkdir()
    (state_dir / GATE_FILE_NAME).write_text("not json", encoding="utf-8")
    with pytest.raises(SystemExit, match=r"^watch-slots: slot gate .*is not valid JSON"):
        _run_cli(["watch-slots", "--slot-table", str(table), "--status"])


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({**STUB_PAYLOAD, "all_idle": True}, True),
        ({**STUB_PAYLOAD, "all_idle": False}, False),
        (STUB_PAYLOAD, False),
    ],
)
def test_status_prints_the_all_idle_line_only_when_the_payload_says_so(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    payload: dict[str, object],
    expected: bool,
) -> None:
    _stub_orchestrator(monkeypatch, payload)
    table = _write_table(tmp_path)
    assert _run_cli(["watch-slots", "--slot-table", str(table), "--status"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("slot-1: open\n")
    assert ("all slots idle" in out) is expected
