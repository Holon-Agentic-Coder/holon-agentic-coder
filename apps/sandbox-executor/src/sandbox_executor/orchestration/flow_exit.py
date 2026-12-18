from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_EXIT_ACTIONS = {
    "ready": "request_acceptance_check",
    "not_ready": "requeue_resume",
    "halted": "requeue_resume",
    "parked": "park_and_notify_once",
}
_FLOW_CLASSES = frozenset(_EXIT_ACTIONS) | {"unknown"}
# why: the engine sanitises flow slugs into state file names, so the classifier derives paths the same way
_SLUG_UNSAFE = re.compile(r"[^a-zA-Z0-9_-]")


@dataclass(frozen=True)
class FlowExitClassification:
    flow_class: str
    action: str
    status: str
    exit_code: int


def flow_state_path(state_dir: str | Path, slot_id: str) -> Path:
    clean = _SLUG_UNSAFE.sub("-", slot_id).strip("-") or "default"
    return Path(state_dir) / f"state-{clean}.json"


def read_flow_state(state_dir: str | Path, slot_id: str) -> dict[str, Any] | None:
    path = flow_state_path(state_dir, slot_id)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return raw if isinstance(raw, dict) else None


def classify_status(status: object) -> str:
    return str(status) if isinstance(status, str) and status in _EXIT_ACTIONS else "unknown"


def classify_flow_exit(state: dict[str, Any] | None, exit_code: int) -> FlowExitClassification:
    status = state.get("status") if isinstance(state, dict) else None
    flow_class = classify_status(status)
    action = _EXIT_ACTIONS.get(flow_class, "park_and_notify_once")
    return FlowExitClassification(
        flow_class=flow_class,
        action=action,
        status=str(status) if isinstance(status, str) else "",
        exit_code=exit_code,
    )


def classify_finished_flow(state_dir: str | Path, slot_id: str, exit_code: int) -> FlowExitClassification:
    return classify_flow_exit(read_flow_state(state_dir, slot_id), exit_code)
