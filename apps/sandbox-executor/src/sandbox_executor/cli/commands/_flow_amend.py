from __future__ import annotations

import argparse
import copy
import json
import logging
import os
from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.cli.commands import _flow_amend_widening as _amend_widening
from sandbox_executor.cli.commands import _flow_checkpoint_revision as _ckpt_rev
from sandbox_executor.cli.commands._flow_amend_in_place import (
    checkpointed_child_contexts,
    decide_in_place_amendment,
    decide_split_amendment,
)
from sandbox_executor.cli.commands._flow_amend_record import SCOPE_ONLY_FIELDS, amendment_row, record_amendment_row
from sandbox_executor.cli.commands._flow_amend_row import AMENDMENT_LINEAGE_KEYS
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow.checkpoint import load_checkpoint, save_checkpoint
from sandbox_executor.flow.context import FlowStage
from sandbox_executor.flow.review_restart import _AMENDED_AFTER_APPROVAL, _withdraw_uncounted_approval
from sandbox_executor.flow.stages.children_lineage import _build_child_intent
from sandbox_executor.flow.stages.plan_amend import AMENDMENT_IN_PLACE_KEY, InPlaceAmendment
from sandbox_executor.flow.stages.split_amendment import (
    _SPLIT_AMENDMENT_KEY,
    _amend_split_child_progress,
    _apply_split_amendment,
    _child_checkpoint_path,
    _decomposition_payload,
    _log_review_done_children,
    _rereviewed_children,
    _SplitAmendment,
)
from sandbox_executor.flow.stages.split_resume_stage import (
    _amended_split_resume_stage,
    _refuse_unresumable_reviewed_children,
)
from sandbox_executor.intent_refresh import (
    ENGINE_RECORDED_STAGE_KEY,
    REFRESHED_INTENT_FIELDS,
    REFRESHED_SCOPE_EXPANSION_FIELDS,
    SCOPE_EXPANSION_FIELD,
    with_engine_recorded_expansions,
)
from sandbox_executor.ledger.order import utc_now_z
from sandbox_executor.review_accounting import restart_review_passes

logger = logging.getLogger(__name__)

# why: these keys are engine-written state, so an intent file omitting one is not dropping a user field
_RUNTIME_METADATA_KEYS = frozenset(
    {
        "status",
        "created_at",
        "intent_id",
        "intent_branch",
        "branch",
        "id",
        "work_item_context",
        "consulted_knowledge_ids",
        "replan_feedback",
        "original_slug",
        "root_scope",
        AMENDMENT_IN_PLACE_KEY,
        _SPLIT_AMENDMENT_KEY,
    }
) | frozenset((*AMENDMENT_LINEAGE_KEYS, _ckpt_rev.CHECKPOINT_AMENDMENT_REVISION_KEY))
# why: the resume refresh path already adopts these fields, so they are never silently ignored
_REFRESH_HANDLED_KEYS = frozenset(REFRESHED_INTENT_FIELDS) | frozenset(REFRESHED_SCOPE_EXPANSION_FIELDS)
_IMMUTABLE_LINEAGE_KEYS = ("slug", "target_branch")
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


def _user_authored_fields(payload: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in payload.items() if key not in _RUNTIME_METADATA_KEYS}


