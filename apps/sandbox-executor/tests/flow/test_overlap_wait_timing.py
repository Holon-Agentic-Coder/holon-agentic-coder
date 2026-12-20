from __future__ import annotations

from pathlib import Path

import pytest
from sandbox_executor.flow import FlowContext, FlowStage, admission, admission_state
from sandbox_executor.flow.admission import record_admission
from sandbox_executor.flow.admission_decision import AdmissionDecision
from sandbox_executor.flow.admission_state import (
    ADMISSION_ADMITTED,
    BLOCKED_BY_PULL_REQUEST,
    AdmissionRecord,
    BlockedBy,
    admitted_record,
    blocked_record,
)
from sandbox_executor.flow.checkpoint import load_checkpoint

FIRST_REFUSAL = "2026-12-20T10:00:00.000Z"
SECOND_REFUSAL = "2026-12-20T10:05:00.000Z"
ADMITTED_AT = "2026-12-20T10:12:30.500Z"
LATER_RESUME = "2026-12-20T10:20:00.000Z"


def _blocked_entry(number: int) -> tuple[BlockedBy, ...]:
    return (BlockedBy(BLOCKED_BY_PULL_REQUEST, ("src/app.py",), number=number, branch=f"pr-{number}"),)


def _set_clock(monkeypatch: pytest.MonkeyPatch, *timestamps: str) -> None:
    readings = iter(timestamps)
    monkeypatch.setattr(admission_state, "utc_now", lambda: next(readings))


def _context(tmp_path: Path) -> tuple[FlowContext, Path]:
    checkpoint_path = tmp_path / "checkpoint.json"
    context = FlowContext(
        target_worktree=str(tmp_path),
        intent_data={"slug": "overlap-wait"},
        plan_branch="I-1-x/P-1-y/_",
        checkpoint_path=str(checkpoint_path),
        token_reduce=False,
    )
    return context, checkpoint_path


def _reload(checkpoint_path: Path) -> FlowContext:
    context = load_checkpoint(str(checkpoint_path)).context
    context.checkpoint_path = str(checkpoint_path)
    return context


def test_admission_record_serializes_and_round_trips_waited_until():
    without_wait = AdmissionRecord(ADMISSION_ADMITTED)
    assert "waited_until" not in without_wait.to_dict()

    with_wait = AdmissionRecord(ADMISSION_ADMITTED, waited_since=FIRST_REFUSAL, waited_until=ADMITTED_AT)
    serialized = with_wait.to_dict()
    assert serialized == {
        "state": ADMISSION_ADMITTED,
        "waited_since": FIRST_REFUSAL,
        "waited_until": ADMITTED_AT,
    }
    assert AdmissionRecord.from_dict(serialized) == with_wait

    malformed = AdmissionRecord.from_dict(
        {"state": ADMISSION_ADMITTED, "waited_since": FIRST_REFUSAL, "waited_until": 12345}
    )
    assert malformed is not None
    assert malformed.waited_since == FIRST_REFUSAL
    assert malformed.waited_until is None
    assert "waited_until" not in malformed.to_dict()


def test_admitted_record_sets_and_preserves_waited_until(monkeypatch):
    first_check = admitted_record(None, None, now=ADMITTED_AT)
    assert first_check.waited_since is None and first_check.waited_until is None

    blocked = blocked_record(None, _blocked_entry(7), FIRST_REFUSAL)
    explicit = admitted_record(None, blocked, now=ADMITTED_AT)
    assert explicit.waited_since == FIRST_REFUSAL
    assert explicit.waited_until == ADMITTED_AT

    _set_clock(monkeypatch, ADMITTED_AT)
    defaulted = admitted_record(None, blocked)
    assert defaulted.waited_since == FIRST_REFUSAL
    assert defaulted.waited_until == ADMITTED_AT

    resumed = admitted_record(None, explicit, now=LATER_RESUME)
    assert resumed.waited_since == FIRST_REFUSAL
    assert resumed.waited_until == ADMITTED_AT


