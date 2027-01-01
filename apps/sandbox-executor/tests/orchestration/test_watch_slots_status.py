from __future__ import annotations

import json
import sys
import time
from dataclasses import asdict, replace
from pathlib import Path

import pytest
from sandbox_executor.cli import build_parser
from sandbox_executor.cli.commands import watch_slots
from sandbox_executor.cli.commands.watch_slots_status import SlotStatusReader
from sandbox_executor.orchestration.flow_exit import confirm_launching, record_launching
from sandbox_executor.orchestration.launch_ledger import FAILED_OUTCOME, LAUNCHED_OUTCOME, LaunchLedger, LaunchRecord
from sandbox_executor.orchestration.slot_card_parking import (
    CardFailure,
    SlotCardParking,
    card_input_fingerprint,
)
from sandbox_executor.orchestration.slot_gate import close_slots
from sandbox_executor.orchestration.slot_keeper import SlotQueueItem, claim_card_lease
from sandbox_executor.orchestration.slot_launch_refusal import CAUSE_LAUNCH_REFUSED, LAUNCH_REFUSALS_DIR
from sandbox_executor.orchestration.slot_orchestrator import OrchestratorSeams
from sandbox_executor.orchestration.slot_post_merge import AWAITING_FILE, AwaitedMerge
from sandbox_executor.orchestration.slot_resume import (
    RESUME_PARKED,
    SLOT_RESUMES_FILE,
    ResumeRecord,
    write_resume_records,
)
from sandbox_executor.orchestration.work_queue import RESUME_PICK_CLASS, build_work_entries
from tests.orchestration.slot_rigs import LEDGER_FILE

_HELD_REASON = "launch refused; attempt 1 of 3; backing off; coverage record refused"
_STATUS_FIELD_ID = 77
_REST_FIELDS_CALL = ["gh", "api", "/orgs/owner/projectsV2/2/fields"]
_REST_ITEMS_CALL = ["gh", "api", "--paginate", f"/orgs/owner/projectsV2/2/items?per_page=100&fields={_STATUS_FIELD_ID}"]

_FAKE_TOOL = """
import json
import sys
from pathlib import Path

tool = Path(__file__).resolve()
outside = tool.parent.parent
call = [tool.name, *sys.argv[1:]]
with (outside / "calls.log").open("a", encoding="utf-8") as log:
    log.write(json.dumps(call) + "\\n")
answers = {
    ("gh", "api", "/orgs/owner/projectsV2/2/fields"): lambda: json.dumps([{"id": 77, "name": "Status"}]),
    ("gh", "api", "--paginate"): lambda: (outside / "board.json").read_text(encoding="utf-8"),
    ("gh", "api", "rate_limit"): lambda: "5000",
}
if call[:2] == ["holon", "launch-check"]:
    print(json.dumps({"ok": False, "errors": ["refused by the fake"], "gates": []}))
    sys.exit(1)
answer = answers.get(tuple(call[:3]))
if answer is None:
    sys.exit(1)
print(answer())
"""


