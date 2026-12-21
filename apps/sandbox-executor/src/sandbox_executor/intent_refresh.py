from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Mapping
from typing import Any, TypeGuard

from sandbox_executor.intent_payload_rules import scope_path
from sandbox_executor.touch_set import normalise_touch_path

logger = logging.getLogger(__name__)

REFRESHED_INTENT_FIELDS = ("goal", "description", "rationale", "scope", "acceptance_criteria")
SCOPE_EXPANSION_FIELD = "scope_expansion"
REFRESHED_SCOPE_EXPANSION_FIELDS = (SCOPE_EXPANSION_FIELD, "scope_expansions")
ENGINE_RECORDED_STAGE_KEY = "stage"
SELF_EXPLAINING_SENTENCE = (
    "Code is self-explaining: no docstrings and no comments except '# why:' comments that record a reason the code "
    "cannot show."
)
SELF_EXPLAINING_MARKER = "code is self-explaining"


class IntentContractError(ValueError):
    pass


def goal_states_self_explaining_code(goal: object) -> bool:
    if not isinstance(goal, str):
        return False
    return SELF_EXPLAINING_MARKER in re.sub(r"\s+", " ", goal).lower()


def read_intent_file(path: str) -> dict[str, Any]:
    if not os.path.isfile(path):
        raise IntentContractError(f"Intent file '{path}' does not exist; the resume is refused.")
    with open(path, encoding="utf-8") as f:
        try:
            payload = json.load(f)
        except json.JSONDecodeError as exc:
            message = f"Intent file '{path}' is not valid JSON ({exc}); the resume is refused."
            raise IntentContractError(message) from exc
    if not isinstance(payload, dict):
        raise IntentContractError(f"Intent file '{path}' does not hold a JSON object; the resume is refused.")
    return payload


def stored_stage_intent(context: Any) -> dict[str, Any] | None:
    intent_stage_result = getattr(context, "stage_results", {}).get("intent")
    stage_intent = getattr(intent_stage_result, "payload", {}).get("intent")
    return stage_intent if isinstance(stage_intent, dict) else None


def align_stage_intent_with_intent_data(context: Any) -> None:
    stage_intent = stored_stage_intent(context)
    if stage_intent is None or "goal" not in stage_intent:
        return
    for field in (name for name in REFRESHED_INTENT_FIELDS if name in stage_intent and name in context.intent_data):
        stage_intent[field] = context.intent_data[field]


def is_engine_recorded_expansion(item: object) -> TypeGuard[Mapping[str, Any]]:
    if not isinstance(item, Mapping):
        return False
    return ENGINE_RECORDED_STAGE_KEY in item


def listed_expansion_path(item: object) -> str:
    raw = item.get("path") if isinstance(item, Mapping) else item
    return normalise_touch_path(scope_path(raw)) if isinstance(raw, str) else ""


def with_engine_recorded_expansions(file_value: Any, stored_value: Any) -> Any:
    if not isinstance(file_value, list) or not isinstance(stored_value, list):
        return file_value
    listed_in_file = {listed_expansion_path(item) for item in file_value}
    engine_recorded = [
        item
        for item in stored_value
        if is_engine_recorded_expansion(item) and listed_expansion_path(item) not in listed_in_file
    ]
    return [*file_value, *engine_recorded]


def _refresh_fields(context: Any, intent_file: dict[str, Any], fields: tuple[str, ...], intent_path: str) -> list[str]:
    changed: list[str] = []
    # why: a field absent from the intent file keeps its stored text, so an older intent file never erases a field.
    for field in (name for name in fields if name in intent_file):
        stored, refreshed = context.intent_data.get(field), intent_file[field]
        if field == SCOPE_EXPANSION_FIELD:
            # why: the engine records widened files only in the checkpoint, so the intent file never lists them.
            refreshed = with_engine_recorded_expansions(refreshed, stored)
        if refreshed == stored:
            continue
        # why: stages write keys such as replan_feedback into this dict, so it is updated in place, never replaced.
        context.intent_data[field] = refreshed
        changed.append(field)
        message = f"Resume refreshed intent {field} from {intent_path}: the checkpoint held an older text."
        logger.info(message)
        context.log(message)
    return changed


def refresh_intent_text(context: Any, intent_path: str) -> list[str]:
    intent_file = read_intent_file(intent_path)
    changed = _refresh_fields(context, intent_file, REFRESHED_INTENT_FIELDS, intent_path)
    changed += _refresh_fields(context, intent_file, REFRESHED_SCOPE_EXPANSION_FIELDS, intent_path)
    # why: a loaded checkpoint holds the Stage 1 intent as a separate copy, so the in-place refresh never reaches it.
    align_stage_intent_with_intent_data(context)
    if not goal_states_self_explaining_code(context.intent_data.get("goal")):
        raise IntentContractError(
            f"The goal in intent file '{intent_path}' lacks the self-explaining-code sentence, so the resume is "
            f'refused. Add this sentence to the goal: "{SELF_EXPLAINING_SENTENCE}"'
        )
    return changed
