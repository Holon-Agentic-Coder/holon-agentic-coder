from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from sandbox_executor.orchestration.flow_exit import (
    LAUNCHED,
    LAUNCHING,
    classify_flow_exit,
    confirm_launching,
    flow_state_path,
    launch_record_path,
    read_flow_state,
    record_launching,
    recorded_launch,
    settle_launch,
    slot_state_path,
)


def _write_state(state_dir: Path, slot_id: str, payload: dict[str, object]) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    flow_state_path(state_dir, slot_id).write_text(json.dumps(payload), encoding="utf-8")


@pytest.mark.parametrize(
    ("status", "expected_class", "expected_action"),
    [
        ("ready", "ready", "request_acceptance_check"),
        ("awaiting_independent_check", "awaiting_independent_check", "request_acceptance_check"),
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


def _confirm_launch(state_dir: Path, slot_id: str, state_path: Path) -> None:
    record_launching(state_dir, slot_id, state_path)
    confirm_launching(state_dir, slot_id)


def test_without_a_launch_record_the_plain_slot_path_applies(tmp_path: Path) -> None:
    assert recorded_launch(tmp_path, "slot-1") is None
    assert flow_state_path(tmp_path, "slot-1") == slot_state_path(tmp_path, "slot-1") == tmp_path / "state-slot-1.json"


def test_only_a_confirmed_launch_record_is_followed(tmp_path: Path) -> None:
    launched_state = tmp_path / "flow-slot-1-c42" / "state-slot-1-c42.json"
    record_launching(tmp_path / "state", "slot-1", launched_state)
    assert flow_state_path(tmp_path / "state", "slot-1") == slot_state_path(tmp_path / "state", "slot-1")
    confirm_launching(tmp_path / "state", "slot-1")
    assert flow_state_path(tmp_path / "state", "slot-1") == launched_state
    assert not launch_record_path(tmp_path / "state", "slot-1", LAUNCHING).exists()


def test_a_state_file_older_than_the_launch_reads_as_absent_until_it_is_rewritten(tmp_path: Path) -> None:
    launched_state = tmp_path / "state-slot-1-c42.json"
    launched_state.write_text(json.dumps({"status": "halted"}), encoding="utf-8")
    os.utime(launched_state, ns=(1_000, 1_000))
    _confirm_launch(tmp_path / "state", "slot-1", launched_state)
    assert read_flow_state(tmp_path / "state", "slot-1") is None
    launched_state.write_text(json.dumps({"status": "ready"}), encoding="utf-8")
    os.utime(launched_state, ns=(2_000, 2_000))
    assert read_flow_state(tmp_path / "state", "slot-1") == {"status": "ready"}


@pytest.mark.parametrize(
    "record_text",
    [
        "{half",
        "[]",
        json.dumps({"state_path": "flow/state-other.json", "stale_mtime_ns": 0}),
        json.dumps({"state_path": "/flow/secrets.json", "stale_mtime_ns": 0}),
        json.dumps({"state_path": "/flow/state-other.json\n", "stale_mtime_ns": 0}),
        json.dumps({"state_path": "/flow/state-other.json", "stale_mtime_ns": "0"}),
        json.dumps({"state_path": "/flow/state-other.json", "stale_mtime_ns": True}),
        json.dumps({"state_path": 7, "stale_mtime_ns": 0}),
    ],
)
def test_an_invalid_launch_record_falls_back_to_the_plain_slot_path(tmp_path: Path, record_text: str) -> None:
    launch_record_path(tmp_path, "slot-1", LAUNCHED).write_text(record_text, encoding="utf-8")
    _write_state(tmp_path, "slot-1", {"status": "ready"})
    assert flow_state_path(tmp_path, "slot-1") == slot_state_path(tmp_path, "slot-1")
    assert read_flow_state(tmp_path, "slot-1") == {"status": "ready"}


def test_slot_ids_that_differ_only_in_a_dot_keep_separate_launch_records(tmp_path: Path) -> None:
    _confirm_launch(tmp_path, "a.b", tmp_path / "state-dotted.json")
    _confirm_launch(tmp_path, "a-b", tmp_path / "state-hyphenated.json")
    assert flow_state_path(tmp_path, "a.b").name == "state-dotted.json"
    assert flow_state_path(tmp_path, "a-b").name == "state-hyphenated.json"


def test_confirming_a_launch_without_a_record_restores_the_plain_slot_path(tmp_path: Path) -> None:
    _confirm_launch(tmp_path, "slot-1", tmp_path / "state-slot-1-c42.json")
    confirm_launching(tmp_path, "slot-1")
    assert flow_state_path(tmp_path, "slot-1") == slot_state_path(tmp_path, "slot-1")


def test_a_settled_launch_keeps_its_state_without_the_state_file_until_the_next_launch(tmp_path: Path) -> None:
    launched_state = tmp_path / "flow-slot-1-c42" / "state-slot-1-c42.json"
    launched_state.parent.mkdir()
    _confirm_launch(tmp_path, "slot-1", launched_state)
    launched_state.write_text(json.dumps({"status": "ready"}), encoding="utf-8")
    settle_launch(tmp_path, "slot-1", {"status": "ready"})
    launched_state.unlink()
    assert read_flow_state(tmp_path, "slot-1") == {"status": "ready"}
    assert not slot_state_path(tmp_path, "slot-1").exists()

    _confirm_launch(tmp_path, "slot-1", tmp_path / "state-slot-1-c43.json")
    assert read_flow_state(tmp_path, "slot-1") is None


def test_settling_a_slot_without_a_launch_record_writes_nothing(tmp_path: Path) -> None:
    settle_launch(tmp_path, "slot-1", {"status": "ready"})
    assert list(tmp_path.iterdir()) == []
