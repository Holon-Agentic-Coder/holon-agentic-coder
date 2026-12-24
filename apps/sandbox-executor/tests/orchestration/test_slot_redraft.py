from __future__ import annotations

import json
from pathlib import Path

import pytest
from sandbox_executor.orchestration.flow_exit import flow_state_path
from sandbox_executor.orchestration.host_limits import HostReading
from sandbox_executor.orchestration.slot_drafting import DraftDispatcher
from sandbox_executor.orchestration.slot_orchestrator import LaunchedChild, OrchestratorSeams, SlotOrchestrator
from sandbox_executor.orchestration.slot_redraft import DEFAULT_REDRAFT_CAP, ParkedDraft, RedraftingDispatcher
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.work_queue import WorkEntry

_ROW = SlotRow(slot_id="slot-1", agent="agent-1", model="model-1", runner_class="local", env_var_names=(), enabled=True)
_ENTRY = WorkEntry(entry_id="card-1", pick_class="drafting")


class _ScriptedDrafter:
    def __init__(self, results: list[bool] | None = None) -> None:
        self.calls: list[tuple[str, str | None]] = []
        self._results = list(results or [])

    def draft_with_refusal(self, row: SlotRow, entry: WorkEntry, refusal: str | None) -> bool:
        self.calls.append((entry.entry_id, refusal))
        return self._results.pop(0) if self._results else True


class _ScriptedReadiness:
    def __init__(self, refusals: list[str | None]) -> None:
        self.checks = 0
        self._refusals = list(refusals)

    def refusal(self, entry: WorkEntry) -> str | None:
        self.checks += 1
        return self._refusals.pop(0)


class _AlwaysRefusing:
    def refusal(self, entry: WorkEntry) -> str | None:
        return f"{entry.entry_id} lacks acceptance criteria"


def test_the_default_redraft_cap_is_two() -> None:
    assert DEFAULT_REDRAFT_CAP == 2


def test_a_draft_ready_on_the_first_attempt_writes_once_and_parks_nothing() -> None:
    drafter, parked = _ScriptedDrafter(), []
    dispatcher = RedraftingDispatcher(drafter, _ScriptedReadiness([None]), parked.append, retry_cap=2)
    assert dispatcher.draft(_ROW, _ENTRY) is True
    assert drafter.calls == [("card-1", None)]
    assert parked == []


def test_a_refusal_then_ready_redrafts_once_with_the_refusal_text() -> None:
    drafter, parked = _ScriptedDrafter(), []
    dispatcher = RedraftingDispatcher(drafter, _ScriptedReadiness(["missing scope", None]), parked.append, retry_cap=2)
    assert dispatcher.draft(_ROW, _ENTRY) is True
    assert drafter.calls == [("card-1", None), ("card-1", "missing scope")]
    assert parked == []


def test_a_repeated_refusal_redrafts_up_to_the_cap_then_parks_once_with_the_last_reason() -> None:
    drafter, parked = _ScriptedDrafter(), []
    readiness = _ScriptedReadiness(["first refusal", "second refusal", "third refusal"])
    dispatcher = RedraftingDispatcher(drafter, readiness, parked.append)
    assert dispatcher.draft(_ROW, _ENTRY) is False
    assert drafter.calls == [("card-1", None), ("card-1", "first refusal"), ("card-1", "second refusal")]
    assert parked == [ParkedDraft(entry_id="card-1", reason="third refusal", attempts=3)]


def test_a_zero_cap_never_redrafts_and_parks_on_the_first_refusal() -> None:
    drafter, parked = _ScriptedDrafter(), []
    readiness = _ScriptedReadiness(["missing scope"])
    assert RedraftingDispatcher(drafter, readiness, parked.append, retry_cap=0).draft(_ROW, _ENTRY) is False
    assert drafter.calls == [("card-1", None)]
    assert readiness.checks == 1
    assert parked == [ParkedDraft(entry_id="card-1", reason="missing scope", attempts=1)]


def test_a_drafting_failure_on_the_first_attempt_skips_readiness_and_parking() -> None:
    drafter, parked = _ScriptedDrafter([False]), []
    readiness = _ScriptedReadiness([])
    assert RedraftingDispatcher(drafter, readiness, parked.append, retry_cap=2).draft(_ROW, _ENTRY) is False
    assert readiness.checks == 0
    assert parked == []


