from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sandbox_executor.orchestration.slot_launch_env import state_mtime_ns

AWAITING_INDEPENDENT_CHECK_STATUS = "awaiting_independent_check"
AWAITING_INDEPENDENT_CHECK_EXIT_CODE = 4
FINISHED_FLOW_CLASSES = frozenset({"ready", AWAITING_INDEPENDENT_CHECK_STATUS})
FINISHED_FLOW_EXIT_CODES = frozenset({0, AWAITING_INDEPENDENT_CHECK_EXIT_CODE})

_EXIT_ACTIONS = {
    "ready": "request_acceptance_check",
    AWAITING_INDEPENDENT_CHECK_STATUS: "request_acceptance_check",
    "not_ready": "requeue_resume",
    "halted": "requeue_resume",
    "parked": "park_and_notify_once",
}
_FLOW_CLASSES = frozenset(_EXIT_ACTIONS) | {"unknown"}
# why: the engine sanitises flow slugs into state file names, so the classifier derives paths the same way
_SLUG_UNSAFE = re.compile(r"[^a-zA-Z0-9_-]")
# why: a slot id may hold a dot, and replacing it would give slots 'a.b' and 'a-b' one shared record
_RECORD_UNSAFE = re.compile(r"[^a-zA-Z0-9._-]")
_STATE_FILE_NAME = re.compile(r"state-[a-zA-Z0-9_-]+\.json")
LAUNCHING = "launching"
LAUNCHED = "launched"


@dataclass(frozen=True)
class FlowExitClassification:
    flow_class: str
    action: str
    status: str
    exit_code: int


@dataclass(frozen=True)
class LaunchedFlowState:
    state_path: Path
    stale_mtime_ns: int
    settled_state: dict[str, Any] | None = None


def slot_state_path(state_dir: str | Path, slot_id: str) -> Path:
    clean = _SLUG_UNSAFE.sub("-", slot_id).strip("-") or "default"
    return Path(state_dir) / f"state-{clean}.json"


def launch_record_path(state_dir: str | Path, slot_id: str, phase: str) -> Path:
    clean = _RECORD_UNSAFE.sub("-", slot_id)
    return Path(state_dir) / f"{phase}-{clean}.json"


def _read_json_object(path: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return raw if isinstance(raw, dict) else None


def recorded_launch(state_dir: str | Path, slot_id: str, phase: str = LAUNCHED) -> LaunchedFlowState | None:
    record = _read_json_object(launch_record_path(state_dir, slot_id, phase)) or {}
    state_path, stale_mtime_ns = record.get("state_path"), record.get("stale_mtime_ns")
    if not isinstance(state_path, str) or type(stale_mtime_ns) is not int:
        return None
    path = Path(state_path)
    if not path.is_absolute() or not _STATE_FILE_NAME.fullmatch(path.name):
        return None
    settled_state = record.get("settled_state")
    return LaunchedFlowState(path, stale_mtime_ns, settled_state if isinstance(settled_state, dict) else None)


def _write_launching(state_dir: str | Path, slot_id: str, record: dict[str, Any]) -> None:
    record_path = launch_record_path(state_dir, slot_id, LAUNCHING)
    record_path.parent.mkdir(parents=True, exist_ok=True)
    record_path.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")


def record_launching(state_dir: str | Path, slot_id: str, state_path: Path) -> None:
    record = {"state_path": str(state_path), "stale_mtime_ns": state_mtime_ns(state_path)}
    _write_launching(state_dir, slot_id, record)


def confirm_launching(state_dir: str | Path, slot_id: str) -> None:
    launched = launch_record_path(state_dir, slot_id, LAUNCHED)
    try:
        os.replace(launch_record_path(state_dir, slot_id, LAUNCHING), launched)
    except FileNotFoundError:
        launched.unlink(missing_ok=True)


def settle_launch(state_dir: str | Path, slot_id: str, state: dict[str, Any]) -> None:
    launch = recorded_launch(state_dir, slot_id)
    if launch is None or launch.settled_state is not None:
        return
    # why: the flow worktree is removed after merge, and a slot whose settled state went with it would read as running;
    # why: the plain slot path is no place for the copy, as a launch without a card would read it as its own result
    record = {"state_path": str(launch.state_path), "stale_mtime_ns": launch.stale_mtime_ns, "settled_state": state}
    _write_launching(state_dir, slot_id, record)
    confirm_launching(state_dir, slot_id)


def flow_state_path(state_dir: str | Path, slot_id: str) -> Path:
    launch = recorded_launch(state_dir, slot_id)
    return launch.state_path if launch is not None else slot_state_path(state_dir, slot_id)


def read_launch_state(launch: LaunchedFlowState) -> dict[str, Any] | None:
    if launch.settled_state is not None:
        return launch.settled_state
    if state_mtime_ns(launch.state_path) == launch.stale_mtime_ns:
        return None
    return _read_json_object(launch.state_path)


def read_flow_state(state_dir: str | Path, slot_id: str) -> dict[str, Any] | None:
    launch = recorded_launch(state_dir, slot_id)
    if launch is not None:
        return read_launch_state(launch)
    return _read_json_object(slot_state_path(state_dir, slot_id))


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
