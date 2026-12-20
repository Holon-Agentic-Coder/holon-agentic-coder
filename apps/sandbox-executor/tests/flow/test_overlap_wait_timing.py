from __future__ import annotations

import json
from pathlib import Path

import pytest
from sandbox_executor.flow import FlowContext, FlowStage, admission, admission_state
from sandbox_executor.flow.admission import record_admission
from sandbox_executor.flow.admission_decision import AdmissionDecision
from sandbox_executor.flow.admission_state import BLOCKED_BY_PULL_REQUEST, AdmissionRecord, BlockedBy


def _context(tmp_path: Path) -> tuple[FlowContext, Path]:
    checkpoint_path = tmp_path / "checkpoint.json"
    context = FlowContext(
        target_worktree=str(tmp_path),
        intent_data={"slug": "overlap-wait"},
        plan_branch="I-100-own/P-101-test/_",
        checkpoint_path=str(checkpoint_path),
        token_reduce=False,
    )
    return context, checkpoint_path


def _blocked_decision(number: int, path: str) -> AdmissionDecision:
    blocker = BlockedBy(
        kind=BLOCKED_BY_PULL_REQUEST,
        files=(path,),
        number=number,
        branch=f"I-{number}/P-{number}/E-{number}/_",
    )
    return AdmissionDecision(admitted=False, blocked_by=(blocker,))


def _clock(monkeypatch: pytest.MonkeyPatch, *times: str) -> None:
    readings = iter(times)
    monkeypatch.setattr(admission_state, "utc_now", lambda: next(readings))


def _wait_ended_logs(context: FlowContext) -> list[str]:
    return [line for line in context.logs if "Stage 3 admission: overlap wait ended (" in line]


def test_repeated_refusals_preserve_first_blocked_since_and_admit_records_one_wait(tmp_path, monkeypatch):
    t1 = "2026-12-20T10:00:00.000Z"
    t2 = "2026-12-20T10:05:00.000Z"
    t3 = "2026-12-20T10:12:30.500Z"
    _clock(monkeypatch, t1, t2, t3)
    context, checkpoint_path = _context(tmp_path)

    first = record_admission(context, _blocked_decision(7, "src/app.py"))
    assert not first.admitted
    saved_first = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    assert saved_first["admission"]["state"] == "blocked"
    assert saved_first["admission"]["blocked_since"] == t1
    assert "waited_until" not in saved_first["admission"]
    assert "overlap_wait" not in saved_first["context"]["step_timings"]

    second = record_admission(context, _blocked_decision(9, "src/app.py"))
    assert not second.admitted
    saved_second = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    assert saved_second["admission"]["state"] == "blocked"
    assert saved_second["admission"]["blocked_since"] == t1
    assert "waited_until" not in saved_second["admission"]
    assert "overlap_wait" not in saved_second["context"]["step_timings"]
    assert _wait_ended_logs(context) == []

    admitted = record_admission(context, AdmissionDecision(admitted=True))
    assert admitted.admitted
    saved_admitted = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    assert saved_admitted["admission"] == {
        "state": "admitted",
        "waited_since": t1,
        "waited_until": t3,
    }
    assert saved_admitted["context"]["step_timings"]["overlap_wait"] == {
        "stage": FlowStage.EXECUTE.value,
        "wall_seconds": 750.5,
        "metadata": {"start_time": t1, "end_time": t3},
    }
    assert len(_wait_ended_logs(context)) == 1
    expected_log = f"Stage 3 admission: overlap wait ended ({t1} -> {t3}, elapsed=750.50s)"
    assert _wait_ended_logs(context)[0].endswith(expected_log)


def test_re_admission_after_admitted_preserves_wait_timing_without_relogging(tmp_path, monkeypatch):
    t1 = "2026-12-20T10:00:00.000Z"
    t2 = "2026-12-20T10:02:00.000Z"
    t3 = "2026-12-20T10:10:00.000Z"
    _clock(monkeypatch, t1, t2, t3)
    context, checkpoint_path = _context(tmp_path)

    record_admission(context, _blocked_decision(7, "src/app.py"))
    record_admission(context, AdmissionDecision(admitted=True))
    record_admission(context, AdmissionDecision(admitted=True))

    saved = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    assert saved["admission"] == {
        "state": "admitted",
        "waited_since": t1,
        "waited_until": t2,
    }
    assert saved["context"]["step_timings"]["overlap_wait"] == {
        "stage": FlowStage.EXECUTE.value,
        "wall_seconds": 120.0,
        "metadata": {"start_time": t1, "end_time": t2},
    }
    assert len(_wait_ended_logs(context)) == 1


def test_first_check_admission_records_no_wait_fields_or_timing(tmp_path):
    context, checkpoint_path = _context(tmp_path)
    decision = record_admission(context, AdmissionDecision(admitted=True))
    assert decision.admitted
    saved = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    assert saved["admission"] == {"state": "admitted"}
    assert "overlap_wait" not in saved["context"]["step_timings"]
    assert _wait_ended_logs(context) == []


def test_admission_record_from_dict_round_trips_waited_until_and_ignores_malformed():
    valid = AdmissionRecord.from_dict(
        {
            "state": "admitted",
            "waited_since": "2026-12-20T10:00:00.000Z",
            "waited_until": "2026-12-20T10:05:00.000Z",
        }
    )
    assert valid is not None
    assert valid.waited_until == "2026-12-20T10:05:00.000Z"
    assert valid.to_dict() == {
        "state": "admitted",
        "waited_since": "2026-12-20T10:00:00.000Z",
        "waited_until": "2026-12-20T10:05:00.000Z",
    }
    malformed = AdmissionRecord.from_dict({"state": "admitted", "waited_until": 12345})
    assert malformed is not None
    assert malformed.waited_until is None
    assert malformed.to_dict() == {"state": "admitted"}


def test_save_admission_failure_restores_step_timings_and_does_not_log(tmp_path, monkeypatch):
    t1 = "2026-12-20T10:00:00.000Z"
    t2 = "2026-12-20T10:03:00.000Z"
    _clock(monkeypatch, t1, t2)
    context, _checkpoint_path = _context(tmp_path)
    record_admission(context, _blocked_decision(7, "src/app.py"))

    monkeypatch.setattr(admission, "save_admission", lambda ctx, rec: "disk full")
    decision = record_admission(context, AdmissionDecision(admitted=True))
    assert not decision.admitted
    assert decision.reason == "the admission state could not be recorded: disk full"
    assert "overlap_wait" not in context.step_timings
    assert _wait_ended_logs(context) == []


def test_clock_skew_clamps_overlap_wait_elapsed_to_zero(tmp_path, monkeypatch):
    t1 = "2026-12-20T10:05:00.000Z"
    t2 = "2026-12-20T10:04:00.000Z"
    _clock(monkeypatch, t1, t2)
    context, checkpoint_path = _context(tmp_path)

    record_admission(context, _blocked_decision(7, "src/app.py"))
    admitted = record_admission(context, AdmissionDecision(admitted=True))
    assert admitted.admitted
    saved = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    assert saved["context"]["step_timings"]["overlap_wait"]["wall_seconds"] == 0.0
    assert _wait_ended_logs(context)[0].endswith(f"Stage 3 admission: overlap wait ended ({t1} -> {t2}, elapsed=0.00s)")