def _amended_intent_data(checkpoint_intent: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    amended = {**checkpoint_intent, **_user_authored_fields(payload)}
    if SCOPE_EXPANSION_FIELD in payload:
        # why: the engine records widened files only in the checkpoint, so the intent file never lists them.
        amended[SCOPE_EXPANSION_FIELD] = with_engine_recorded_expansions(
            payload[SCOPE_EXPANSION_FIELD], checkpoint_intent.get(SCOPE_EXPANSION_FIELD)
        )
    return amended


def _holds_only_engine_recorded_expansions(field: str, stored_value: Any) -> bool:
    return (
        field == SCOPE_EXPANSION_FIELD
        and isinstance(stored_value, list)
        and all(isinstance(item, Mapping) and ENGINE_RECORDED_STAGE_KEY in item for item in stored_value)
    )


def _dropped_intent_fields(payload: dict[str, Any], checkpoint_intent: dict[str, Any]) -> list[str]:
    return [
        key
        for key, stored_value in checkpoint_intent.items()
        if key not in _RUNTIME_METADATA_KEYS
        and key not in payload
        and not _holds_only_engine_recorded_expansions(key, stored_value)
    ]


def _changed_user_fields(payload: dict[str, Any], checkpoint_intent: dict[str, Any]) -> list[str]:
    amended = _amended_intent_data(checkpoint_intent, payload)
    changed = [
        key
        for key in _user_authored_fields(payload)
        if key not in checkpoint_intent or checkpoint_intent[key] != amended[key]
    ]
    return changed + _dropped_intent_fields(payload, checkpoint_intent)


def _immutable_lineage_conflicts(payload: dict[str, Any], checkpoint_intent: dict[str, Any]) -> list[str]:
    return [key for key in _IMMUTABLE_LINEAGE_KEYS if key in payload and checkpoint_intent.get(key) != payload[key]]


def _amendment_refusal(intent_file: str, ignored_fields: list[str]) -> CliRefusal:
    fields = ", ".join(ignored_fields)
    return CliRefusal(
        f"Error: Intent file '{intent_file}' differs from the checkpoint's recorded intent in field(s) the resume "
        f"would silently ignore: {fields}. "
        "Pass --amend-intent to record the amendment on the checkpoint, or start a fresh flow without --checkpoint."
    )


def _rewind_resume_to_planning(args: argparse.Namespace) -> None:
    if args.from_stage not in _REWIND_EXEMPT_STAGES:
        args.from_stage = _REWIND_STAGE


def reject_stray_amend_intent(args: argparse.Namespace) -> None:
    if not getattr(args, "amend_intent", False):
        return
    if not args.checkpoint:
        raise CliRefusal("Error: --amend-intent applies only to a resume from a checkpoint (--checkpoint).")
    if not args.intent_file:
        raise CliRefusal("Error: --amend-intent requires an intent file argument to amend.")


def _refuse_unamendable_file(intent_file: str, payload: dict[str, Any], checkpoint_intent: dict[str, Any]) -> None:
    if immutable_fields := _immutable_lineage_conflicts(payload, checkpoint_intent):
        names = ", ".join(immutable_fields)
        raise CliRefusal(
            f"Error: Intent file '{intent_file}' changes immutable lineage field(s): {names}. "
            "A resume keeps the checkpoint's lineage; start a fresh flow to change them."
        )


def _refuse_dropped_fields(intent_file: str, payload: dict[str, Any], checkpoint_intent: dict[str, Any]) -> None:
    if dropped_fields := _dropped_intent_fields(payload, checkpoint_intent):
        names = ", ".join(dropped_fields)
        raise CliRefusal(
            f"Error: Intent file '{intent_file}' drops field(s) the checkpoint records: {names}. "
            "--amend-intent only changes or adds fields and keeps the checkpoint's value for any field the "
            "file omits; start a fresh flow to drop one."
        )


def _choose_resume_stage(
    args: argparse.Namespace, intent_file: str, changed_fields: list[str], split: _SplitAmendment | None
) -> None:
    if split is not None:
        logger.info(
            "Amended the checkpointed intent from '%s' of a flow split into sub-intents; its children and the "
            "combined pull request continue with the amended intent.",
            intent_file,
        )
        return
    if SCOPE_ONLY_FIELDS.issuperset(changed_fields):
        logger.info(
            "Amended the checkpointed intent from '%s'; only scope field(s) changed (%s), so the resume stage is kept.",
            intent_file,
            ", ".join(changed_fields),
        )
        return
    _rewind_resume_to_planning(args)
    logger.info("Amended the checkpointed intent from '%s' and rewound the resume to planning.", intent_file)


def _superseded_execution(context: Any, continued: InPlaceAmendment | _SplitAmendment | None) -> str | None:
    if continued is None:
        return context.execution_branch
    earlier = context.amendment_superseded_execution
    # why: an amendment applied in place continues its execution branch, so that branch is never superseded
    return None if earlier == continued.execution_branch else earlier


def _restart_for_amended_intent(context: Any, continued: InPlaceAmendment | _SplitAmendment | None) -> None:
    context.amendment_superseded_execution = _superseded_execution(context, continued)
    _withdraw_uncounted_approval(context, _AMENDED_AFTER_APPROVAL)
    restart_review_passes(context)
    context.log(
        f"Amended intent: reset the Stage 4 review iteration budget to {context.max_review_iterations} iteration(s)."
    )


def apply_intent_amendment(args: argparse.Namespace, context: Any, checkpoint_path: str) -> str | None:
    intent_file = getattr(args, "intent_file", None)
    if not intent_file:
        return None
    payload = _load_intent_payload(intent_file)
    checkpoint_intent = context.intent_data if isinstance(context.intent_data, dict) else {}
    _refuse_unamendable_file(intent_file, payload, checkpoint_intent)
    changed_fields = _changed_user_fields(payload, checkpoint_intent)
    changed_fields = changed_fields or _amend_widening.fields_of_unsaved_amendment(args, context)
    if not changed_fields:
        return None
    if not getattr(args, "amend_intent", False):
        silently_ignored = [key for key in changed_fields if key not in _REFRESH_HANDLED_KEYS]
        if silently_ignored:
            raise _amendment_refusal(intent_file, silently_ignored)
        return None
    _refuse_dropped_fields(intent_file, payload, checkpoint_intent)
    amended_intent = _amended_intent_data(checkpoint_intent, payload)
    # why: the current invocation decides the skip; a stale checkpointed dry_run must not drop the amendment row
    dry_run = bool(getattr(args, "dry_run", False))
    # why: decided before the dry-run branch, so both modes decide alike and a refusal precedes every write
    split = decide_split_amendment(context, amended_intent, changed_fields, dry_run)
    in_place = decide_in_place_amendment(context, amended_intent, changed_fields, dry_run) if split is None else None
    widening = _amend_widening.prepare_amendment_widening(
        args, context, amended_intent, changed_fields, (split, in_place)
    )
    if dry_run:
        return _dry_run_report(args, context, checkpoint_path, amended_intent, (changed_fields, split, in_place))
    if split is not None:
        _apply_split_amendment(context, amended_intent, split)
    _record_and_save(context, checkpoint_path, payload, amended_intent, (split, in_place, widening))
    context.intent_amended = True
    _choose_resume_stage(args, intent_file, changed_fields, split)
    return None


def _decision_report(changed_fields: Sequence[str], reviewed_again: Sequence[str], stage: str) -> str:
    children = f"sub-intent(s) {', '.join(reviewed_again)} would be" if reviewed_again else "no sub-intent would be"
    return (
        f"Dry run of the intent amendment: field(s) {', '.join(changed_fields)} would be amended on the existing "
        f"branches; {children} reviewed again; no sub-intent is refused; the resume would start at stage "
        f"'{stage}'. No ledger row, checkpoint or other file was written and no stage ran."
    )


# why: the caller ends the dry run of an amended split flow on this report, before the worktree, the lease and any stage
def _dry_run_report(
    args: argparse.Namespace,
    context: Any,
    checkpoint_path: str,
    amended_intent: dict[str, Any],
    decision: tuple[list[str], _SplitAmendment | None, InPlaceAmendment | None],
) -> str | None:
    changed_fields, split, in_place = decision
    if split is None:
        # why: a flow that was never split keeps its dry-run pipeline, which previews the plan and execute decisions
        context.intent_data = amended_intent
        _restart_for_amended_intent(context, in_place)
        logger.info("Skipped the intent amendment ledger row and checkpoint save for a dry run.")
        context.intent_amended = True
        _choose_resume_stage(args, args.intent_file, changed_fields, None)
        return None
    # why: the split is amended on a copy, so the loaded context holds nothing a later save could write
    preview = copy.deepcopy(context)
    preview.intent_data = amended_intent
    preview.intent_amended = True
    _apply_split_amendment(preview, amended_intent, split)
    _log_child_review_outcomes(preview)
    _restart_for_amended_intent(preview, split)
    _refuse_unresumable_reviewed_children(preview)
    checkpoint_stage = load_checkpoint(checkpoint_path).current_stage.value
    stage = _amended_split_resume_stage(preview, checkpoint_stage, args.from_stage)
    return _decision_report(changed_fields, split.rereviewed_children, stage)


def _record_and_save(
    context: Any,
    checkpoint_path: str,
    payload: dict[str, Any],
    amended_intent: dict[str, Any],
    decision: tuple[_SplitAmendment | None, InPlaceAmendment | None, _amend_widening.AmendmentWidening],
) -> None:
    split, in_place, widening = decision
    checkpoint_intent = context.intent_data if isinstance(context.intent_data, dict) else {}
    row_fields = _user_authored_fields(payload)
    if in_place is not None:
        row_fields[AMENDMENT_IN_PLACE_KEY] = in_place.as_metadata()
    if split is not None:
        row_fields[_SPLIT_AMENDMENT_KEY] = split.as_metadata()
    row = amendment_row(context.intent_branch, checkpoint_intent, row_fields, utc_now_z(), widening.added_paths)
    # why: a refused row leaves all as it was; after a failed save the host entries tell a rerun what to repair
    with _amend_widening.host_scope_widening(context, widening):
        if (recorded := record_amendment_row(context, row)) is not None:
            amended_intent[_ckpt_rev.CHECKPOINT_AMENDMENT_REVISION_KEY] = _ckpt_rev.amendment_revision_token(recorded)
        context.intent_data = amended_intent
        if split is not None:
            _record_child_amendment_rows(context, split.rereviewed_children)
    _restart_for_amended_intent(context, split or in_place)
    # why: a run halted before Stage 2 saves must still resume at planning, never at the stage reached before
    save_checkpoint(context, checkpoint_path, in_flight_stage=FlowStage.PLAN if in_place is not None else None)


def _log_child_review_outcomes(context: Any) -> None:
    # why: a dry run reads the checkpoints only, yet reports the review-done sub-intents at every depth alike
    for _entry, child in checkpointed_child_contexts(context):
        _log_review_done_children(child, _rereviewed_children(child))
        _log_child_review_outcomes(child)


def _record_child_amendment_rows(context: Any, rereviewed: Sequence[str] = ()) -> None:
    payload = _decomposition_payload(context)
    if payload is None:
        return
    # why: a child resumed from its checkpoint reads the intent row on its own branches, never the parent's
    for entry, child in checkpointed_child_contexts(context):
        saved_intent = child.intent_data if isinstance(child.intent_data, dict) else {}
        child_intent = _build_child_intent(context, payload, dict(entry))
        row = amendment_row(child.intent_branch or str(entry["intent_branch"]), saved_intent, child_intent, utc_now_z())
        record_amendment_row(child, row)
        # why: a split child holds its own review-done sub-intents, which the amendment reaches at every depth
        grandchildren_rereviewed = _amend_split_child_progress(child)
        # why: a grandchild resumed from its own checkpoint reads the row on its own branches as well
        child.intent_data = child_intent
        # why: grandchild rows and review checkpoints land first, so a refusal leaves them review-done for a retry
        _record_child_amendment_rows(child, grandchildren_rereviewed)
        child.intent_data = saved_intent
        path = _child_checkpoint_path(context, entry)
        if entry.get("slug") in rereviewed:
            # why: the review that approved the child predates the amendment, so the child resumes at review
            _withdraw_uncounted_approval(child, _AMENDED_AFTER_APPROVAL)
            save_checkpoint(child, path, in_flight_stage=FlowStage.REVIEW)
        elif grandchildren_rereviewed:
            stage = load_checkpoint(path).current_stage
            save_checkpoint(child, path, in_flight_stage=None if stage == FlowStage.COMPLETED else stage)
