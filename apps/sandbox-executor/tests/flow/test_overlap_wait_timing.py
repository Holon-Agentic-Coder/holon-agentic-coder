from __future__ import annotations

import json
from pathlib import Path

import pytest
from sandbox_executor.flow import FlowContext, StageStatus, admission, admission_state
from sandbox_executor.flow.admission import (
    AdmissionConflict,
    AdmissionDecision,
    admission_stage_failure,
    record_admission,
)
from sandbox_executor.flow.admission_state import (
    ADMISSION_ADMITTED,
    ADMISSION_BLOCKED,
    BLOCKED_BY_PULL_REQUEST,
    AdmissionRecord,
    BlockedBy,
    admitted_record,
    blocked_record,
)
from sandbox_executor.flow.checkpoint import load_checkpoint

T1 = "2026-12-20T01:00:00.000000Z"
T2 = "2026-12-20T01:05:00.000000Z"
T3 = "2026-12-20T01:12:30.500000Z"
T4 = "2026-12-20T02:00:00.000000Z"


ENTRY_7 = BlockedBy(BLOCKED_BY_PULL_REQUEST, ("src/app.py",), number=7, branch="I-7/P-1/E-1/_")
ENTRY_8 = BlockedBy(BLOCKED_BY_PULL_REQUEST, ("src/app.py",), number=8, branch="I-8/P-1/E-1/_")


def _context(tmp_path: Path) -> tuple[FlowContext, Path]:
    checkpoint_path = tmp_path / "checkpoint.json"
    context = FlowContext(
        target_worktree=str(tmp_path),
        intent_data={"slug": "overlap-wait"},
        checkpoint_path=str(checkpoint_path),
    )
    return context, checkpoint_path


def _patch_clock(monkeypatch: pytest.MonkeyPatch, *timestamps: str) -> None:
    readings = iter(timestamps)
    for module in (admission, admission_state):
        monkeypatch.setattr(module, "utc_now_z", lambda: next(readings))


def test_admitted_record_sets_waited_until_and_round_trips():
    blocked = blocked_record(None, (ENTRY_7,), T1)
    admitted = admitted_record(None, blocked, now=T2)
    assert admitted.waited_since == T1
    assert admitted.waited_until == T2
    serialized = admitted.to_dict()
    assert serialized == {"state": ADMISSION_ADMITTED, "waited_since": T1, "waited_until": T2}
    assert AdmissionRecord.from_dict(serialized) == admitted


def test_admitted_record_defaults_waited_until_to_utc_now(monkeypatch):
    _patch_clock(monkeypatch, T2)
    blocked = blocked_record(None, (ENTRY_7,), T1)
    admitted = admitted_record(None, blocked)
    assert admitted.waited_since == T1
    assert admitted.waited_until == T2


def test_admitted_record_preserves_waited_until_on_resume():
    blocked = blocked_record(None, (ENTRY_7,), T1)
    admitted = admitted_record(None, blocked, now=T2)
    resumed = admitted_record(None, admitted, now=T3)
    assert resumed.waited_since == T1
    assert resumed.waited_until == T2


def test_admitted_record_without_previous_wait_omits_waited_until():
    first = admitted_record(None, None)
    assert first.waited_since is None and first.waited_until is None
    assert first.to_dict() == {"state": ADMISSION_ADMITTED}
    undated = admitted_record(None, AdmissionRecord(ADMISSION_BLOCKED))
    assert undated.waited_since is None and undated.waited_until is None
    assert undated.to_dict() == {"state": ADMISSION_ADMITTED}


def test_from_dict_ignores_non_string_waited_until():
    parsed = AdmissionRecord.from_dict({"state": ADMISSION_ADMITTED, "waited_since": T1, "waited_until": 123})
    assert parsed is not None
    assert parsed.waited_since == T1
    assert parsed.waited_until is None
    assert parsed.to_dict() == {"state": ADMISSION_ADMITTED, "waited_since": T1}


