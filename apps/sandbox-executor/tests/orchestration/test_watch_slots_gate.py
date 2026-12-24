from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from sandbox_executor.cli import build_parser
from sandbox_executor.cli.commands import watch_slots
from sandbox_executor.orchestration.slot_gate import GATE_FILE_NAME, close_all_slots
from sandbox_executor.orchestration.slot_resume_records import (
    RESUME_IDLE,
    RESUME_PARKED,
    RESUME_QUEUED,
    SLOT_RESUMES_FILE,
    ResumeRecord,
    read_resume_records,
    write_resume_records,
)

STUB_PAYLOAD = {
    "slots": [{"slot_id": "slot-1", "state": "open", "entry_id": "", "runner_class": "local"}],
    "queue": [],
}
_HELD = ResumeRecord("slot-1", ("pkg/a.py",), 3, "tests failed", RESUME_PARKED, "tests failed", "c.json", "fingerprint")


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


def _assert_gate(state_dir: Path, *closed: str, all_closed: bool = False) -> None:
    gate = json.loads((state_dir / GATE_FILE_NAME).read_text(encoding="utf-8"))
    assert gate == {"closed": list(closed), "all": all_closed}


@pytest.fixture
def slot_table(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    refusal = "no orchestrator may be built for --close or --open"
    monkeypatch.setattr(watch_slots, "SlotOrchestrator", lambda **kwargs: pytest.fail(refusal))
    return _write_table(tmp_path)


def _stub_status_reader(monkeypatch: pytest.MonkeyPatch, payload: dict[str, object]) -> None:
    stub = type("StubStatusReader", (), {"read_status": lambda self: payload})
    monkeypatch.setattr(watch_slots, "SlotStatusReader", lambda **kwargs: stub())


def test_the_parser_accepts_repeated_close_and_open_options() -> None:
    args = build_parser().parse_args(
        ["watch-slots", "--slot-table", "slots.json", "--close", "a", "--close", "b", "--open", "all"]
    )
    assert args.close_slots == ["a", "b"]
    assert args.open_slots == ["all"]


def test_closing_and_opening_a_named_slot_writes_and_clears_the_gate(
    tmp_path: Path, slot_table: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state_dir = tmp_path / "custom-state"
    argv = ["watch-slots", "--slot-table", str(slot_table), "--state-dir", str(state_dir)]
    assert _run_cli([*argv, "--close", "slot-1"]) == 0
    _assert_gate(state_dir, "slot-1")
    assert capsys.readouterr().out == "closed: slot-1\n"
    assert _run_cli([*argv, "--open", "slot-1"]) == 0
    _assert_gate(state_dir)
    assert capsys.readouterr().out == "all slots open\n"


def test_closing_and_opening_all_slots_uses_the_default_state_dir(
    tmp_path: Path, slot_table: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state_dir = tmp_path / "slot-state"
    assert _run_cli(["watch-slots", "--slot-table", str(slot_table), "--close", "all"]) == 0
    _assert_gate(state_dir, all_closed=True)
    assert capsys.readouterr().out == "all slots closed\n"
    assert _run_cli(["watch-slots", "--slot-table", str(slot_table), "--open", "all"]) == 0
    _assert_gate(state_dir)
    assert capsys.readouterr().out == "all slots open\n"


def test_several_closed_slots_print_sorted_on_one_line(slot_table: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _run_cli(["watch-slots", "--slot-table", str(slot_table), "--close", "slot-2", "--close", "slot-1"]) == 0
    assert capsys.readouterr().out == "closed: slot-1, slot-2\n"


def test_an_unknown_slot_exits_without_writing_the_gate(tmp_path: Path, slot_table: Path) -> None:
    with pytest.raises(SystemExit, match=r"^watch-slots: unknown slot nope$"):
        _run_cli(["watch-slots", "--slot-table", str(slot_table), "--close", "slot-1", "--close", "nope"])
    assert not (tmp_path / "slot-state" / GATE_FILE_NAME).exists()


def test_close_without_a_slot_table_exits_with_the_documented_message() -> None:
    with pytest.raises(SystemExit, match=r"^watch-slots: --close and --open require --slot-table$"):
        _run_cli(["watch-slots", "--close", "slot-1"])


def test_a_missing_slot_table_exits_with_the_table_message(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match=r"^watch-slots: slot table .* cannot be read"):
        _run_cli(["watch-slots", "--slot-table", str(tmp_path / "missing.json"), "--open", "slot-1"])


def test_reopening_one_slot_while_all_are_closed_exits_with_the_gate_message(tmp_path: Path, slot_table: Path) -> None:
    close_all_slots(tmp_path / "slot-state")
    with pytest.raises(SystemExit, match=r"^watch-slots: slot gate .*reopen all first$"):
        _run_cli(["watch-slots", "--slot-table", str(slot_table), "--open", "slot-1"])


@pytest.mark.parametrize("mode", ["--once", "--status"])
def test_a_corrupt_gate_file_exits_cleanly_for_a_pass_and_a_status_read(tmp_path: Path, mode: str) -> None:
    table = _write_table(tmp_path)
    state_dir = tmp_path / "slot-state"
    state_dir.mkdir()
    (state_dir / GATE_FILE_NAME).write_text("not json", encoding="utf-8")
    with pytest.raises(SystemExit, match=r"^watch-slots: slot gate .*is not valid JSON"):
        _run_cli(["watch-slots", "--slot-table", str(table), mode])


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
    _stub_status_reader(monkeypatch, payload)
    table = _write_table(tmp_path)
    assert _run_cli(["watch-slots", "--slot-table", str(table), "--status"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("slot-1: open\n")
    assert ("all slots idle" in out) is expected


def test_release_card_without_a_slot_table_exits_with_the_documented_message() -> None:
    with pytest.raises(SystemExit, match=r"^watch-slots: --release-card requires --slot-table$"):
        _run_cli(["watch-slots", "--release-card", "41"])


@pytest.mark.parametrize("gate_option", ["--close", "--open"])
def test_release_card_with_a_gate_option_exits_without_changing_the_gate(
    tmp_path: Path, slot_table: Path, gate_option: str
) -> None:
    argv = ["watch-slots", "--slot-table", str(slot_table), gate_option, "slot-1", "--release-card", "41"]
    with pytest.raises(SystemExit, match=r"^watch-slots: --release-card cannot be combined with --close or --open$"):
        _run_cli(argv)
    assert not (tmp_path / "slot-state" / GATE_FILE_NAME).exists()


def test_releasing_a_card_that_is_not_held_exits_without_changing_the_records(tmp_path: Path, slot_table: Path) -> None:
    records_path = tmp_path / "slot-state" / SLOT_RESUMES_FILE
    write_resume_records(records_path, {"41": replace(_HELD, state=RESUME_QUEUED)})
    before = records_path.read_bytes()
    for card in ("41", "99"):
        with pytest.raises(SystemExit, match=rf"^watch-slots: card {card} is not held$"):
            _run_cli(["watch-slots", "--slot-table", str(slot_table), "--release-card", card])
    assert records_path.read_bytes() == before


def test_releasing_held_cards_resets_their_resume_counts_and_queues_only_a_flow_with_a_checkpoint(
    tmp_path: Path, slot_table: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    records_path = tmp_path / "slot-state" / SLOT_RESUMES_FILE
    found = "existing flow: branch refs/heads/I-1-slot-1-c42/_; no checkpoint to resume"
    write_resume_records(records_path, {"41": _HELD, "42": replace(_HELD, checkpoint="", fingerprint="", found=found)})
    argv = ["watch-slots", "--slot-table", str(slot_table), "--release-card", "41", "--release-card", "42"]
    assert _run_cli(argv) == 0
    assert capsys.readouterr().out.splitlines() == [
        "released card 41 (resume queued on slot slot-1)",
        f"released card 42 (no checkpoint; {found}; no branches recorded to set aside; the next pass holds it again "
        "unless no flow is found)",
    ]
    released = read_resume_records(records_path)
    assert (released["41"].state, released["41"].resumes, released["41"].checkpoint) == (RESUME_QUEUED, 0, "c.json")
    assert (released["42"].state, released["42"].resumes) == (RESUME_IDLE, 0)


def test_releasing_a_card_from_a_damaged_records_file_exits_and_leaves_the_file_as_it_was(
    tmp_path: Path, slot_table: Path
) -> None:
    records_path = tmp_path / "slot-state" / SLOT_RESUMES_FILE
    records_path.parent.mkdir(parents=True, exist_ok=True)
    records_path.write_bytes(b"{not json")
    with pytest.raises(SystemExit, match=rf"^watch-slots: resume records file {records_path} cannot be read$"):
        _run_cli(["watch-slots", "--slot-table", str(slot_table), "--release-card", "42"])
    assert records_path.read_bytes() == b"{not json"
