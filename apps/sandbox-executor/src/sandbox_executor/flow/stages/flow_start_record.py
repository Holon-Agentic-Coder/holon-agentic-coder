from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sandbox_executor.flow.checkpoint_discovery import _checkpoint_names, get_default_checkpoint_path
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult
from sandbox_executor.flow.host_flow_records import _cause
from sandbox_executor.flow.trusted_widenings import (
    _DIR_MODE,
    _LOOSE_MODE_BITS,
    _TRUSTED_STATE_DIR,
    _mounted_roots,
    _owner_only_state_dir,
    _refuse_mounted_location,
    _TrustedStateLocationError,
    _write_atomically,
)
from sandbox_executor.ledger.order import utc_now_z

_RECORD_VERSION = 1
_RECORD_SUBDIR = "flow-starts"
_SPLITS_RECORDED = "splits_recorded"
_RECORD_MISSING_NOTE = "flow_start_record_missing"
_CHECKPOINT_DIR_PARTS = (".holon", "flow")
_INTENT_NAME_FIELDS = ("slug", "intent_id", "branch", "parent_intent_id")


class _FlowStartRecordError(RuntimeError):
    def __init__(self, message: str, cause: str) -> None:
        self.cause = cause
        super().__init__(message)


@dataclass(frozen=True)
class _FlowStartRecord:
    target_branch: str
    record_file: str
    splits_recorded: bool = False


def _record_dir_path() -> str:
    trusted_state_dir = os.path.expanduser(_TRUSTED_STATE_DIR)
    return os.path.join(trusted_state_dir, _RECORD_SUBDIR)


def _owner_only_record_dir(worktree: str) -> str:
    record_dir = os.path.join(_owner_only_state_dir(worktree), _RECORD_SUBDIR)
    _refuse_mounted_location(record_dir, _mounted_roots(worktree))
    os.makedirs(record_dir, mode=_DIR_MODE, exist_ok=True)
    if stat.S_IMODE(os.stat(record_dir).st_mode) != _DIR_MODE:
        os.chmod(record_dir, _DIR_MODE)
    return record_dir


def _checkpoint_key(checkpoint_path: str) -> str:
    flow_dir, file_name = os.path.split(os.path.abspath(checkpoint_path))
    holon_dir, flow_name = os.path.split(flow_dir)
    worktree, holon_name = os.path.split(holon_dir)
    if (holon_name, flow_name) == _CHECKPOINT_DIR_PARTS:
        return os.path.join(os.path.realpath(worktree), holon_name, flow_name, file_name)
    return os.path.join(os.path.realpath(flow_dir), file_name)


def _new_start_key(worktree: str, intent_data: dict[str, Any]) -> str:
    checkpoint_name = _checkpoint_names(intent_data)[1]
    return get_default_checkpoint_path(os.path.realpath(worktree), checkpoint_name)


