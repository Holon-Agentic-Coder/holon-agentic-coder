from __future__ import annotations

import itertools
import json
import string
from typing import Any

from sandbox_executor.flow_observability import build_turn_record
from sandbox_executor.review_turn_trace import full_suite_refusal
from sandbox_executor.turns import TurnConfig, TurnResult

from tests import seeded_secrets

_CALL_IDS = itertools.count(1)


def random_text(label: str) -> str:
    rng = seeded_secrets.generator(f"recorded-step-commands:{label}")
    return "".join(rng.choice(string.ascii_letters) for _ in range(24))


def codex_event(**arguments: Any) -> dict[str, Any]:
    return {"type": "item.completed", "item": {"type": "command_execution", "exit_code": 0, **arguments}}


def claude_event(tool: str | None, **tool_input: Any) -> dict[str, Any]:
    block = {"type": "tool_use", "id": f"call-{next(_CALL_IDS)}", "input": tool_input}
    named = block if tool is None else {**block, "name": tool}
    return {"type": "assistant", "session_id": "s-1", "message": {"content": [named]}}


def agy_event(step: int, tool: str | None, **parameters: Any) -> dict[str, Any]:
    tool_info = {"parameters": parameters} if tool is None else {"name": tool, "parameters": parameters}
    named = {"tool_name": tool} if tool is not None else {}
    update = {"step_index": step, "step_type": "tool", "state": "DONE", "tool_info": tool_info, **named}
    return {"event": "step_update", "step_update": update}


def agy_step_event(step: int, tool: str | None, place: str, payload: dict[str, Any]) -> dict[str, Any]:
    update: dict[str, Any] = {"step_index": step, "step_type": "tool", "state": "DONE"}
    if tool is not None:
        update["tool_name"] = tool
    if place == "tool_info.parameters":
        update["tool_info"] = {"parameters": payload, **({"name": tool} if tool else {})}
    elif place == "tool_info.arguments":
        update["tool_info"] = {"arguments": payload, **({"name": tool} if tool else {})}
    elif place == "tool_info.arguments_json":
        update["tool_info"] = {"arguments": json.dumps(payload), **({"name": tool} if tool else {})}
    elif place == "tool_info":
        update["tool_info"] = {**payload, **({"name": tool} if tool else {})}
    elif place == "step":
        update.update(payload)
    elif place == "arguments_json":
        update["arguments"] = json.dumps(payload)
    elif place == "function.arguments":
        update["function"] = {"arguments": json.dumps(payload), **({"name": tool} if tool else {})}
    else:
        update[place] = payload
    return {"event": "step_update", "step_update": update}


def recorded_calls(*events: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    stdout = "\n".join(json.dumps(event) for event in events)
    record = build_turn_record(TurnConfig(), TurnResult(0), stdout, "2026-12-25T00:00:00Z")
    return tuple(record["tool_calls"])


def scoped_refusal(*events: dict[str, Any]) -> str | None:
    turn = TurnResult(0, tool_calls=recorded_calls(*events))
    return full_suite_refusal([turn])
