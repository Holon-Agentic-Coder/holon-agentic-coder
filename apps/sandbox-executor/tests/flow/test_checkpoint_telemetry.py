from __future__ import annotations

import argparse
import json
import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.cli.commands import _flow_launch_admission
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus, limit_wait, target_sync
from sandbox_executor.flow.checkpoint import load_checkpoint, save_checkpoint
from sandbox_executor.flow.review.ci_inspection import _record_ci_wait_timing
from sandbox_executor.flow.target_sync_result import SyncBoundary, SyncRequest, SyncResult
from sandbox_executor.flow.telemetry import (
    record_overhead_timing,
    record_overhead_to_dir,
    record_step_timing,
    record_token_usage,
    summarize_stage_timings,
    sync_context_telemetry,
)
from sandbox_executor.flow_observability_overhead import DEFAULT_OVERHEAD_LOG_RELPATH, read_overhead_rows

from tests.flow.sleep_patch import time_with_sleep


def _context_with_stage_results(**stages: StageResult) -> FlowContext:
    context = FlowContext(target_worktree=".", token_reduce=False)
    context.stage_results.update(stages)
    return context


def test_context_to_dict_from_dict_round_trips_telemetry_dicts():
    context = FlowContext(token_reduce=False)
    context.step_timings["intent"] = {"wall_seconds": 2.5, "stage": "intent"}
    context.token_usage["turn_1"] = {"input_tokens": 100, "output_tokens": 25}

    restored = FlowContext.from_dict(context.to_dict())

    assert restored.step_timings == context.step_timings
    assert restored.token_usage == context.token_usage


def test_context_from_dict_defaults_missing_and_null_telemetry_to_empty_dicts():
    restored = FlowContext.from_dict({"target_worktree": ".", "step_timings": None, "token_usage": None})

    assert restored.step_timings == {}
    assert restored.token_usage == {}
    assert FlowContext.from_dict({"target_worktree": "."}).step_timings == {}


def test_save_and_load_checkpoint_round_trip_telemetry_through_disk(tmp_path: Path):
    context = _context_with_stage_results(
        execute=StageResult(
            stage=FlowStage.EXECUTE,
            status=StageStatus.SUCCESS,
            start_time="2026-01-01T00:00:00Z",
            end_time="2026-01-01T00:00:05Z",
            payload={"token_usage": {"input_tokens": 40, "output_tokens": 8, "total_tokens": 48}},
        ),
    )
    record_token_usage(context, "turn_1", {"input_tokens": 60, "output_tokens": 12})

    saved_path = save_checkpoint(context, str(tmp_path / "checkpoint.json"))
    reloaded = load_checkpoint(saved_path)

    assert reloaded.context.step_timings["execute"] == {"stage": "execute", "wall_seconds": 5.0}
    assert reloaded.context.token_usage["execute"] == {"input_tokens": 40, "output_tokens": 8, "total_tokens": 48}
    assert reloaded.context.token_usage["turn_1"] == {"input_tokens": 60, "output_tokens": 12}
    assert reloaded.context.token_usage["totals"] == {
        "input_tokens": 100,
        "output_tokens": 20,
        "total_tokens": 48,
    }
    on_disk = json.loads(Path(saved_path).read_text(encoding="utf-8"))
    assert on_disk["context"]["step_timings"]["execute"]["wall_seconds"] == 5.0


def test_summarize_stage_timings_skips_stages_without_usable_timestamps():
    stage_results = {
        "intent": StageResult(stage=FlowStage.INTENT, status=StageStatus.SUCCESS),
        "plan": StageResult(stage=FlowStage.PLAN, start_time="not-a-time", end_time="2026-01-01T00:00:00Z"),
        "execute": StageResult(
            stage=FlowStage.EXECUTE,
            status=StageStatus.SUCCESS,
            start_time="2026-01-01T00:00:00+00:00",
            end_time="2026-01-01T00:01:30Z",
        ),
    }

    timings = summarize_stage_timings(stage_results)

    assert timings == {"execute": {"stage": "execute", "wall_seconds": 90.0}}