def test_repeated_overlap_refusals_and_admission_record_one_overlap_wait(tmp_path, monkeypatch):
    _patch_clock(monkeypatch, T1, T2, T3)
    context, checkpoint_path = _context(tmp_path)

    first_refusal = record_admission(context, AdmissionDecision(False, blocked_by=(ENTRY_7,)))
    assert not first_refusal.admitted
    first_disk = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    assert first_disk["admission"]["state"] == ADMISSION_BLOCKED
    assert first_disk["admission"]["blocked_since"] == T1
    assert "overlap_wait" not in first_disk["context"]["step_timings"]

    second_refusal = record_admission(context, AdmissionDecision(False, blocked_by=(ENTRY_8,)))
    assert not second_refusal.admitted
    second_disk = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    assert second_disk["admission"]["blocked_since"] == T1
    assert "overlap_wait" not in second_disk["context"]["step_timings"]

    admitted = record_admission(context, AdmissionDecision(True))
    assert admitted.admitted
    admitted_disk = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    assert admitted_disk["admission"] == {"state": ADMISSION_ADMITTED, "waited_since": T1, "waited_until": T3}
    assert admitted_disk["context"]["step_timings"]["overlap_wait"] == {
        "wall_seconds": 750.5,
        "stage": "execute",
        "metadata": {"start_time": T1, "end_time": T3},
    }
    expected_log = f"Stage 3 admission: overlap wait ended ({T1} -> {T3}, elapsed=750.50s)"
    assert any(line.endswith(f"] {expected_log}") for line in context.logs)


def test_resuming_already_admitted_flow_does_not_overwrite_or_relog_overlap_wait(tmp_path, monkeypatch):
    _patch_clock(monkeypatch, T1, T3, T4)
    context, checkpoint_path = _context(tmp_path)
    record_admission(context, AdmissionDecision(False, blocked_by=(ENTRY_7,)))
    record_admission(context, AdmissionDecision(True))

    resumed = load_checkpoint(str(checkpoint_path)).context
    resumed.checkpoint_path = str(checkpoint_path)
    resumed.logs.clear()
    record_admission(resumed, AdmissionDecision(True))

    disk = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    assert disk["admission"] == {"state": ADMISSION_ADMITTED, "waited_since": T1, "waited_until": T3}
    assert disk["context"]["step_timings"]["overlap_wait"] == {
        "wall_seconds": 750.5,
        "stage": "execute",
        "metadata": {"start_time": T1, "end_time": T3},
    }
    assert not any("overlap wait ended" in line for line in resumed.logs)


def test_first_check_admission_records_no_overlap_wait_timing_or_log(tmp_path):
    context, checkpoint_path = _context(tmp_path)
    assert record_admission(context, AdmissionDecision(True)).admitted
    disk = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    assert disk["admission"] == {"state": ADMISSION_ADMITTED}
    assert "overlap_wait" not in disk["context"]["step_timings"]
    assert not any("overlap wait ended" in line for line in context.logs)


def test_save_admission_failure_rolls_back_overlap_wait_step_timing(tmp_path, monkeypatch):
    _patch_clock(monkeypatch, T1, T2)
    context, _checkpoint_path = _context(tmp_path)
    record_admission(context, AdmissionDecision(False, blocked_by=(ENTRY_7,)))
    monkeypatch.setattr(admission, "save_admission", lambda _ctx, _record: "disk full")

    failed = record_admission(context, AdmissionDecision(True))
    assert not failed.admitted
    assert "overlap_wait" not in context.step_timings
    assert not any("overlap wait ended" in line for line in context.logs)


def test_override_record_failure_rolls_back_overlap_wait_step_timing(tmp_path, monkeypatch):
    _patch_clock(monkeypatch, T1, T2)
    context, checkpoint_path = _context(tmp_path)
    context.plan_branch = "I-9/P-1/_"
    record_admission(context, AdmissionDecision(False, blocked_by=(ENTRY_7,)))

    overridden = AdmissionDecision(
        True,
        conflicts=(AdmissionConflict("PR #7", ("src/app.py",)),),
        overridden=True,
    )
    monkeypatch.setattr(admission, "check_admission", lambda ctx, *_args, **_kwargs: record_admission(ctx, overridden))
    monkeypatch.setattr(admission, "override_already_recorded", lambda _wt, _branch: False)
    monkeypatch.setattr(admission, "_record_admission_override", lambda _ctx, _decision: "push rejected")

    result = admission_stage_failure(context, T2)
    assert result is not None and result.status == StageStatus.FAILED
    assert "overlap_wait" not in context.step_timings
    disk = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    assert disk["admission"]["state"] == ADMISSION_BLOCKED
    assert disk["admission"]["blocked_since"] == T1
    assert "overlap_wait" not in disk["context"]["step_timings"]
