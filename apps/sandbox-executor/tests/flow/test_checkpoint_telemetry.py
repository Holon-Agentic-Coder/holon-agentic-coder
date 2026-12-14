from __future__ import annotations

import json
from pathlib import Path

from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.checkpoint import load_checkpoint, save_checkpoint
from sandbox_executor.flow.telemetry import (
    record_step_timing,
    record_token_usage,
    summarize_stage_timings,
    sync_context_telemetry,
)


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


def tmp_path_free_context() -> FlowContext:
    return FlowContext(target_worktree=".", token_reduce=False)