def test_sync_context_telemetry_aggregates_payload_token_usage_totals():
    context = _context_with_stage_results(
        intent=StageResult(stage=FlowStage.INTENT, payload={"token_usage": {"input_tokens": 5, "output_tokens": 1}}),
        plan=StageResult(stage=FlowStage.PLAN, payload={"token_usage": {"input_tokens": 7, "cached_tokens": 3}}),
    )

    sync_context_telemetry(context)

    assert context.token_usage["intent"] == {"input_tokens": 5, "output_tokens": 1}
    assert context.token_usage["plan"] == {"input_tokens": 7, "cached_tokens": 3}
    assert context.token_usage["totals"] == {"input_tokens": 12, "output_tokens": 1, "cached_tokens": 3}


def test_repeated_sync_does_not_double_count_totals():
    context = _context_with_stage_results(
        execute=StageResult(stage=FlowStage.EXECUTE, payload={"token_usage": {"input_tokens": 9, "output_tokens": 3}}),
    )

    sync_context_telemetry(context)
    sync_context_telemetry(context)

    assert context.token_usage["totals"] == {"input_tokens": 9, "output_tokens": 3}


def test_sync_preserves_manually_recorded_step_timings_and_token_scopes():
    context = _context_with_stage_results(
        execute=StageResult(
            stage=FlowStage.EXECUTE,
            status=StageStatus.SUCCESS,
            start_time="2026-01-01T00:00:00Z",
            end_time="2026-01-01T00:00:04Z",
        ),
    )
    record_step_timing(context, "execute", 99.0, stage="execute", metadata={"note": "manual"})
    record_step_timing(context, "repair-turn-2", 1.5)
    record_token_usage(context, "turn_2", {"input_tokens": 11, "output_tokens": 2})

    sync_context_telemetry(context)

    assert context.step_timings["execute"] == {"wall_seconds": 99.0, "stage": "execute", "metadata": {"note": "manual"}}
    assert context.step_timings["repair-turn-2"] == {"wall_seconds": 1.5}
    assert context.token_usage["turn_2"] == {"input_tokens": 11, "output_tokens": 2}
    assert context.token_usage["totals"] == {"input_tokens": 11, "output_tokens": 2}


def test_sync_never_raises_on_empty_or_partial_stage_results():
    context = _context_with_stage_results(
        review=StageResult(stage=FlowStage.REVIEW, status=StageStatus.HALTED_FOR_HUMAN, payload=None),
    )

    sync_context_telemetry(context)

    empty = _context_with_stage_results()
    sync_context_telemetry(empty)

    assert context.step_timings == {}
    assert context.token_usage == {"totals": {}}
    assert empty.step_timings == {}


def test_legacy_checkpoint_without_telemetry_keys_loads_with_empty_defaults(tmp_path: Path):
    legacy = {
        "schema_version": 1,
        "intent_slug": "legacy",
        "current_stage": "intent",
        "completed_stages": [],
        "context": {"target_worktree": str(tmp_path), "stage_results": {}},
        "timestamp": "2026-01-01T00:00:00.000Z",
    }
    legacy_path = tmp_path / "legacy-checkpoint.json"
    legacy_path.write_text(json.dumps(legacy), encoding="utf-8")

    reloaded = load_checkpoint(str(legacy_path))

    assert reloaded.context.step_timings == {}
    assert reloaded.context.token_usage == {}


def _overhead_rows(worktree: Path) -> list[dict[str, Any]]:
    log_path = worktree / DEFAULT_OVERHEAD_LOG_RELPATH
    return read_overhead_rows(log_path)


class _FakeMonotonic:
    def __init__(self, readings: list[float]) -> None:
        self.readings = list(readings)
        self.reads = 0

    def __call__(self) -> float:
        self.reads += 1
        return self.readings.pop(0)


def _patch_monotonic(monkeypatch: pytest.MonkeyPatch, module: Any, readings: list[float]) -> _FakeMonotonic:
    fake = _FakeMonotonic(readings)
    fake_time = time_with_sleep(lambda _seconds: None)
    fake_time.monotonic = fake
    monkeypatch.setattr(module, "time", fake_time)
    return fake


def _worktree_context(tmp_path: Path) -> FlowContext:
    return FlowContext(target_worktree=str(tmp_path), token_reduce=False, agent="runner-agent")


