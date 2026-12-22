from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.orchestration.flow_exit import flow_state_path
from sandbox_executor.orchestration.host_limits import HostReading
from sandbox_executor.orchestration.launch_ledger import LaunchLedger
from sandbox_executor.orchestration.slot_card_parking import (
    CARD_PARKING_FILE,
    CAUSE_ALL_CARDS_PARKED,
    DEFAULT_CARD_BACKOFF_SECONDS,
    DEFAULT_CARD_MAX_ATTEMPTS,
    STAGE_CARD_PARKED,
    SlotCardParking,
    card_input_fingerprint,
)
from sandbox_executor.orchestration.slot_orchestrator import (
    CAUSE_DRAFT_FAILED,
    CAUSE_QUEUE_EMPTY,
    CAUSE_READINESS_REFUSED,
    LaunchedChild,
    OrchestratorSeams,
    SlotOrchestrator,
)
from sandbox_executor.orchestration.slot_stage_runner import STAGE_LOG_FILE, StageLog
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.work_queue import WorkEntry


class _StubLauncher:
    def __init__(self, state_dir: Path) -> None:
        self.launched: list[str] = []
        self._state_dir = state_dir

    def launch(self, row: SlotRow, child_env: dict[str, str]) -> LaunchedChild:
        self.launched.append(row.slot_id)
        flow_state_path(self._state_dir, row.slot_id).unlink(missing_ok=True)
        return LaunchedChild(poll=lambda: None)

    def reap(self) -> dict[str, int]:
        return {}


class _StubDrafter:
    def __init__(self, ok: bool = False, error: BaseException | None = None) -> None:
        self.ok = ok
        self.error = error
        self.calls: list[tuple[str, str]] = []

    def draft(self, row: SlotRow, entry: WorkEntry) -> bool:
        self.calls.append((row.slot_id, entry.entry_id))
        if self.error is not None:
            raise self.error
        return self.ok


class _StampedReadiness:
    def __init__(self, refusal_text: str | None, written_at: float = 500.0, error: BaseException | None = None) -> None:
        self.refusal_text = refusal_text
        self.written_at = written_at
        self.error = error
        self.asked: list[str] = []

    def refusal(self, entry: WorkEntry) -> str | None:
        self.asked.append(entry.entry_id)
        if self.error is not None:
            raise self.error
        return self.refusal_text

    def intent_written_at(self, entry: WorkEntry) -> float:
        return self.written_at


class _Harness:
    def __init__(
        self, tmp_path: Path, cards: list[dict[str, object]], slots: tuple[str, ...] = ("slot-1", "slot-2")
    ) -> None:
        self.state_dir = tmp_path / "state"
        self.lease_dir = tmp_path / "leases"
        self.table = tmp_path / "slots.json"
        self.clock = [1_000.0]
        self.cards = cards
        self.launcher = _StubLauncher(self.state_dir)
        rows = [
            {"slot_id": slot_id, "agent": "agent-1", "model": "model-1", "runner_class": "local", "env_var_names": []}
            for slot_id in slots
        ]
        self.table.write_text(json.dumps(rows), encoding="utf-8")

    def orchestrator(
        self,
        *,
        drafter: _StubDrafter | None = None,
        readiness: _StampedReadiness | None = None,
    ) -> SlotOrchestrator:
        seams = OrchestratorSeams(
            launcher=self.launcher,
            now=lambda: self.clock[0],
            sleep=lambda seconds: None,
            host_probe=lambda: HostReading(cpu_load=0.5, free_memory_mb=8_192.0),
            read_open_pr_files=lambda: frozenset(),
            read_intent_cards=lambda: tuple(self.cards),
            drafter=drafter,
            readiness=readiness,
        )
        return SlotOrchestrator(
            slot_table_path=self.table,
            state_dir=self.state_dir,
            lease_dir=self.lease_dir,
            grace_seconds=0.0,
            seams=seams,
        )

    def idle_rows(self) -> list[dict[str, Any]]:
        return [row for row in LaunchLedger(self.state_dir / "launch-ledger.jsonl").rows() if row.get("kind") == "idle"]

    def stage_rows(self) -> list[dict[str, Any]]:
        return StageLog(self.state_dir / STAGE_LOG_FILE).rows()


def _draft_card(card_id: str = "card-1", body: str = "v1") -> dict[str, object]:
    return {"entry_id": card_id, "files": [], "needs_draft": True, "body": body}


def _ready_card(
    card_id: str = "card-1", body: str = "v1", updated_at: str = "2026-01-01T00:00:00Z"
) -> dict[str, object]:
    return {"entry_id": card_id, "files": [], "launch_ready": True, "body": body, "updated_at": updated_at}


