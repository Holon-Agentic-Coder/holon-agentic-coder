from __future__ import annotations

import json
from pathlib import Path

from sandbox_executor.flow import FlowContext, FlowStage
from sandbox_executor.flow.checkpoint import (
    _CHECKPOINT_LOG_TAIL_LINES,
    FlowCheckpoint,
    load_checkpoint,
    save_checkpoint,
)


def _context_with_log_count(log_count: int, worktree: str) -> FlowContext:
    context = FlowContext(target_worktree=worktree, intent_data={"slug": "bounded"})
    for index in range(log_count):
        context.log(f"line {index:07d}")
    return context


def test_checkpoint_persists_only_the_trailing_log_tail(tmp_path):
    log_count = _CHECKPOINT_LOG_TAIL_LINES + 150
    context = _context_with_log_count(log_count, str(tmp_path))
    logs_before_save = list(context.logs)
    path = save_checkpoint(context)

    data = json.loads(Path(path).read_text(encoding="utf-8"))

    persisted_logs = data["context"]["logs"]
    assert len(persisted_logs) == _CHECKPOINT_LOG_TAIL_LINES
    assert persisted_logs == logs_before_save[-_CHECKPOINT_LOG_TAIL_LINES:]
    assert len(context.logs) == log_count + 1


def test_checkpoint_json_size_does_not_grow_with_the_log_count(tmp_path):
    small = FlowCheckpoint(
        intent_slug="bounded", current_stage=FlowStage.INTENT, context=_context_with_log_count(200, str(tmp_path))
    )
    large = FlowCheckpoint(
        intent_slug="bounded", current_stage=FlowStage.INTENT, context=_context_with_log_count(2000, str(tmp_path))
    )
    small_size = len(json.dumps(small.to_dict()))
    large_size = len(json.dumps(large.to_dict()))

    assert large_size <= small_size + _CHECKPOINT_LOG_TAIL_LINES


def test_checkpoint_writes_one_top_level_admission_and_no_nested_copies(tmp_path):
    context = FlowContext(target_worktree=str(tmp_path), intent_data={"slug": "adm"}, admission={"state": "admitted"})
    path = save_checkpoint(context)

    data = json.loads(Path(path).read_text(encoding="utf-8"))

    assert data["admission"] == {"state": "admitted"}
    assert "admission" not in data["context"]
    assert "repo_dir" not in data["context"]


def test_legacy_checkpoint_with_nested_admission_still_loads(tmp_path):
    legacy_path = tmp_path / "legacy-checkpoint.json"
    legacy_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "intent_slug": "legacy",
                "current_stage": "intent",
                "context": {
                    "repo_dir": str(tmp_path),
                    "admission": {"state": "blocked"},
                    "logs": ["old line"],
                },
            }
        ),
        encoding="utf-8",
    )

    loaded = load_checkpoint(legacy_path)

    assert loaded.context.admission == {"state": "blocked"}
    assert loaded.context.target_worktree == str(tmp_path)


def test_top_level_admission_wins_over_a_nested_one(tmp_path):
    legacy_path = tmp_path / "both-checkpoint.json"
    legacy_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "intent_slug": "both",
                "current_stage": "intent",
                "admission": {"state": "admitted"},
                "context": {"target_worktree": str(tmp_path), "admission": {"state": "blocked"}, "logs": []},
            }
        ),
        encoding="utf-8",
    )

    loaded = load_checkpoint(legacy_path)

    assert loaded.context.admission == {"state": "admitted"}
