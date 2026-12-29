from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.stages.plan_scope_guard import _out_of_scope_touch_set_paths
from sandbox_executor.intent_refresh import (
    REFRESHED_INTENT_FIELDS,
    SELF_EXPLAINING_SENTENCE,
    refresh_intent_text,
    with_engine_recorded_expansions,
)

IN_SCOPE_PATH = "src/in_scope.py"
EXPANDED_PATH = "docs/extra.md"
STORED_INTENT = {
    "slug": "scope-expansion-refresh",
    "target_branch": "main",
    "intent_id": "I-1",
    "goal": f"Refresh the scope expansion. {SELF_EXPLAINING_SENTENCE}",
    "scope": [IN_SCOPE_PATH],
}
PLAN = f"# Plan for I-1\n\n## Touch Set\n\n- `{IN_SCOPE_PATH}`\n- `{EXPANDED_PATH}`\n\n---\n"
REFRESH_LOGGER = "sandbox_executor.intent_refresh"


def _stored_context_and_intent_file(
    tmp_path: Path, stored: dict[str, Any], written: dict[str, Any]
) -> tuple[FlowContext, str]:
    intent_path = tmp_path / "intent.json"
    intent_path.write_text(json.dumps({**STORED_INTENT, **written}), encoding="utf-8")
    context = FlowContext(target_worktree=str(tmp_path), intent_data={**STORED_INTENT, **stored}, dry_run=True)
    return context, str(intent_path)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("scope_expansion", [EXPANDED_PATH]),
        ("scope_expansions", [{"path": EXPANDED_PATH, "reason": "the guide documents the new flag"}]),
        ("scope", [IN_SCOPE_PATH, EXPANDED_PATH]),
    ],
)
def test_refreshed_scope_field_lets_the_guard_accept_the_recorded_path(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, field: str, value: Any
) -> None:
    context, intent_path = _stored_context_and_intent_file(tmp_path, {}, {field: value})
    assert _out_of_scope_touch_set_paths(context.intent_data, PLAN) == [EXPANDED_PATH]

    with caplog.at_level(logging.INFO, logger=REFRESH_LOGGER):
        changed = refresh_intent_text(context, intent_path)

    assert changed == [field]
    assert context.intent_data[field] == value
    assert _out_of_scope_touch_set_paths(context.intent_data, PLAN) == []
    assert [record.getMessage() for record in caplog.records if record.name == REFRESH_LOGGER] == [
        f"Resume refreshed intent {field} from {intent_path}: the checkpoint held an older text."
    ]


def test_intent_file_without_scope_expansion_keeps_the_stored_one(tmp_path: Path) -> None:
    context, intent_path = _stored_context_and_intent_file(tmp_path, {"scope_expansion": [EXPANDED_PATH]}, {})

    changed = refresh_intent_text(context, intent_path)

    assert changed == []
    assert context.intent_data["scope_expansion"] == [EXPANDED_PATH]
    assert _out_of_scope_touch_set_paths(context.intent_data, PLAN) == []


ENGINE_RECORDED = {"path": "lib/extra.py", "reason": "execution changed the file", "stage": "execute"}


def test_refresh_keeps_engine_recorded_items_the_intent_file_does_not_list(tmp_path: Path) -> None:
    listed_twice = {"path": EXPANDED_PATH, "reason": "plan lists the file", "stage": "plan"}
    context, intent_path = _stored_context_and_intent_file(
        tmp_path,
        {"scope_expansion": ["docs/old.md", ENGINE_RECORDED, listed_twice]},
        {"scope_expansion": [EXPANDED_PATH]},
    )

    changed = refresh_intent_text(context, intent_path)

    assert changed == ["scope_expansion"]
    assert context.intent_data["scope_expansion"] == [EXPANDED_PATH, ENGINE_RECORDED]
    operator_written = {"path": "docs/other.md", "reason": "written by the operator"}
    stored = ["docs/old.md", operator_written, ENGINE_RECORDED]
    assert with_engine_recorded_expansions([], stored) == [ENGINE_RECORDED]


def test_refresh_reports_no_change_when_only_engine_recorded_items_differ(tmp_path: Path) -> None:
    context, intent_path = _stored_context_and_intent_file(
        tmp_path, {"scope_expansion": [EXPANDED_PATH, ENGINE_RECORDED]}, {"scope_expansion": [EXPANDED_PATH]}
    )

    changed = refresh_intent_text(context, intent_path)

    assert changed == []
    assert context.intent_data["scope_expansion"] == [EXPANDED_PATH, ENGINE_RECORDED]


def test_intent_file_without_scope_expansion_keeps_the_engine_recorded_items(tmp_path: Path) -> None:
    context, intent_path = _stored_context_and_intent_file(tmp_path, {"scope_expansion": [ENGINE_RECORDED]}, {})

    assert refresh_intent_text(context, intent_path) == []
    assert context.intent_data["scope_expansion"] == [ENGINE_RECORDED]


def test_refreshed_intent_fields_keep_the_original_five_fields() -> None:
    assert REFRESHED_INTENT_FIELDS == ("goal", "description", "rationale", "scope", "acceptance_criteria")