def test_two_ci_waits_write_one_row_each_with_that_wait_seconds(tmp_path: Path):
    context = _worktree_context(tmp_path)

    _record_ci_wait_timing(context, SimpleNamespace(waited_seconds=12.0, exhausted=False, pending_checks=()))
    _record_ci_wait_timing(context, SimpleNamespace(waited_seconds=30.0, exhausted=False, pending_checks=()))

    rows = _overhead_rows(tmp_path)
    assert [row["duration_seconds"] for row in rows] == [12.0, 30.0]
    assert {(row["stage"], row["bucket"], row["detail"]) for row in rows} == {("review", "ci_wait", "review_ci_wait")}
    assert context.step_timings["review_ci_wait"]["wall_seconds"] == 42.0


def test_an_unclassified_step_writes_no_overhead_row(tmp_path: Path):
    record_step_timing(_worktree_context(tmp_path), "repair-turn-2", 1.5)

    assert not (tmp_path / DEFAULT_OVERHEAD_LOG_RELPATH).exists()


def test_a_missing_worktree_writes_nothing_and_raises_nothing(tmp_path: Path):
    missing = tmp_path / "missing"

    for worktree in (None, "", missing):
        record_overhead_to_dir(worktree, "review", "ci_wait", 1.0)
    record_overhead_timing(object(), "review", "ci_wait", 1.0)

    assert not missing.exists()
    assert list(tmp_path.iterdir()) == []


def test_record_overhead_timing_writes_the_row_fields(tmp_path: Path):
    record_overhead_timing(_worktree_context(tmp_path), "execute", "git_sync_push", 2.5, detail="push branch")

    [row] = _overhead_rows(tmp_path)
    assert (row["stage"], row["bucket"], row["duration_seconds"], row["detail"]) == (
        "execute",
        "git_sync_push",
        2.5,
        "push branch",
    )
    assert datetime.fromisoformat(row["timestamp_utc"]).tzinfo is not None
    gitignore = tmp_path / DEFAULT_OVERHEAD_LOG_RELPATH.parent / ".gitignore"
    assert gitignore.read_text(encoding="utf-8") == "*\n"


def _quota_engine(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        context=_worktree_context(tmp_path),
        _record_stage=lambda _stage, _result: None,
        _resume_partial_pending=False,
    )


def _quota_decision() -> limit_wait.LimitWaitDecision:
    record = {"resume_after": "2026-12-24T05:00:00Z", "exhausted_agent": "agent", "exhausted_model": "model"}
    return limit_wait.LimitWaitDecision(limit_wait.WAITING, 300.0, record)


def test_quota_wait_records_the_measured_sleep_not_the_planned_seconds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _patch_monotonic(monkeypatch, limit_wait, [100.0, 107.25])
    slept: list[float] = []
    result = StageResult(stage=FlowStage.PLAN, status=StageStatus.FAILED)

    limit_wait._wait_for_reset(
        _quota_engine(tmp_path), FlowStage.PLAN, result, _quota_decision(), limit_wait.LimitClock(sleep=slept.append)
    )

    assert slept == [300.0]
    [row] = _overhead_rows(tmp_path)
    assert (row["stage"], row["bucket"], row["duration_seconds"], row["detail"]) == (
        "plan",
        "quota_wait",
        7.25,
        "agent/model",
    )


class _InterruptedSleep(Exception):
    pass


def _interrupted_sleep(_seconds: float) -> None:
    raise _InterruptedSleep


def test_a_raising_quota_sleep_still_writes_its_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _patch_monotonic(monkeypatch, limit_wait, [10.0, 11.5])
    result = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED)
    clock = limit_wait.LimitClock(sleep=_interrupted_sleep)

    with pytest.raises(_InterruptedSleep):
        limit_wait._wait_for_reset(_quota_engine(tmp_path), FlowStage.EXECUTE, result, _quota_decision(), clock)

    [row] = _overhead_rows(tmp_path)
    assert (row["stage"], row["bucket"], row["duration_seconds"]) == ("execute", "quota_wait", 1.5)


def test_an_unchanged_target_probe_writes_a_git_sync_push_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _patch_monotonic(monkeypatch, target_sync, [5.0, 5.75])
    probe = SimpleNamespace(moved=False, head_sha="h" * 40, target_sha="t" * 40, conflicted_paths=())
    monkeypatch.setattr(target_sync, "probe_target", lambda *_args, **_kwargs: probe)

    _probe, early = target_sync._preflight_sync(str(tmp_path), "main", SyncBoundary.STAGE_START)

    assert early is not None
    assert early.status == "unchanged"
    [row] = _overhead_rows(tmp_path)
    assert (row["stage"], row["bucket"], row["duration_seconds"]) == ("stage_start", "git_sync_push", 0.75)
    assert "main" in row["detail"]