def _slot_state(payload: dict[str, Any], index: int = 0) -> str:
    slots: Any = payload["slots"]
    return str(slots[index]["state"])


def test_draft_failure_parks_card_across_slots_until_backoff_elapses(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, [_draft_card()])
    drafter = _StubDrafter(ok=False)
    orchestrator = harness.orchestrator(drafter=drafter)

    orchestrator.run_pass()
    assert drafter.calls == [("slot-1", "card-1")]
    pass_one_idle = {row["slot_id"]: row["cause"] for row in harness.idle_rows()}
    assert pass_one_idle["slot-1"] == CAUSE_DRAFT_FAILED

    harness.clock[0] += 60.0
    orchestrator.run_pass()
    assert drafter.calls == [("slot-1", "card-1")]
    pass_two_idle = [row for row in harness.idle_rows() if row["timestamp"] == harness.clock[0]]
    assert {row["slot_id"]: row["cause"] for row in pass_two_idle} == {
        "slot-1": CAUSE_ALL_CARDS_PARKED,
        "slot-2": CAUSE_ALL_CARDS_PARKED,
    }

    harness.clock[0] += DEFAULT_CARD_BACKOFF_SECONDS
    orchestrator.run_pass()
    assert drafter.calls == [("slot-1", "card-1"), ("slot-1", "card-1")]


def test_readiness_failure_parks_card_across_slots_until_backoff_elapses(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, [_ready_card()])
    readiness = _StampedReadiness("scope file missing")
    orchestrator = harness.orchestrator(readiness=readiness)

    orchestrator.run_pass()
    assert readiness.asked == ["card-1"]
    pass_one_idle = {row["slot_id"]: row["cause"] for row in harness.idle_rows()}
    assert pass_one_idle["slot-1"] == CAUSE_READINESS_REFUSED

    harness.clock[0] += 30.0
    orchestrator.run_pass()
    assert readiness.asked == ["card-1"]
    pass_two_idle = [row for row in harness.idle_rows() if row["timestamp"] == harness.clock[0]]
    assert {row["slot_id"]: row["cause"] for row in pass_two_idle} == {
        "slot-1": CAUSE_ALL_CARDS_PARKED,
        "slot-2": CAUSE_ALL_CARDS_PARKED,
    }

    readiness.refusal_text = None
    harness.clock[0] += DEFAULT_CARD_BACKOFF_SECONDS
    payload = orchestrator.run_pass()
    assert readiness.asked == ["card-1", "card-1"]
    assert _slot_state(payload) == "running"


def test_input_fingerprint_change_immediately_unparks_and_resets_attempts(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, [_ready_card()], slots=("slot-1",))
    readiness = _StampedReadiness("missing section", written_at=500.0)
    orchestrator = harness.orchestrator(readiness=readiness)

    for _ in range(DEFAULT_CARD_MAX_ATTEMPTS):
        orchestrator.run_pass()
        harness.clock[0] += DEFAULT_CARD_BACKOFF_SECONDS

    parking = SlotCardParking(harness.state_dir)
    state = parking.load().get("card-1")
    assert state is not None
    assert state.attempts == DEFAULT_CARD_MAX_ATTEMPTS

    harness.cards[0] = _ready_card(body="v2")
    orchestrator.run_pass()
    after_body_change = parking.load().get("card-1")
    assert after_body_change is not None
    assert after_body_change.attempts == 1

    readiness.written_at = 9_000.0
    readiness.refusal_text = None
    payload = orchestrator.run_pass()
    assert _slot_state(payload) == "running"
    assert parking.load().get("card-1") is None


def test_single_slot_claim_prevents_concurrent_attempts(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, [_draft_card()], slots=("slot-2",))
    drafter = _StubDrafter(ok=True)
    parking = SlotCardParking(harness.state_dir)
    entry = WorkEntry("card-1", "drafting")
    fp = card_input_fingerprint(entry, harness.cards[0], None)

    assert parking.claim_attempt("card-1", "slot-1", fp, now=1_000.0) is True
    assert parking.claim_attempt("card-1", "slot-2", fp, now=1_000.0) is False
    assert parking.is_parked("card-1", fingerprint=fp, now=1_000.0, slot_id="slot-2") is True

    harness.orchestrator(drafter=drafter).run_pass()
    assert drafter.calls == []
    assert [row["cause"] for row in harness.idle_rows()] == [CAUSE_ALL_CARDS_PARKED]

    parking.release_attempt("card-1", "slot-1")
    assert parking.load().get("card-1") is None
    harness.orchestrator(drafter=drafter).run_pass()
    assert drafter.calls == [("slot-2", "card-1")]


