from __future__ import annotations

import json
from pathlib import Path

import pytest
from sandbox_executor.orchestration.flow_exit import (
    classify_flow_exit,
    flow_state_path,
    read_flow_state,
)


def _write_state(state_dir: Path, slot_id: str, payload: dict[str, object]) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    flow_state_path(state_dir, slot_id).write_text(json.dumps(payload), encoding="utf-8")


@pytest.mark.parametrize(
    ("status", "expected_class", "expected_action"),
    [
        ("ready", "ready", "request_acceptance_check"),
        ("not_ready", "not_ready", "requeue_resume"),
        ("halted", "halted", "requeue_resume"),
        ("parked", "parked", "park_and_notify_once"),
        ("mysterious", "unknown", "park_and_notify_once"),
    ],
)
def test_known_and_unknown_statuses_map_to_their_fixed_action(
    status: str, expected_class: str, expected_action: str
) -> None:
    classification = classify_flow_exit({"status": status}, 0)
    assert classification.flow_class == expected_class
    assert classification.action == expected_action
    assert classification.status == status
    assert classification.exit_code == 0


def test_absent_state_file_is_the_park_and_notify_class() -> None:
    classification = classify_flow_exit(read_flow_state(Path("<unused>"), "slot-1"), 1)
    assert classification.flow_class == "unknown"
    assert classification.action == "park_and_notify_once"
    assert classification.status == ""


def test_non_object_state_content_is_the_park_and_notify_class(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    flow_state_path(state_dir, "slot-1").write_text('["not", "an", "object"]', encoding="utf-8")
    classification = classify_flow_exit(read_flow_state(state_dir, "slot-1"), 0)
    assert classification.flow_class == "unknown"
    assert classification.action == "park_and_notify_once"


def test_exit_code_travels_through_every_class() -> None:
    ready = classify_flow_exit({"status": "ready"}, 3)
    assert ready.flow_class == "ready" and ready.action == "request_acceptance_check" and ready.exit_code == 3
    halted = classify_flow_exit({"status": "halted"}, 0)
    assert halted.action == "requeue_resume" and halted.exit_code == 0


def test_missing_status_field_is_the_park_and_notify_class() -> None:
    classification = classify_flow_exit({"cause": "no status here"}, 0)
    assert classification.flow_class == "unknown" and classification.action == "park_and_notify_once"


def test_read_flow_state_returns_none_for_absent_or_unreadable_files(tmp_path: Path) -> None:
    assert read_flow_state(tmp_path / "absent", "slot-1") is None
    (tmp_path / "broken").mkdir()
    flow_state_path(tmp_path / "broken", "slot-1").write_text("{half", encoding="utf-8")
    assert read_flow_state(tmp_path / "broken", "slot-1") is None


def test_state_file_path_sanitises_the_slot_id_like_the_engine(tmp_path: Path) -> None:
    assert flow_state_path(tmp_path, "demo flow!").name == "state-demo-flow.json"
    assert flow_state_path(tmp_path, "").name == "state-default.json"


def test_classification_reads_no_log_text_anywhere(tmp_path: Path) -> None:
    _write_state(tmp_path / "state", "slot-1", {"status": "halted", "cause": "the review stage halted"})
    classification = classify_flow_exit(read_flow_state(tmp_path / "state", "slot-1"), 0)
    assert classification.action == "requeue_resume"
    assert not hasattr(classification, "cause")