def test_repeated_refusals_and_admission_record_one_overlap_wait_in_checkpoint(tmp_path, monkeypatch):
    _set_clock(monkeypatch, FIRST_REFUSAL, SECOND_REFUSAL, ADMITTED_AT)
    context, checkpoint_path = _context(tmp_path)

    first_refusal = AdmissionDecision(False, blocked_by=_blocked_entry(7))
    second_refusal = AdmissionDecision(False, blocked_by=_blocked_entry(8))

    assert not record_admission(context, first_refusal).admitted
    assert not record_admission(context, second_refusal).admitted

    reloaded_blocked = _reload(checkpoint_path)
    assert reloaded_blocked.admission is not None
    assert reloaded_blocked.admission["state"] == "blocked"
    assert reloaded_blocked.admission["blocked_since"] == FIRST_REFUSAL
    assert "overlap_wait" not in reloaded_blocked.step_timings
    assert not any("overlap wait ended" in line for line in context.logs)

    assert record_admission(reloaded_blocked, AdmissionDecision(True)).admitted

    reloaded_admitted = _reload(checkpoint_path)
    assert reloaded_admitted.admission == {
        "state": ADMISSION_ADMITTED,
        "waited_since": FIRST_REFUSAL,
        "waited_until": ADMITTED_AT,
    }
    assert reloaded_admitted.step_timings["overlap_wait"] == {
        "stage": FlowStage.EXECUTE.value,
        "wall_seconds": 750.5,
        "metadata": {"start_time": FIRST_REFUSAL, "end_time": ADMITTED_AT},
    }
    expected_log = f"Stage 3 admission: overlap wait ended ({FIRST_REFUSAL} -> {ADMITTED_AT}, elapsed=750.50s)"
    assert any(line.endswith(f"] {expected_log}") for line in reloaded_blocked.logs)


def test_already_admitted_resume_preserves_overlap_wait_without_duplicate_log(tmp_path, monkeypatch):
    _set_clock(monkeypatch, FIRST_REFUSAL, ADMITTED_AT, LATER_RESUME)
    context, checkpoint_path = _context(tmp_path)

    record_admission(context, AdmissionDecision(False, blocked_by=_blocked_entry(7)))
    record_admission(context, AdmissionDecision(True))

    resumed = _reload(checkpoint_path)
    resumed.logs.clear()
    assert record_admission(resumed, AdmissionDecision(True)).admitted

    reloaded = _reload(checkpoint_path)
    assert reloaded.admission == {
        "state": ADMISSION_ADMITTED,
        "waited_since": FIRST_REFUSAL,
        "waited_until": ADMITTED_AT,
    }
    assert reloaded.step_timings["overlap_wait"] == {
        "stage": FlowStage.EXECUTE.value,
        "wall_seconds": 750.5,
        "metadata": {"start_time": FIRST_REFUSAL, "end_time": ADMITTED_AT},
    }
    assert not any("overlap wait ended" in line for line in resumed.logs)


def test_failed_save_admission_rolls_back_overlap_wait_and_skips_log(tmp_path, monkeypatch):
    _set_clock(monkeypatch, FIRST_REFUSAL, ADMITTED_AT)
    context, _checkpoint_path = _context(tmp_path)
    record_admission(context, AdmissionDecision(False, blocked_by=_blocked_entry(7)))

    monkeypatch.setattr(admission, "save_admission", lambda _context, _record: "disk full")
    decision = record_admission(context, AdmissionDecision(True))

    assert not decision.admitted
    assert decision.reason == "the admission state could not be recorded: disk full"
    assert "overlap_wait" not in context.step_timings
    assert not any("overlap wait ended" in line for line in context.logs)


def test_clock_skew_clamps_overlap_wait_wall_seconds_to_zero(tmp_path, monkeypatch):
    _set_clock(monkeypatch, SECOND_REFUSAL, FIRST_REFUSAL)
    context, checkpoint_path = _context(tmp_path)
    record_admission(context, AdmissionDecision(False, blocked_by=_blocked_entry(7)))
    assert record_admission(context, AdmissionDecision(True)).admitted

    reloaded = _reload(checkpoint_path)
    assert reloaded.step_timings["overlap_wait"]["wall_seconds"] == 0.0