def test_a_drafting_failure_on_a_redraft_returns_false_without_parking() -> None:
    drafter, parked = _ScriptedDrafter([True, False]), []
    dispatcher = RedraftingDispatcher(drafter, _ScriptedReadiness(["missing scope"]), parked.append, retry_cap=2)
    assert dispatcher.draft(_ROW, _ENTRY) is False
    assert drafter.calls == [("card-1", None), ("card-1", "missing scope")]
    assert parked == []


def test_a_negative_cap_is_rejected_at_construction() -> None:
    with pytest.raises(ValueError, match="retry_cap"):
        RedraftingDispatcher(_ScriptedDrafter(), _ScriptedReadiness([]), [].append, retry_cap=-1)


def test_each_call_starts_fresh_for_another_entry() -> None:
    drafter, parked = _ScriptedDrafter(), []
    dispatcher = RedraftingDispatcher(
        drafter, _ScriptedReadiness(["refusal a", "refusal b"]), parked.append, retry_cap=0
    )
    other_entry = WorkEntry(entry_id="card-2", pick_class="drafting")
    assert dispatcher.draft(_ROW, _ENTRY) is False
    assert dispatcher.draft(_ROW, other_entry) is False
    assert drafter.calls == [("card-1", None), ("card-2", None)]
    assert parked == [
        ParkedDraft(entry_id="card-1", reason="refusal a", attempts=1),
        ParkedDraft(entry_id="card-2", reason="refusal b", attempts=1),
    ]


class _RedraftStubLauncher:
    def __init__(self, state_dir: Path) -> None:
        self.launched: list[str] = []
        self._state_dir = state_dir

    def launch(self, row: SlotRow, child_env: dict[str, str]) -> LaunchedChild:
        self.launched.append(row.slot_id)
        flow_state_path(self._state_dir, row.slot_id).unlink(missing_ok=True)
        return LaunchedChild(poll=lambda: None)

    def reap(self) -> dict[str, int]:
        return {}


def _write_single_slot_table(tmp_path: Path) -> Path:
    path = tmp_path / "slots.json"
    row = {"slot_id": "slot-1", "agent": "agent-1", "model": "model-1", "runner_class": "local", "env_var_names": []}
    path.write_text(json.dumps([row]), encoding="utf-8")
    return path


_DRAFT_CARD: dict[str, object] = {"entry_id": "card-1", "files": [], "needs_draft": True}


def _run_draft_pass(tmp_path: Path, drafter: DraftDispatcher) -> list[dict[str, object]]:
    state_dir = tmp_path / "state"
    seams = OrchestratorSeams(
        launcher=_RedraftStubLauncher(state_dir),
        now=lambda: 1_000.0,
        sleep=lambda seconds: None,
        host_probe=lambda: HostReading(cpu_load=0.5, free_memory_mb=8_192.0),
        read_open_pr_files=lambda: frozenset(),
        read_intent_cards=lambda: (_DRAFT_CARD,),
        drafter=drafter,
    )
    SlotOrchestrator(
        slot_table_path=_write_single_slot_table(tmp_path),
        state_dir=state_dir,
        lease_dir=tmp_path / "leases",
        seams=seams,
    ).run_pass()
    lines = (state_dir / "launch-ledger.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def test_a_ready_redrafted_intent_records_a_drafting_launch_row(tmp_path: Path) -> None:
    parked: list[ParkedDraft] = []
    dispatcher: DraftDispatcher = RedraftingDispatcher(
        _ScriptedDrafter(), _ScriptedReadiness(["missing scope", None]), parked.append
    )
    rows = _run_draft_pass(tmp_path, dispatcher)
    (launch_row,) = [row for row in rows if row["kind"] == "launch"]
    assert (launch_row["entry_class"], launch_row["outcome"]) == ("drafting", "launched")
    assert parked == []


def test_a_parked_intent_records_a_failed_draft_row(tmp_path: Path) -> None:
    parked: list[ParkedDraft] = []
    dispatcher: DraftDispatcher = RedraftingDispatcher(
        _ScriptedDrafter(), _AlwaysRefusing(), parked.append, retry_cap=1
    )
    rows = _run_draft_pass(tmp_path, dispatcher)
    (launch_row,) = [row for row in rows if row["kind"] == "launch"]
    assert (launch_row["entry_class"], launch_row["outcome"]) == ("drafting", "failed")
    assert [row["cause"] for row in rows if row["kind"] == "idle"] == ["draft_failed"]
    assert parked == [ParkedDraft(entry_id="card-1", reason="card-1 lacks acceptance criteria", attempts=2)]
