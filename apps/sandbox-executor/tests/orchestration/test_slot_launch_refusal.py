from __future__ import annotations

import errno
import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO

import pytest
from sandbox_executor.cli.commands.watch_slots import _report_payload
from sandbox_executor.orchestration import slot_card_launcher
from sandbox_executor.orchestration.host_limits import HostReading
from sandbox_executor.orchestration.slot_card_launcher import CardFlowLauncher, FlowTarget
from sandbox_executor.orchestration.slot_card_parking import (
    CARD_PARKING_FILE,
    DEFAULT_CARD_BACKOFF_SECONDS,
    DEFAULT_CARD_MAX_ATTEMPTS,
    SlotCardParking,
)
from sandbox_executor.orchestration.slot_gate import close_slots
from sandbox_executor.orchestration.slot_launch_refusal import (
    CAUSE_LAUNCH_REFUSED,
    LAUNCH_REFUSALS_DIR,
    REFUSAL_DETAIL_MAX_CHARS,
    refusal_detail,
)
from sandbox_executor.orchestration.slot_launcher import LaunchedChild, SubprocessLauncher
from sandbox_executor.orchestration.slot_orchestrator import OrchestratorSeams, SlotOrchestrator
from sandbox_executor.orchestration.slot_status import SlotStateRow, WaitingEntry, build_status_payload
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.work_queue import RESUME_PICK_CLASS, WorkEntry
from tests.orchestration.slot_rigs import SlotRig

_CARD = "42"
_SLOT = "slot-1"
_PAST_BACK_OFF = DEFAULT_CARD_BACKOFF_SECONDS + 1.0
_REFUSAL = "flow: coverage record refused"


def _queued(reason: str) -> list[dict[str, str]]:
    return [{"entry_id": _CARD, "pick_class": "launch_ready", "reason": reason}]


@dataclass
class _ExitedChild:
    exit_code: int | None

    def poll(self) -> int | None:
        return self.exit_code


class _FlowSpawn:
    def __init__(self) -> None:
        self.child_stderr = b"flow: coverage record refused\n"
        self.exit_code: int | None = 1
        self.launches = 0

    def __call__(self, argv: Sequence[str], env: dict[str, str], stderr: IO[bytes]) -> _ExitedChild:
        self.launches += 1
        stderr.write(self.child_stderr)
        return _ExitedChild(self.exit_code)


class _PassingReadiness:
    def __init__(self) -> None:
        self.written_at = 500.0
        self.asked = 0

    def refusal(self, entry: WorkEntry) -> str | None:
        self.asked += 1
        return None

    def intent_written_at(self, entry: WorkEntry) -> float:
        return self.written_at


class _RefusingPlainLauncher(SubprocessLauncher):
    def __init__(self) -> None:
        super().__init__()
        self.launched: list[str] = []

    def launch(self, row: SlotRow, child_env: dict[str, str]) -> LaunchedChild:
        self.launched.append(row.slot_id)
        return LaunchedChild(poll=lambda: 1)


class _Harness(SlotRig):
    def __init__(self, tmp_path: Path, env_var_names: Sequence[str] = ()) -> None:
        super().__init__(tmp_path, [{"entry_id": _CARD, "files": [], "launch_ready": True, "body": "v1"}])
        slot = {"slot_id": _SLOT, "agent": "agent-1", "model": "model-1", "runner_class": "local"}
        self.table.write_text(json.dumps([{**slot, "env_var_names": list(env_var_names)}]), encoding="utf-8")
        self.now = 1_000.0
        self.spawn = _FlowSpawn()
        self.readiness = _PassingReadiness()
        self.refusals = SlotCardParking(self.state_dir / LAUNCH_REFUSALS_DIR)
        self._flow_state_dir = tmp_path / "flow-state"
        self._intent = tmp_path / "intent.json"
        self._intent.write_text(json.dumps({"slug": "drafted-slug"}), encoding="utf-8")
        self.orchestrator = self.new_orchestrator()

    def new_orchestrator(self, launcher: SubprocessLauncher | None = None) -> SlotOrchestrator:
        target = FlowTarget(self.state_dir / "worktree", self._flow_state_dir, self._flow_state_of)
        card_launcher = CardFlowLauncher(target, self._intent_files, "owner/repo", self.state_dir, self.spawn)
        seams = OrchestratorSeams(
            launcher=launcher or card_launcher,
            now=lambda: self.now,
            sleep=lambda seconds: None,
            host_probe=lambda: HostReading(cpu_load=0.5, free_memory_mb=8_192.0),
            read_open_pr_files=lambda: frozenset(),
            read_intent_cards=lambda: tuple(self.cards),
            readiness=self.readiness,
            flow_state_dir=self._flow_state_dir,
        )
        return SlotOrchestrator(
            slot_table_path=self.table,
            state_dir=self.state_dir,
            lease_dir=self.lease_dir,
            grace_seconds=0.0,
            seams=seams,
        )

    def _flow_state_of(self, intent: dict[str, object]) -> Path:
        return self._flow_state_dir / f"state-{intent['slug']}.json"

    def _intent_files(self, entry: WorkEntry) -> tuple[str, str]:
        return str(self._intent), "coverage.json"

    def pass_after(self, seconds: float = 0.0) -> dict[str, object]:
        self.now += seconds
        return self.orchestrator.run_pass()

    def launch_details(self) -> list[tuple[str, str]]:
        return [(row["outcome"], row["detail"]) for row in self.stage_rows("launch")]