class _WatchedTable:
    def __init__(self, tmp_path: Path) -> None:
        self._outside = tmp_path
        self.work = tmp_path / "work"
        self.state_dir = self.work / "slot-state"
        self.lease_dir = self.work / "slot-leases"
        self.flow_state_dir = self.work / "flow-state"
        self.intent_dir = self.work / "intents"
        self.intent_dir.mkdir(parents=True)
        self.tools = tmp_path / "tools"
        self.tools.mkdir()
        for name in ("gh", "holon"):
            tool = self.tools / name
            tool.write_text(f"#!{sys.executable}\n{_FAKE_TOOL}", encoding="utf-8")
            tool.chmod(0o755)

    def has_slots(self, *slot_ids: str) -> None:
        rows = [
            {"slot_id": slot_id, "agent": "a", "model": "m", "runner_class": "local", "env_var_names": []}
            for slot_id in slot_ids
        ]
        (self.work / "slots.json").write_text(json.dumps(rows), encoding="utf-8")

    def offers_ready_cards(self, *numbers: int) -> None:
        items = [
            {
                "id": 1000 + number,
                "content_type": "Issue",
                "content": {
                    "number": number,
                    "state": "open",
                    "repository": {"full_name": "owner/repo"},
                    "body": "",
                    "labels": [],
                },
                "fields": [{"id": _STATUS_FIELD_ID, "name": "Status", "value": {"name": {"raw": "Ready"}}}],
            }
            for number in numbers
        ]
        (self._outside / "board.json").write_text(json.dumps(items), encoding="utf-8")

    def has_drafted(self, *numbers: int) -> None:
        for number in numbers:
            for prefix in ("intent", "intent-coverage"):
                (self.intent_dir / f"{prefix}-{number}.json").write_text("{}", encoding="utf-8")

    def has_launched(self, slot_id: str, entry_id: str) -> Path:
        now = time.time()
        assert claim_card_lease(self.lease_dir, SlotQueueItem(slot_id), "test", now=now) is not None
        flow_state = self.flow_state_dir / f"state-{slot_id}-flow.json"
        record_launching(self.flow_state_dir, slot_id, flow_state)
        confirm_launching(self.flow_state_dir, slot_id)
        launch = LaunchRecord(slot_id, entry_id, "launch_ready", LAUNCHED_OUTCOME, now)
        LaunchLedger(self.state_dir / LEDGER_FILE).append_row(launch.to_row())
        return flow_state

    def run(self, *mode: str) -> None:
        options = {
            "--slot-table": self.work / "slots.json",
            "--job-command": "holon model-job",
            "--intent-dir": self.intent_dir,
            "--card-project": "owner/2",
            "--card-repo": "owner/repo",
            "--flow-state-dir": self.flow_state_dir,
            "--target-worktree": self.work,
            "--grace-seconds": 0,
        }
        argv = [str(part) for option in options.items() for part in option]
        args = build_parser().parse_args(["watch-slots", *argv, "--json", *mode])
        assert args._run(args) == 0

    def snapshot(self) -> dict[Path, tuple[int, bytes | None]]:
        return {
            path: (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
            for path in (self.work, *self.work.rglob("*"))
        }

    def calls(self) -> list[list[str]]:
        log = self._outside / "calls.log"
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


@pytest.fixture
def watched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _WatchedTable:
    table = _WatchedTable(tmp_path)
    monkeypatch.setenv("PATH", str(table.tools))
    return table


def _slot(slot_id: str, state: str, entry_id: str = "") -> dict[str, str]:
    return {"slot_id": slot_id, "state": state, "entry_id": entry_id, "runner_class": "local"}


def _waiting(entry_id: str, pick_class: str) -> dict[str, str]:
    return {"entry_id": entry_id, "pick_class": pick_class, "reason": "waiting"}


def test_status_changes_no_file_and_starts_nothing_with_an_open_slot_and_an_eligible_card(
    watched: _WatchedTable, capsys: pytest.CaptureFixture[str]
) -> None:
    watched.has_slots("slot-running", "slot-finished", "slot-open", "slot-closed")
    watched.offers_ready_cards(41)
    watched.has_drafted(41)
    watched.has_launched("slot-running", "31")
    watched.has_launched("slot-finished", "32").write_text(json.dumps({"status": "ready"}), encoding="utf-8")
    close_slots(watched.state_dir, ["slot-closed"])
    awaited = AwaitedMerge(card_id="33", slot_id="slot-open", agent="a", model="m", pr_ref="7")
    (watched.state_dir / AWAITING_FILE).write_text(json.dumps({"33": asdict(awaited)}), encoding="utf-8")
    before = watched.snapshot()

    watched.run("--status", "--settle-superseded")

    assert watched.snapshot() == before
    assert watched.calls() == [_REST_FIELDS_CALL, _REST_ITEMS_CALL]
    assert json.loads(capsys.readouterr().out) == {
        "slots": [
            _slot("slot-running", "running", "31"),
            _slot("slot-finished", "running", "32"),
            _slot("slot-open", "open"),
            _slot("slot-closed", "closed"),
        ],
        "queue": [_waiting("41", "launch_ready")],
        "all_idle": False,
    }


def test_status_of_a_table_that_never_ran_creates_no_directory_and_drafts_nothing(
    watched: _WatchedTable, capsys: pytest.CaptureFixture[str]
) -> None:
    watched.has_slots("slot-open")
    watched.offers_ready_cards(41)
    before = watched.snapshot()

    watched.run("--status")

    assert watched.snapshot() == before
    assert not watched.state_dir.exists()
    assert watched.calls() == [_REST_FIELDS_CALL, _REST_ITEMS_CALL]
    assert json.loads(capsys.readouterr().out) == {
        "slots": [_slot("slot-open", "open")],
        "queue": [_waiting("41", "drafting")],
        "all_idle": True,
    }


def test_status_leaves_out_a_parked_card_and_keeps_the_record_of_a_changed_card(
    watched: _WatchedTable, capsys: pytest.CaptureFixture[str]
) -> None:
    watched.has_slots("slot-open")
    watched.offers_ready_cards(41, 42)
    watched.has_drafted(41, 42)
    parking = SlotCardParking(watched.state_dir)
    assert parking.claim_attempt("41", "slot-elsewhere", "fingerprint", time.time())
    parking.record_failure("42", CardFailure("draft_failed", "", "fingerprint before the change"), time.time())
    before = watched.snapshot()

    watched.run("--status")

    assert watched.snapshot() == before
    assert set(parking.load()) == {"41", "42"}
    assert json.loads(capsys.readouterr().out)["queue"] == [_waiting("42", "launch_ready")]


def test_status_lists_a_card_parked_by_a_refused_resume_and_leaves_the_resume_file_alone(
    watched: _WatchedTable, capsys: pytest.CaptureFixture[str]
) -> None:
    watched.has_slots("slot-open")
    watched.offers_ready_cards()
    parked = ResumeRecord("slot-open", (), 1, "tests failed", RESUME_PARKED, "resume refused: checkpoint is missing")
    write_resume_records(watched.state_dir / SLOT_RESUMES_FILE, {"41": parked})
    before = watched.snapshot()

    watched.run("--status")

    assert watched.snapshot() == before
    assert json.loads(capsys.readouterr().out)["queue"] == [
        {
            "entry_id": "41",
            "pick_class": RESUME_PICK_CLASS,
            "reason": "resume parked; resume refused: checkpoint is missing",
        }
    ]


def test_status_lists_an_offered_held_card_once_and_records_no_fingerprint_or_release(
    watched: _WatchedTable, capsys: pytest.CaptureFixture[str]
) -> None:
    watched.has_slots("slot-open")
    watched.offers_ready_cards(41, 42)
    watched.has_drafted(41, 42)
    unseen = ResumeRecord("slot-open", (), 3, "tests failed", RESUME_PARKED, "tests failed")
    changed = replace(unseen, checkpoint=str(watched.work / "checkpoint.json"), fingerprint="before the change")
    write_resume_records(watched.state_dir / SLOT_RESUMES_FILE, {"41": unseen, "42": changed})
    before = watched.snapshot()

    watched.run("--status")

    assert watched.snapshot() == before
    held_row = {"pick_class": RESUME_PICK_CLASS, "reason": "resume parked; tests failed"}
    assert json.loads(capsys.readouterr().out)["queue"] == [
        {"entry_id": "41", **held_row},
        {"entry_id": "42", **held_row},
    ]


def test_status_lists_a_card_whose_flow_left_a_checkpoint_as_held_and_writes_nothing(
    watched: _WatchedTable, capsys: pytest.CaptureFixture[str]
) -> None:
    watched.has_slots("slot-open")
    watched.offers_ready_cards(42)
    watched.has_drafted(42)
    refused = LaunchRecord("slot-open", "42", "launch_ready", FAILED_OUTCOME, time.time())
    LaunchLedger(watched.state_dir / LEDGER_FILE).append_row(refused.to_row())
    watched.flow_state_dir.mkdir(parents=True)
    checkpoint = watched.flow_state_dir / "checkpoint-slot-open-c42.json"
    checkpoint.write_text("{}", encoding="utf-8")
    before = watched.snapshot()

    watched.run("--status")

    assert watched.snapshot() == before
    found = f"existing flow: checkpoint {checkpoint}; no launch copy for slot slot-open"
    assert json.loads(capsys.readouterr().out)["queue"] == [
        {"entry_id": "42", "pick_class": RESUME_PICK_CLASS, "reason": f"resume parked; {found}"}
    ]


def test_a_pass_acts_on_the_open_slot_and_card_that_status_only_reports(watched: _WatchedTable) -> None:
    watched.has_slots("slot-open")
    watched.offers_ready_cards(41)
    watched.has_drafted(41)
    before = watched.snapshot()

    watched.run("--once")

    assert watched.snapshot() != before
    assert "launch-check" in [call[1] for call in watched.calls() if call[0] == "holon"]


def _reader_after_a_refused_launch(watched: _WatchedTable, card_body_now: str) -> SlotStatusReader:
    watched.has_slots("slot-open")
    refused_card: dict[str, object] = {"entry_id": "41", "files": [], "launch_ready": True, "body": "v1"}
    (refused_entry,) = build_work_entries([refused_card], ())
    refusal = CardFailure(
        CAUSE_LAUNCH_REFUSED, "coverage record refused", card_input_fingerprint(refused_entry, refused_card, None)
    )
    SlotCardParking(watched.state_dir / LAUNCH_REFUSALS_DIR).record_failure("41", refusal, 1_000.0)
    seams = OrchestratorSeams(now=lambda: 1_001.0, read_intent_cards=lambda: ({**refused_card, "body": card_body_now},))
    return SlotStatusReader(
        slot_table_path=watched.work / "slots.json",
        state_dir=watched.state_dir,
        lease_dir=watched.lease_dir,
        seams=seams,
    )


def test_status_lists_a_card_held_after_a_refused_launch_and_writes_nothing(watched: _WatchedTable) -> None:
    reader = _reader_after_a_refused_launch(watched, card_body_now="v1")
    before = watched.snapshot()
    payload = reader.read_status()
    assert watched.snapshot() == before
    assert payload["queue"] == [{"entry_id": "41", "pick_class": "launch_ready", "reason": _HELD_REASON}]
    assert payload["all_idle"] is False


def test_status_keeps_the_refusal_record_of_a_changed_card(watched: _WatchedTable) -> None:
    reader = _reader_after_a_refused_launch(watched, card_body_now="v2")
    before = watched.snapshot()
    payload = reader.read_status()
    assert watched.snapshot() == before
    assert payload["queue"] == [_waiting("41", "launch_ready")]
    assert payload["all_idle"] is True
    assert set(SlotCardParking(watched.state_dir / LAUNCH_REFUSALS_DIR).load()) == {"41"}


def test_status_prints_the_held_card_with_its_reason_and_no_idle_line(
    watched: _WatchedTable, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    reader = _reader_after_a_refused_launch(watched, card_body_now="v1")
    monkeypatch.setattr(watch_slots, "SlotStatusReader", lambda **reader_options: reader)
    args = build_parser().parse_args(["watch-slots", "--slot-table", str(watched.work / "slots.json"), "--status"])
    assert args._run(args) == 0
    assert capsys.readouterr().out.splitlines() == ["slot-open: open", f"queued 41: {_HELD_REASON}"]
