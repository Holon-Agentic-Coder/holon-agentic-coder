from __future__ import annotations

import argparse
import json
import os
from typing import Any

from sandbox_executor.calibration_diff import DEFAULT_TARGET_BRANCH
from sandbox_executor.cli.commands._flow_resume import discover_resume_checkpoint
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow.stages.flow_start_record import (
    _FlowStartRecordError,
    _record_dir_path,
    _recorded_flow_start,
    _target_branch_difference,
)


def _saved_checkpoint(checkpoint_path: str) -> dict[str, Any] | None:
    try:
        with open(checkpoint_path, encoding="utf-8") as handle:
            saved = json.load(handle)
    except (OSError, ValueError):
        return None
    return saved if isinstance(saved, dict) else None


def _saved_target_branch(saved: dict[str, Any]) -> str:
    saved_context = saved.get("context")
    intent_data = saved_context.get("intent_data") if isinstance(saved_context, dict) else None
    named = intent_data.get("target_branch") if isinstance(intent_data, dict) else None
    return str(named or DEFAULT_TARGET_BRANCH)


def _resumed_checkpoint_path(args: argparse.Namespace) -> str | None:
    named = getattr(args, "checkpoint", None)
    if named or not getattr(args, "from_stage", None):
        return named
    return discover_resume_checkpoint(args)


def refuse_changed_target_branch(args: argparse.Namespace) -> None:
    checkpoint_path = _resumed_checkpoint_path(args)
    if not checkpoint_path:
        return
    # why: a host without a record directory holds no record, so the checkpoint is left to its loader unopened
    saved = _saved_checkpoint(checkpoint_path) if os.path.isdir(_record_dir_path()) else None
    try:
        record = _recorded_flow_start(checkpoint_path, saved)
    except _FlowStartRecordError as error:
        raise CliRefusal(
            f"Error: {error}. The resume is refused because the target branch of the flow start cannot be confirmed."
        ) from error
    # why: the loader reads the file the same way, so it reports a checkpoint that cannot be read or parsed
    if record is None or saved is None:
        return
    difference = _target_branch_difference(checkpoint_path, _saved_target_branch(saved), record)
    if difference is not None:
        raise CliRefusal(
            f"Error: {difference}. A resume keeps the target branch of the flow start, so nothing was changed; "
            "start a fresh flow to use another target branch."
        )