def test_attempt_cap_permanently_parks_and_logs_cause_and_cap(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, [_ready_card()], slots=("slot-1",))
    readiness = _StampedReadiness("base CI red", written_at=500.0)
    orchestrator = harness.orchestrator(readiness=readiness)

    for _ in range(DEFAULT_CARD_MAX_ATTEMPTS):
        orchestrator.run_pass()
        harness.clock[0] += DEFAULT_CARD_BACKOFF_SECONDS

    orchestrator.run_pass()
    assert len(readiness.asked) == DEFAULT_CARD_MAX_ATTEMPTS
    assert harness.idle_rows()[-1]["cause"] == CAUSE_ALL_CARDS_PARKED

    park_rows = [row for row in harness.stage_rows() if row["stage"] == STAGE_CARD_PARKED]
    assert len(park_rows) == 1
    assert park_rows[0]["card_id"] == "card-1"
    assert CAUSE_READINESS_REFUSED in park_rows[0]["detail"]
    assert "base CI red" in park_rows[0]["detail"]
    assert f"{DEFAULT_CARD_MAX_ATTEMPTS}/{DEFAULT_CARD_MAX_ATTEMPTS}" in park_rows[0]["detail"]
    assert "cap reached" in park_rows[0]["detail"]


def test_idle_cause_distinguishes_all_cards_parked_from_queue_empty(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, [], slots=("slot-1",))
    harness.orchestrator().run_pass()
    assert [row["cause"] for row in harness.idle_rows()] == [CAUSE_QUEUE_EMPTY]

    harness.cards.append(_draft_card())
    drafter = _StubDrafter(ok=False)
    orchestrator = harness.orchestrator(drafter=drafter)
    orchestrator.run_pass()
    harness.clock[0] += 10.0
    orchestrator.run_pass()
    assert [row["cause"] for row in harness.idle_rows()] == [
        CAUSE_QUEUE_EMPTY,
        CAUSE_DRAFT_FAILED,
        CAUSE_ALL_CARDS_PARKED,
    ]


def test_parking_state_persists_across_fresh_orchestrator_instances(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, [_draft_card()], slots=("slot-1",))
    drafter_one = _StubDrafter(ok=False)
    harness.orchestrator(drafter=drafter_one).run_pass()
    assert (harness.state_dir / CARD_PARKING_FILE).exists()
    assert drafter_one.calls == [("slot-1", "card-1")]

    harness.clock[0] += 15.0
    drafter_two = _StubDrafter(ok=False)
    harness.orchestrator(drafter=drafter_two).run_pass()
    assert drafter_two.calls == []
    assert harness.idle_rows()[-1]["cause"] == CAUSE_ALL_CARDS_PARKED

    harness.clock[0] += DEFAULT_CARD_BACKOFF_SECONDS
    harness.orchestrator(drafter=drafter_two).run_pass()
    assert drafter_two.calls == [("slot-1", "card-1")]
    persisted = SlotCardParking(harness.state_dir).load().get("card-1")
    assert persisted is not None
    assert persisted.attempts == 2


def test_readiness_exception_releases_claim_and_allows_retry(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, [_ready_card()], slots=("slot-1",))
    readiness = _StampedReadiness(None, error=RuntimeError("boom"))
    orchestrator = harness.orchestrator(readiness=readiness)

    with pytest.raises(RuntimeError, match="boom"):
        orchestrator.run_pass()
    assert SlotCardParking(harness.state_dir).load().get("card-1") is None

    readiness.error = None
    payload = orchestrator.run_pass()
    assert _slot_state(payload) == "running"


def test_draft_exception_releases_claim_and_allows_retry(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, [_draft_card()], slots=("slot-1",))
    drafter = _StubDrafter(ok=True, error=RuntimeError("draft boom"))
    orchestrator = harness.orchestrator(drafter=drafter)

    with pytest.raises(RuntimeError, match="draft boom"):
        orchestrator.run_pass()
    assert SlotCardParking(harness.state_dir).load().get("card-1") is None

    drafter.error = None
    orchestrator.run_pass()
    assert drafter.calls == [("slot-1", "card-1"), ("slot-1", "card-1")]


def test_check_readiness_skips_parking_writes_when_readiness_none_or_non_card(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, [_ready_card()], slots=("slot-1",))
    orchestrator = harness.orchestrator(readiness=None)

    payload = orchestrator.run_pass()
    assert _slot_state(payload) == "running"
    assert not (harness.state_dir / CARD_PARKING_FILE).exists()
