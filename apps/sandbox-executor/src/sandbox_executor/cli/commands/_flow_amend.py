from __future__ import annotations

import argparse
import json
import logging
import os
from typing import Any

from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow.checkpoint import save_checkpoint
from sandbox_executor.intent_refresh import REFRESHED_INTENT_FIELDS, REFRESHED_SCOPE_EXPANSION_FIELDS
from sandbox_executor.ledger import atomic_ledger_append
from sandbox_executor.ledger.order import utc_now_z

logger = logging.getLogger(__name__)

# why: these keys are engine-written state, so an intent file omitting one is not dropping a user field
_RUNTIME_METADATA_KEYS = frozenset(
    {
        "status",
        "created_at",
        "intent_id",
        "branch",
        "id",
        "work_item_context",
        "consulted_knowledge_ids",
        "replan_feedback",
        "original_slug",
        "parent_intent_id",
        "sub_intent_depth",
        "repairs_base",
    }
)
# why: the resume refresh path already adopts these fields, so they are never silently ignored
_REFRESH_HANDLED_KEYS = frozenset(REFRESHED_INTENT_FIELDS) | frozenset(REFRESHED_SCOPE_EXPANSION_FIELDS)
_IMMUTABLE_LINEAGE_KEYS = ("slug", "target_branch")
_INTENT_LEDGER_RELPATH = ("holon-knowledge", "ledger", "intents.jsonl")
_REWIND_STAGE = "plan"
_REWIND_EXEMPT_STAGES = ("plan", "execute")


def _load_intent_payload(intent_file: str) -> dict[str, Any]:
    if not os.path.isfile(intent_file):
        raise CliRefusal(f"Error: Intent file '{intent_file}' does not exist.")
    try:
        with open(intent_file, encoding="utf-8") as f:
            payload = json.load(f)
    except json.JSONDecodeError as exc:
        raise CliRefusal(f"Error: Intent file '{intent_file}' contains invalid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise CliRefusal(f"Error: Intent file '{intent_file}' must contain a JSON object.")
    return payload


def _changed_user_fields(payload: dict[str, Any], checkpoint_intent: dict[str, Any]) -> list[str]:
    changed: list[str] = []
    for key, value in payload.items():
        if key in _RUNTIME_METADATA_KEYS:
            continue
        if key not in checkpoint_intent or checkpoint_intent[key] != value:
            changed.append(key)
    for key in checkpoint_intent:
        if key not in _RUNTIME_METADATA_KEYS and key not in payload:
            changed.append(key)
    return changed


def _immutable_lineage_conflicts(payload: dict[str, Any], checkpoint_intent: dict[str, Any]) -> list[str]:
    return [key for key in _IMMUTABLE_LINEAGE_KEYS if key in payload and checkpoint_intent.get(key) != payload[key]]


def _dropped_intent_fields(payload: dict[str, Any], checkpoint_intent: dict[str, Any]) -> list[str]:
    return [key for key in checkpoint_intent if key not in _RUNTIME_METADATA_KEYS and key not in payload]


def _amendment_refusal(intent_file: str, ignored_fields: list[str]) -> CliRefusal:
    fields = ", ".join(ignored_fields)
    return CliRefusal(
        f"Error: Intent file '{intent_file}' differs from the checkpoint's recorded intent in field(s) the resume "
        f"would silently ignore: {fields}. "
        "Pass --amend-intent to record the amendment on the checkpoint, or start a fresh flow without --checkpoint."
    )


def _amended_intent_data(checkpoint_intent: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    amended = dict(checkpoint_intent)
    amended.update({key: value for key, value in payload.items() if key not in _RUNTIME_METADATA_KEYS})
    return amended


def _amendment_ledger_row(context: Any, payload: dict[str, Any], amended_at: str) -> dict[str, Any]:
    row = {key: value for key, value in payload.items() if key not in _RUNTIME_METADATA_KEYS}
    row.update({"status": "amended", "amended_at": amended_at, "branch": context.intent_branch})
    return row


def _intent_ledger_path(context: Any) -> str:
    return os.path.join(context.target_worktree or ".", *_INTENT_LEDGER_RELPATH)


def _append_amendment_row(context: Any, payload: dict[str, Any]) -> None:
    worktree = context.target_worktree or "."
    if not os.path.isdir(worktree):
        logger.info("Skipped the intent amendment ledger row: target worktree '%s' does not exist.", worktree)
        return
    row = _amendment_ledger_row(context, payload, utc_now_z())
    with atomic_ledger_append(_intent_ledger_path(context)) as ledger_file:
        ledger_file.write(json.dumps(row) + "\n")
    logger.info("Appended an append-only intent amendment row for branch '%s'.", context.intent_branch)


def _rewind_resume_to_planning(args: argparse.Namespace) -> None:
    if args.from_stage in _REWIND_EXEMPT_STAGES:
        return
    args.from_stage = _REWIND_STAGE


def reject_stray_amend_intent(args: argparse.Namespace) -> None:
    if not getattr(args, "amend_intent", False):
        return
    if not args.checkpoint:
        raise CliRefusal("Error: --amend-intent applies only to a resume from a checkpoint (--checkpoint).")
    if not args.intent_file:
        raise CliRefusal("Error: --amend-intent requires an intent file argument to amend.")


def apply_intent_amendment(args: argparse.Namespace, context: Any, checkpoint_path: str) -> None:
    intent_file = getattr(args, "intent_file", None)
    if not intent_file:
        return
    payload = _load_intent_payload(intent_file)
    checkpoint_intent = context.intent_data if isinstance(context.intent_data, dict) else {}
    if immutable_fields := _immutable_lineage_conflicts(payload, checkpoint_intent):
        names = ", ".join(immutable_fields)
        raise CliRefusal(
            f"Error: Intent file '{intent_file}' changes immutable lineage field(s): {names}. "
            "A resume keeps the checkpoint's lineage; start a fresh flow to change them."
        )
    changed_fields = _changed_user_fields(payload, checkpoint_intent)
    if not changed_fields:
        return
    if not getattr(args, "amend_intent", False):
        silently_ignored = [key for key in changed_fields if key not in _REFRESH_HANDLED_KEYS]
        if silently_ignored:
            raise _amendment_refusal(intent_file, silently_ignored)
        return
    if dropped_fields := _dropped_intent_fields(payload, checkpoint_intent):
        names = ", ".join(dropped_fields)
        raise CliRefusal(
            f"Error: Intent file '{intent_file}' drops field(s) the checkpoint records: {names}. "
            "--amend-intent only changes or adds fields and keeps the checkpoint's value for any field the "
            "file omits; start a fresh flow to drop one."
        )
    context.intent_data = _amended_intent_data(checkpoint_intent, payload)
    # why: the current invocation decides the skip; a stale checkpointed dry_run must not drop the amendment row
    if bool(getattr(args, "dry_run", False)):
        logger.info("Skipped the intent amendment ledger row and checkpoint save for a dry run.")
    else:
        _append_amendment_row(context, payload)
        save_checkpoint(context, checkpoint_path)
    _rewind_resume_to_planning(args)
    logger.info("Amended the checkpointed intent from '%s' and rewound the resume to planning.", intent_file)