def _record_file_name(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest() + ".json"


def _record_file(key: str) -> str:
    record_dir = _record_dir_path()
    return os.path.join(record_dir, _record_file_name(key))


def _write_flow_start_record(worktree: str, key: str, target_branch: str) -> str:
    record_file = os.path.join(_owner_only_record_dir(worktree), _record_file_name(key))
    _write_atomically(
        record_file,
        {
            "version": _RECORD_VERSION,
            "checkpoint_path": key,
            "target_branch": target_branch,
            _SPLITS_RECORDED: True,
            "recorded_at": utc_now_z(),
        },
    )
    return record_file


def _unreadable(record_file: str, reason: str | Exception) -> _FlowStartRecordError:
    message = f"the record of the flow start {record_file} cannot be read: {reason}"
    return _FlowStartRecordError(message, reason if isinstance(reason, str) else _cause(reason))


def _refuse_open_record(record_file: str, file_mode: int) -> None:
    if not stat.S_ISREG(file_mode):
        raise _unreadable(record_file, "it is no regular file")
    if file_mode & _LOOSE_MODE_BITS:
        raise _unreadable(record_file, "group or other permission bits are set on the file")
    if os.stat(os.path.dirname(record_file)).st_mode & _LOOSE_MODE_BITS:
        raise _unreadable(record_file, "group or other permission bits are set on its directory")


def _recorded_start(record_file: str) -> _FlowStartRecord:
    with open(record_file, encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise _unreadable(record_file, "it holds no JSON object")
    if data.get("version") != _RECORD_VERSION:
        raise _unreadable(record_file, f"its version is not {_RECORD_VERSION}")
    if not isinstance(data.get("checkpoint_path"), str):
        raise _unreadable(record_file, "its checkpoint_path is no text")
    target_branch = data.get("target_branch")
    if not isinstance(target_branch, str) or not target_branch:
        raise _unreadable(record_file, "its target_branch is no non-empty text")
    splits_recorded = data.get(_SPLITS_RECORDED, False)
    if not isinstance(splits_recorded, bool):
        raise _unreadable(record_file, f"its {_SPLITS_RECORDED} is neither true nor false")
    return _FlowStartRecord(target_branch, record_file, splits_recorded)


def _read_flow_start_record(key: str) -> _FlowStartRecord | None:
    record_file = _record_file(key)
    try:
        file_mode = os.lstat(record_file).st_mode
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _unreadable(record_file, exc) from exc
    try:
        _refuse_open_record(record_file, file_mode)
        return _recorded_start(record_file)
    except (OSError, ValueError) as exc:
        raise _unreadable(record_file, exc) from exc


def _record_noted_missing(context: FlowContext) -> bool:
    saved_intent_result = context.stage_results.get(FlowStage.INTENT.value)
    saved_payload = saved_intent_result.payload if saved_intent_result is not None else None
    return (saved_payload or {}).get(_RECORD_MISSING_NOTE) is True


def _write_is_due(context: FlowContext, key: str) -> bool:
    if FlowStage.INTENT.value not in context.stage_results:
        return context.checkpoint_path is None
    return _record_noted_missing(context) and not os.path.lexists(_record_file(key))


def _failure_marked_record_missing(context: FlowContext, failure: StageResult) -> StageResult:
    # why: a saved intent branch lets the flow-start sync of a resume replace this result before Stage 1 runs
    context.intent_branch = None
    failure.payload = {**failure.payload, _RECORD_MISSING_NOTE: True}
    return failure


def _failure_noting_a_missing_record(context: FlowContext, failure: StageResult, noted_missing: bool) -> StageResult:
    if not noted_missing:
        return failure
    key = _new_start_key(context.target_worktree, context.intent_data)
    if os.path.lexists(_record_file(key)):
        return failure
    return _failure_marked_record_missing(context, failure)


def _flow_start_record_error(context: FlowContext, target_branch: str) -> str | None:
    key = _new_start_key(context.target_worktree, context.intent_data)
    try:
        if _write_is_due(context, key):
            _write_flow_start_record(context.target_worktree, key, target_branch)
    except (_TrustedStateLocationError, OSError) as exc:
        return f"the record of the flow start {_record_file(key)} cannot be written: {exc}"
    return None


def _named_default_key(checkpoint_data: Mapping[str, Any]) -> str | None:
    saved_context = checkpoint_data.get("context")
    if not isinstance(saved_context, Mapping):
        return None
    worktree, intent_data = saved_context.get("target_worktree"), saved_context.get("intent_data")
    if not isinstance(worktree, str) or not worktree or not isinstance(intent_data, Mapping):
        return None
    names = {field: value for field in _INTENT_NAME_FIELDS if isinstance(value := intent_data.get(field), str)}
    try:
        named_key = _new_start_key(worktree, names)
        _record_file_name(named_key)
    except ValueError:
        # why: a worktree text that no path or no record file name can hold names no flow that was ever recorded
        return None
    return named_key


def _recorded_flow_start(
    checkpoint_path: str, checkpoint_data: Mapping[str, Any] | None = None
) -> _FlowStartRecord | None:
    record = _read_flow_start_record(_checkpoint_key(checkpoint_path))
    if record is not None or checkpoint_data is None:
        return record
    named_key = _named_default_key(checkpoint_data)
    return None if named_key is None else _read_flow_start_record(named_key)


def _target_branch_difference(checkpoint_file: str, checkpoint_target: str, record: _FlowStartRecord) -> str | None:
    if checkpoint_target == record.target_branch:
        return None
    return (
        f"the target branch '{checkpoint_target}' of the checkpoint {checkpoint_file} differs from the target branch "
        f"'{record.target_branch}' the host recorded at the flow start in {record.record_file}"
    )