def test_a_target_merge_writes_its_logged_seconds_after_two_clock_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    clock = _patch_monotonic(monkeypatch, target_sync, [0.0, 0.5])
    merged = SyncResult("merged", "a" * 40, "b" * 40, "c" * 40)
    monkeypatch.setattr(target_sync, "merge_target", lambda _request, _probe: merged)
    request = SyncRequest(
        worktree=str(tmp_path),
        branch="I-1-x/_",
        target_branch="main",
        stage="review",
        boundary=SyncBoundary.STAGE_START,
        ledger_path="",
        execution_id="E-1",
    )

    assert target_sync.sync_with_target(request, probe=object()) is merged

    assert clock.reads == 2
    [row] = _overhead_rows(tmp_path)
    assert (row["stage"], row["bucket"], row["duration_seconds"]) == ("stage_start", "git_sync_push", 0.5)
    assert all(part in row["detail"] for part in ("I-1-x/_", "main", "merged"))


class _DecisionSequence:
    def __init__(self, *admitted: bool) -> None:
        self.decisions = [SimpleNamespace(admitted=flag) for flag in admitted]

    def __call__(self, *_args: Any, **_kwargs: Any) -> SimpleNamespace:
        return self.decisions.pop(0)


def _stub_admission(monkeypatch: pytest.MonkeyPatch, *admitted: bool) -> None:
    module = _flow_launch_admission
    monkeypatch.setattr(module, "decide_admission", _DecisionSequence(*admitted))
    monkeypatch.setattr(module, "_launch_draft_and_touch_set", lambda _file, _root: (SimpleNamespace(), None))
    monkeypatch.setattr(module, "_launch_admission_context", lambda _args, _root, _draft: None)
    monkeypatch.setattr(module, "format_refusal", lambda _decision: "refused by I-9-holder")
    monkeypatch.setattr(module, "format_blocker_provenance", lambda _decision: [])


def _launch_args(tmp_path: Path, **overrides: Any) -> argparse.Namespace:
    values = {"intent_file": "intent.json", "target_worktree": str(tmp_path), "overlap_poll_seconds": 5}
    return argparse.Namespace(**{**values, **overrides})


def test_a_launch_refused_twice_writes_one_slot_wait_row_per_poll(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _stub_admission(monkeypatch, False, False, True)
    _patch_monotonic(monkeypatch, _flow_launch_admission, [0.0, 5.25, 10.0, 15.5])
    slept: list[float] = []

    _flow_launch_admission.refuse_overlapping_launch(_launch_args(tmp_path), None, sleep=slept.append)

    assert slept == [5, 5]
    rows = _overhead_rows(tmp_path)
    assert [row["duration_seconds"] for row in rows] == [5.25, 5.5]
    assert {(row["stage"], row["bucket"], row["detail"]) for row in rows} == {
        ("admission", "slot_wait", "refused by I-9-holder")
    }


def test_a_launch_that_never_sleeps_writes_no_slot_wait_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _stub_admission(monkeypatch, True)
    _flow_launch_admission.refuse_overlapping_launch(_launch_args(tmp_path), None, sleep=_interrupted_sleep)
    _stub_admission(monkeypatch, False)

    with pytest.raises(CliRefusal):
        _flow_launch_admission.refuse_overlapping_launch(
            _launch_args(tmp_path, no_wait_on_overlap=True), None, sleep=_interrupted_sleep
        )

    assert not (tmp_path / DEFAULT_OVERHEAD_LOG_RELPATH).exists()


def test_an_overhead_row_leaves_git_status_of_a_real_repository_empty(tmp_path: Path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-q", "--allow-empty", "-m", "init"], check=True)

    record_overhead_to_dir(tmp_path, "review", "ci_wait", 3.0)

    assert len(_overhead_rows(tmp_path)) == 1
    for untracked in ("--untracked-files=normal", "--untracked-files=all"):
        status = subprocess.run(
            ["git", "-C", str(tmp_path), "status", "--porcelain", untracked],
            check=True,
            capture_output=True,
            text=True,
        )
        assert status.stdout == ""