@pytest.fixture
def harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Harness:
    # why: the child environment always carries PATH and HOME, and a host value such as '/' would rewrite the detail
    monkeypatch.setenv("PATH", "host-path-value")
    monkeypatch.setenv("HOME", "host-home-value")
    return _Harness(tmp_path)


def test_a_refused_launch_puts_the_child_refusal_text_in_the_launch_stage_row(harness: _Harness) -> None:
    harness.spawn.child_stderr = b"Traceback\n\n  flow:   coverage record   refused\nfull suite has no passing run\n"
    harness.pass_after()
    assert harness.launch_details() == [
        ("stopped", "Traceback; flow: coverage record refused; full suite has no passing run")
    ]
    assert [row["outcome"] for row in harness.ledger_rows("launch")] == ["failed"]


def test_a_refused_launch_echoes_the_captured_stderr_to_the_orchestrator_stderr(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    harness.spawn.child_stderr = b"first line\n  second line, no newline at the end"
    harness.pass_after()
    err = capsys.readouterr().err
    assert err.endswith("first line\n  second line, no newline at the end\n")
    assert f"slot={_SLOT} card={_CARD}" in err.splitlines()[0]


def test_a_declared_environment_value_reaches_no_stage_row_and_no_refusal_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", "host-path-value")
    monkeypatch.setenv("HOME", "host-home-value")
    monkeypatch.setenv("SLOT_API_TOKEN", "s3cr3t-token-value")
    harness = _Harness(tmp_path, env_var_names=("SLOT_API_TOKEN",))
    harness.spawn.child_stderr = (
        b"auth failed for s3cr3t-token-value\nretry with s3cr3t-token-value under host-home-value\n"
    )
    for _ in range(DEFAULT_CARD_MAX_ATTEMPTS):
        harness.pass_after(_PAST_BACK_OFF)
    assert harness.launch_details()[0] == (
        "stopped",
        "auth failed for <SLOT_API_TOKEN>; retry with <SLOT_API_TOKEN> under <HOME>",
    )
    assert len(harness.stage_rows("park")) == 1
    assert "s3cr3t-token-value" not in json.dumps(harness.stage_rows())
    record_file = harness.state_dir / LAUNCH_REFUSALS_DIR / CARD_PARKING_FILE
    assert "s3cr3t-token-value" not in record_file.read_text(encoding="utf-8")


def test_a_child_that_wrote_nothing_keeps_the_bare_launch_refused_detail(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    harness.spawn.child_stderr = b" \n\n"
    harness.pass_after()
    assert harness.launch_details() == [("stopped", "launch refused")]
    assert capsys.readouterr().err.endswith(" \n\n")
    assert harness.refusals.load()[_CARD].attempts == 1


def _no_room_for_a_capture(captures_dir: Path, slug: str) -> Path:
    raise OSError(errno.ENOSPC, "No space left on device")


def test_a_launch_that_cannot_create_its_capture_never_repeats_an_earlier_refusal_text(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    harness.pass_after()
    assert capsys.readouterr().err.endswith(f"{_REFUSAL}\n")
    monkeypatch.setattr(slot_card_launcher, "next_launch_capture", _no_room_for_a_capture)
    harness.pass_after(_PAST_BACK_OFF)
    assert harness.launch_details() == [("stopped", _REFUSAL), ("stopped", "launch refused")]
    assert capsys.readouterr().err == ""
    assert harness.spawn.launches == 1
    assert harness.refusals.load()[_CARD].attempts == 2


def test_a_long_refusal_is_cut_to_its_last_lines_and_the_length_bound() -> None:
    numbered = "\n".join(f"line {number}" for number in range(1, 10))
    assert refusal_detail(numbered, {}) == "line 5; line 6; line 7; line 8; line 9"
    wide = refusal_detail("start " + "x" * 1_000 + " the end", {})
    assert len(wide) == REFUSAL_DETAIL_MAX_CHARS
    assert wide.endswith("x the end")
    assert refusal_detail("", {"EMPTY": ""}) == "launch refused"


def test_no_part_of_an_environment_value_survives_a_cut_a_line_join_or_an_overlap() -> None:
    child_env = {"KEY": "BEGIN\nsecret body", "FIRST": "abcXYZ", "SECOND": "XYZdef", "GH_TOKEN": "XYZ"}
    key_across_the_line_cut = "zero\nBEGIN\nsecret body\nabcXYZdef\none\ntwo\nthree"
    assert refusal_detail(key_across_the_line_cut, child_env) == "<KEY>; <FIRST>; one; two; three"
    at_the_length_cut = refusal_detail("abcXYZ" + "-" * (REFUSAL_DETAIL_MAX_CHARS - 3), child_env)
    assert at_the_length_cut == "ST>" + "-" * (REFUSAL_DETAIL_MAX_CHARS - 3)
    short_secret_overlap = refusal_detail("token=XYZ_long and XYZdef and XYZ", child_env)
    assert short_secret_overlap == "token=XYZ_long and <SECOND> and <GH_TOKEN>"
    short_secret_at_cut = refusal_detail("qwer" + "-" * (REFUSAL_DETAIL_MAX_CHARS - 2), {"GH_TOKEN": "qwer"})
    assert "qwer" not in short_secret_at_cut
    assert short_secret_at_cut.endswith("-" * (REFUSAL_DETAIL_MAX_CHARS - 2))


def test_short_non_secret_env_values_leave_issue_numbers_and_timestamps_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", "host-path-value")
    monkeypatch.setenv("HOME", "host-home-value")
    monkeypatch.setenv("HOLON_LOCAL_LLM", "1")
    harness = _Harness(tmp_path, env_var_names=("HOLON_LOCAL_LLM",))
    harness.spawn.child_stderr = b"2026-12-31 12:31:01 flow refused for issue 1971\n"
    payload = harness.pass_after()
    expected = "2026-12-31 12:31:01 flow refused for issue 1971"
    assert harness.launch_details() == [("stopped", expected)]
    assert payload["queue"] == _queued(f"launch refused; attempt 1 of 3; backing off; {expected}")


def test_six_char_non_secret_and_short_secret_env_values_are_redacted() -> None:
    env = {"PLAIN_FLAG": "12345", "PLAIN_LONGER": "123456", "GH_TOKEN": "a9b8"}
    text = "flag=12345 longer=123456 tok=a9b8 embedded=xa9b8y"
    assert refusal_detail(text, env) == "flag=12345 longer=<PLAIN_LONGER> tok=<GH_TOKEN> embedded=xa9b8y"


def test_a_refused_card_is_not_relaunched_inside_the_back_off(harness: _Harness) -> None:
    harness.pass_after()
    harness.pass_after(1.0)
    harness.pass_after(DEFAULT_CARD_BACKOFF_SECONDS - 2.0)
    assert harness.spawn.launches == 1
    assert harness.readiness.asked == 1
    assert [row["cause"] for row in harness.ledger_rows("idle")] == ["all_cards_parked", "all_cards_parked"]
    harness.pass_after(2.0)
    assert harness.spawn.launches == 2


def test_an_unchanged_card_is_launched_at_most_the_attempt_cap_while_readiness_keeps_passing(
    harness: _Harness,
) -> None:
    for _ in range(DEFAULT_CARD_MAX_ATTEMPTS + 4):
        harness.pass_after(_PAST_BACK_OFF)
    assert harness.spawn.launches == DEFAULT_CARD_MAX_ATTEMPTS == 3
    assert harness.readiness.asked == DEFAULT_CARD_MAX_ATTEMPTS
    assert [row["outcome"] for row in harness.stage_rows("readiness")] == ["advanced"] * DEFAULT_CARD_MAX_ATTEMPTS
    (park_row,) = harness.stage_rows("park")
    assert park_row["detail"] == "launch_refused; flow: coverage record refused; attempts 3/3; cap reached"
    assert (park_row["card_id"], park_row["slot_id"], park_row["outcome"]) == (_CARD, _SLOT, "stopped")
    assert [row["stage"] for row in harness.stage_rows()][-2:] == ["launch", "park"]
    assert harness.refusals.load()[_CARD].cause == CAUSE_LAUNCH_REFUSED


def test_the_refusal_count_holds_across_new_orchestrators_over_the_same_state_dir(harness: _Harness) -> None:
    for _ in range(DEFAULT_CARD_MAX_ATTEMPTS + 2):
        harness.orchestrator = harness.new_orchestrator()
        harness.pass_after(_PAST_BACK_OFF)
    assert harness.spawn.launches == DEFAULT_CARD_MAX_ATTEMPTS
    assert len(harness.stage_rows("park")) == 1


def test_a_changed_card_starts_the_refusal_count_over(harness: _Harness) -> None:
    for _ in range(DEFAULT_CARD_MAX_ATTEMPTS + 1):
        harness.pass_after(_PAST_BACK_OFF)
    assert harness.spawn.launches == DEFAULT_CARD_MAX_ATTEMPTS
    harness.cards[0]["body"] = "v2"
    harness.pass_after()
    assert harness.spawn.launches == DEFAULT_CARD_MAX_ATTEMPTS + 1
    assert harness.refusals.load()[_CARD].attempts == 1
    harness.readiness.written_at = harness.now
    harness.pass_after()
    assert harness.spawn.launches == DEFAULT_CARD_MAX_ATTEMPTS + 2
    assert harness.refusals.load()[_CARD].attempts == 1


def test_a_launch_that_survives_clears_the_refusal_record(harness: _Harness) -> None:
    harness.pass_after()
    assert harness.refusals.load()[_CARD].attempts == 1
    harness.spawn.exit_code = None
    payload = harness.pass_after(_PAST_BACK_OFF)
    assert harness.refusals.load() == {}
    assert [outcome for outcome, _ in harness.launch_details()] == ["stopped", "advanced"]
    assert payload["slots"] == [{"slot_id": _SLOT, "state": "running", "entry_id": _CARD, "runner_class": "local"}]
    capture = harness.state_dir / "launch-stderr" / f"{_SLOT}-c{_CARD}.2.log"
    assert capture.read_bytes() == harness.spawn.child_stderr


def test_a_refused_plain_launch_records_no_card_failure(harness: _Harness) -> None:
    plain_launcher = _RefusingPlainLauncher()
    harness.orchestrator = harness.new_orchestrator(plain_launcher)
    harness.pass_after()
    harness.pass_after(1.0)
    assert plain_launcher.launched == [_SLOT, _SLOT]
    assert [row["outcome"] for row in harness.ledger_rows("launch")] == ["failed", "failed"]
    assert harness.stage_rows("launch", "park") == []
    assert not (harness.state_dir / LAUNCH_REFUSALS_DIR).exists()


def test_the_pass_that_refuses_a_launch_lists_the_card_and_is_not_all_idle(harness: _Harness) -> None:
    payload = harness.pass_after()
    assert payload["queue"] == _queued(f"launch refused; attempt 1 of 3; backing off; {_REFUSAL}")
    assert payload["all_idle"] is False
    assert payload["slots"] == [{"slot_id": _SLOT, "state": "open", "entry_id": "", "runner_class": "local"}]


def test_a_later_pass_lists_the_card_as_backing_off_and_then_as_parked(harness: _Harness) -> None:
    harness.pass_after()
    backing_off = harness.pass_after(1.0)
    assert backing_off["queue"] == _queued(f"launch refused; attempt 1 of 3; backing off; {_REFUSAL}")
    assert backing_off["all_idle"] is False
    harness.pass_after(_PAST_BACK_OFF)
    reaching_the_cap = harness.pass_after(_PAST_BACK_OFF)
    parked = harness.pass_after(_PAST_BACK_OFF)
    assert (
        reaching_the_cap["queue"] == parked["queue"] == _queued(f"launch refused; attempt 3 of 3; parked; {_REFUSAL}")
    )
    assert (reaching_the_cap["all_idle"], parked["all_idle"]) == (False, False)
    assert harness.spawn.launches == DEFAULT_CARD_MAX_ATTEMPTS


def test_a_card_whose_refusal_was_cleared_is_listed_as_waiting_again(harness: _Harness) -> None:
    harness.pass_after()
    close_slots(harness.state_dir, [_SLOT])
    harness.cards[0]["body"] = "v2"
    payload = harness.pass_after(1.0)
    assert payload["queue"] == _queued("waiting")
    assert payload["all_idle"] is True
    assert harness.refusals.load() == {}
    assert harness.spawn.launches == 1


def test_held_cards_join_the_queue_and_clear_all_idle_in_the_status_payload() -> None:
    slots = (SlotStateRow("slot-1", "open"),)
    waiting = (WaitingEntry("41", "launch_ready", "waiting"),)
    held = (WaitingEntry(_CARD, "launch_ready", "launch refused"),)
    assert build_status_payload(slots=slots, queue=waiting) == {
        "slots": [{"slot_id": "slot-1", "state": "open", "entry_id": "", "runner_class": ""}],
        "queue": [{"entry_id": "41", "pick_class": "launch_ready", "reason": "waiting"}],
        "all_idle": True,
    }
    with_held = build_status_payload(slots=slots, queue=waiting, launch_refusals=held)
    assert with_held["queue"] == [
        {"entry_id": "41", "pick_class": "launch_ready", "reason": "waiting"},
        {"entry_id": _CARD, "pick_class": "launch_ready", "reason": "launch refused"},
    ]
    assert with_held["all_idle"] is False


class _TogglePlainLauncher(SubprocessLauncher):
    def __init__(self) -> None:
        super().__init__()
        self.exit_code: int | None = 1

    def launch(self, row: SlotRow, child_env: dict[str, str]) -> LaunchedChild:
        code = self.exit_code
        return LaunchedChild(poll=lambda: code)


@pytest.mark.parametrize(
    ("entry_id", "pick_class"),
    [("acceptance:slot-1", "unmet_acceptance"), ("resume:slot-1", RESUME_PICK_CLASS)],
)
def test_refused_non_card_launch_is_listed_and_clears_all_idle_until_launched_or_idle(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    entry_id: str,
    pick_class: str,
) -> None:
    monkeypatch.setenv("PATH", "host-path-value")
    monkeypatch.setenv("HOME", "host-home-value")
    harness = _Harness(tmp_path)
    harness.cards = []
    launcher = _TogglePlainLauncher()
    harness.orchestrator = harness.new_orchestrator(launcher)
    harness.orchestrator._pending.append(WorkEntry(entry_id=entry_id, pick_class=pick_class))

    refused_payload = harness.pass_after()
    assert refused_payload["queue"] == [{"entry_id": entry_id, "pick_class": pick_class, "reason": "launch refused"}]
    assert refused_payload["all_idle"] is False
    _report_payload(refused_payload, as_json=False)
    assert "all slots idle" not in capsys.readouterr().out

    launcher.exit_code = None
    launched_payload = harness.pass_after(1.0)
    assert launched_payload["queue"] == []
    assert launched_payload["slots"][0]["state"] == "running"

    idle_harness = _Harness(tmp_path / "idle")
    idle_harness.cards = []
    idle_payload = idle_harness.pass_after()
    assert idle_payload["queue"] == []
    assert idle_payload["all_idle"] is True
    _report_payload(idle_payload, as_json=False)
    assert "all slots idle" in capsys.readouterr().out


def test_card_refusal_and_non_card_refusal_in_same_pass_are_both_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", "host-path-value")
    monkeypatch.setenv("HOME", "host-home-value")
    harness = _Harness(tmp_path)
    harness.table.write_text(
        json.dumps(
            [
                {"slot_id": "slot-1", "agent": "a", "model": "m", "runner_class": "local"},
                {"slot_id": "slot-2", "agent": "a", "model": "m", "runner_class": "local"},
            ]
        ),
        encoding="utf-8",
    )
    target = FlowTarget(harness.state_dir / "worktree", harness._flow_state_dir, harness._flow_state_of)

    class _RefusingCardAndPlainLauncher(CardFlowLauncher):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            self.plain_launches: list[str] = []

        def launch(self, row: SlotRow, child_env: dict[str, str]) -> LaunchedChild:
            self.plain_launches.append(row.slot_id)
            return LaunchedChild(poll=lambda: 1)

    launcher = _RefusingCardAndPlainLauncher(
        target, harness._intent_files, "owner/repo", harness.state_dir, harness.spawn
    )
    harness.orchestrator = harness.new_orchestrator(launcher)
    harness.orchestrator._pending.append(WorkEntry(entry_id="acceptance:slot-1", pick_class="unmet_acceptance"))

    payload = harness.pass_after()
    by_id = {row["entry_id"]: row for row in payload["queue"]}
    assert set(by_id) == {_CARD, "acceptance:slot-1"}
    assert by_id["acceptance:slot-1"]["reason"] == "launch refused"
    assert by_id[_CARD]["reason"].startswith("launch refused; attempt 1 of 3; backing off;")
    assert payload["all_idle"] is False
