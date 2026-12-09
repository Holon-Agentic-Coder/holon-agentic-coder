from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.model_tiers import is_same_runner
from sandbox_executor.quota_step_down import PAYLOAD_KEY


def _holds_for_current_model(context: FlowContext, record: object) -> bool:
    if not isinstance(record, Mapping):
        return False
    replacement = record.get("replacement_model")
    return (
        is_same_runner(str(record.get("exhausted_agent") or ""), context.agent)
        and record.get("exhausted_model") == context.model
        and isinstance(replacement, str)
        and bool(replacement)
    )


def _held_step_downs(context: FlowContext) -> list[dict[str, Any]]:
    held = context.review_state.get(PAYLOAD_KEY)
    if not isinstance(held, list):
        held = []
        context.review_state[PAYLOAD_KEY] = held
    return held


def _adopt_container_step_downs(context: FlowContext, data: Mapping[str, Any]) -> None:
    records = data.get(PAYLOAD_KEY)
    if not isinstance(records, list):
        return
    for record in records:
        if not _holds_for_current_model(context, record):
            continue
        exhausted, replacement = context.model, record["replacement_model"]
        context.model = replacement
        _held_step_downs(context).append(dict(record))
        context.log(
            f"Quota step-down held: the resolver left {exhausted} for {replacement}; "
            f"later dispatches of this flow use {replacement}."
        )
