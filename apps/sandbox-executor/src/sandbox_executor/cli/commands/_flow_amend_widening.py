from __future__ import annotations

import argparse
import copy
import logging
import os
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sandbox_executor.cli.commands._flow_amend_record import SCOPE_ONLY_FIELDS, _listed_paths
from sandbox_executor.excluded_paths import ExcludedEntry, excluded_entries, excluded_path_refusal
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow import admission as _flow_admission
from sandbox_executor.flow.admission import format_refusal
from sandbox_executor.flow.admission_decision import AdmissionDecision, decide_admission
from sandbox_executor.flow.admission_lock import AdmissionLockError, admission_lock
from sandbox_executor.flow.base_files import list_base_files
from sandbox_executor.flow.git_refs import _resolve_branch_ref
from sandbox_executor.flow.in_flight import AdmissionUnavailable, host_git
from sandbox_executor.flow.stages.recorded_touch_sets import (
    _effective_plan_branch,
    _plan_key,
    _record_host_widening,
    _restore_host_widenings,
    _snapshot_host_widenings,
    _withdraw_host_widening,
)
from sandbox_executor.flow.stages.touch_set_guard import _resolve_effective_touch_set
from sandbox_executor.flow.stages.touch_set_widening import widen_touch_set
from sandbox_executor.flow.trusted_widenings import _read_origin_widened_paths, _read_plan_record
from sandbox_executor.flow.whole_tree_ratchets import load_whole_tree_ratchets
from sandbox_executor.module_budget_guard import (
    MODULE_BUDGET_CHANGE_FIELD,
    MODULE_BUDGET_CONFIG,
    module_budget_change_authorised,
)
from sandbox_executor.touch_set import _GLOB_CHARS, TouchSet, TouchSetEntry, entry_matches

logger = logging.getLogger(__name__)

AMENDMENT_WIDENING_ORIGIN = "amendment"


@dataclass(frozen=True)
class AmendmentWidening:
    plan_branch: str | None = None
    added_paths: tuple[str, ...] = ()
    withdrawn_paths: tuple[str, ...] = ()


def _keeps_plan_branch(context: Any, changed_fields: Sequence[str], decision: tuple[Any, Any]) -> str | None:
    split, in_place = decision
    if split is None and in_place is None and not SCOPE_ONLY_FIELDS.issuperset(changed_fields):
        return None
    repo_dir = getattr(context, "target_worktree", None)
    if not repo_dir or not os.path.exists(os.path.join(repo_dir, ".git")):
        return None
    plan_branch = _effective_plan_branch(context)
    if not plan_branch:
        return None
    # why: a flow without a published/local plan branch or host touch-set record has no plan touch set to widen
    has_ref = _resolve_branch_ref(repo_dir, plan_branch) is not None
    if not has_ref and _read_plan_record(repo_dir, _plan_key(plan_branch)) is None:
        return None
    return plan_branch


def _static_skip_reason(path: str, amended_intent: Mapping[str, Any], excluded: Sequence[ExcludedEntry]) -> str | None:
    if path.endswith("/"):
        return "directory entry"
    if any(char in path for char in _GLOB_CHARS):
        return "glob pattern"
    if exclusion := excluded_path_refusal(path, excluded):
        return exclusion
    if path == MODULE_BUDGET_CONFIG and not module_budget_change_authorised(amended_intent):
        return f"module budget file without '{MODULE_BUDGET_CHANGE_FIELD}'"
    return None


def _ratchet_entries(context: Any) -> tuple[TouchSetEntry, ...]:
    base = list_base_files(context.target_worktree, context.target_branch)
    ratchets = (
        base
        if isinstance(base, AdmissionUnavailable)
        else load_whole_tree_ratchets(context.target_worktree, context.target_branch, base)
    )
    if isinstance(ratchets, AdmissionUnavailable):
        raise CliRefusal(
            f"Error: could not read the whole-tree ratchet list for the amended scope: {ratchets.reason}. "
            "No amendment row was recorded, the checkpoint is unchanged and no stage ran."
        )
    return ratchets.effective_ratchets


def _filter_added_paths(context: Any, added: Sequence[str], amended_intent: Mapping[str, Any]) -> tuple[str, ...]:
    excluded = excluded_entries(amended_intent)
    candidates: list[str] = []
    for path in added:
        reason = _static_skip_reason(path, amended_intent, excluded)
        if reason is not None:
            logger.warning("Amended scope did not take over '%s': %s.", path, reason)
            continue
        candidates.append(path)
    if not candidates:
        return ()
    guarded = _ratchet_entries(context)
    eligible: list[str] = []
    for path in candidates:
        # why: MODULE_BUDGET_CONFIG is in whole_tree_ratchets.json but already authorised above
        if path != MODULE_BUDGET_CONFIG and any(entry_matches(entry, path) for entry in guarded):
            logger.warning("Amended scope did not take over '%s': whole-tree ratchet or gate file.", path)
            continue
        eligible.append(path)
    return tuple(eligible)


def _paths_to_withdraw(
    context: Any,
    plan_branch: str,
    checkpoint_intent: Mapping[str, Any],
    amended_intent: Mapping[str, Any],
) -> tuple[str, ...]:
    removed: list[str] = []
    if "scope" in amended_intent:
        after_scope = set(_listed_paths(amended_intent, "scope"))
        removed.extend(path for path in _listed_paths(checkpoint_intent, "scope") if path not in after_scope)
    excluded = excluded_entries(amended_intent)
    if excluded:
        active = _read_origin_widened_paths(context.target_worktree, _plan_key(plan_branch), AMENDMENT_WIDENING_ORIGIN)
        removed.extend(path for path in active if excluded_path_refusal(path, excluded))
    return tuple(dict.fromkeys(removed))


def _dry_run_git(args: list[str], cwd: str) -> subprocess.CompletedProcess[str]:
    # why: a dry run must write nothing under .git, so origin fetch is skipped while local read-only git still runs
    if args and args[0] == "fetch":
        return subprocess.CompletedProcess(args, 0, "", "")
    return host_git(args, cwd)


def _has_custom_admission_hook() -> bool:
    hook = _flow_admission.check_admission
    return (
        getattr(hook, "__module__", None) != _flow_admission.__name__
        or getattr(hook, "__name__", None) != "check_admission"
    )


def _admit_widened_scope(
    args: argparse.Namespace, context: Any, plan_branch: str, added_paths: Sequence[str]
) -> AdmissionDecision:
    current = _resolve_effective_touch_set(context)
    widened = (
        widen_touch_set(current, added_paths)
        if current is not None
        else TouchSet(tuple(TouchSetEntry(path) for path in added_paths))
    )
    admission_ctx = copy.copy(context)
    admission_ctx.plan_branch = plan_branch
    # why: the current command's switches decide admission, never stale flags stored in the checkpoint
    admission_ctx.dry_run = bool(getattr(args, "dry_run", False))
    admission_ctx.allow_overlap = bool(getattr(args, "allow_overlap", False))
    if _has_custom_admission_hook():
        # why: honour callers that replace flow.admission.check_admission instead of shelling out to host git/gh
        return _flow_admission.check_admission(admission_ctx)
    if admission_ctx.dry_run:
        return decide_admission(admission_ctx, None, _dry_run_git, None, own=widened)
    try:
        with admission_lock(context.target_worktree, None, report=context.log):
            return decide_admission(admission_ctx, None, None, None, own=widened)
    except AdmissionLockError as exc:
        raise CliRefusal(
            f"Error: could not admit amended scope ({', '.join(added_paths)}): the admission lock could not be "
            f"taken: {exc}. No amendment row was recorded, the checkpoint is unchanged and no stage ran."
        ) from exc


def prepare_amendment_widening(
    args: argparse.Namespace,
    context: Any,
    amended_intent: Mapping[str, Any],
    changed_fields: Sequence[str],
    decision: tuple[Any, Any],
) -> AmendmentWidening:
    plan_branch = _keeps_plan_branch(context, changed_fields, decision)
    if plan_branch is None:
        return AmendmentWidening()
    checkpoint_intent = context.intent_data if isinstance(context.intent_data, dict) else {}
    added: list[str] = []
    if "scope" in amended_intent:
        before_scope = _listed_paths(checkpoint_intent, "scope")
        added = [path for path in _listed_paths(amended_intent, "scope") if path not in before_scope]
    eligible = _filter_added_paths(context, added, amended_intent)
    withdrawn = _paths_to_withdraw(context, plan_branch, checkpoint_intent, amended_intent)
    if eligible:
        admission = _admit_widened_scope(args, context, plan_branch, eligible)
        if not admission.admitted:
            raise CliRefusal(
                f"Error: amended scope widening refused for {', '.join(eligible)}: {format_refusal(admission)} "
                "No amendment row was recorded, the checkpoint is unchanged and no stage ran."
            )
        if admission.overridden:
            logger.warning(
                "Amended scope widening for %s admitted by --allow-overlap: %s",
                ", ".join(eligible),
                format_refusal(admission),
            )
    return AmendmentWidening(plan_branch=plan_branch, added_paths=eligible, withdrawn_paths=withdrawn)


def apply_host_scope_widening(
    context: Any, prepared: AmendmentWidening
) -> tuple[str | None, list[dict[str, Any]] | None]:
    if not prepared.plan_branch or (not prepared.added_paths and not prepared.withdrawn_paths):
        return None, None
    plan_branch = prepared.plan_branch
    affected = ", ".join(dict.fromkeys([*prepared.added_paths, *prepared.withdrawn_paths]))
    snapshot, snap_error = _snapshot_host_widenings(context, plan_branch)
    if snap_error is not None:
        raise CliRefusal(
            f"Error: could not record the host widening for {affected}: {snap_error}. "
            "No amendment row was recorded, the checkpoint is unchanged and no stage ran."
        )
    error = _withdraw_host_widening(context, plan_branch, prepared.withdrawn_paths, AMENDMENT_WIDENING_ORIGIN)
    if error is None and prepared.added_paths:
        reason = f"amended intent scope for {_plan_key(plan_branch)}"
        error = _record_host_widening(
            context, plan_branch, prepared.added_paths, reason, origin=AMENDMENT_WIDENING_ORIGIN
        )
    if error is not None:
        rollback_host_scope_widening(context, plan_branch, snapshot)
        raise CliRefusal(
            f"Error: could not record the host widening for {affected}: {error}. "
            "No amendment row was recorded, the checkpoint is unchanged and no stage ran."
        )
    return plan_branch, snapshot


def rollback_host_scope_widening(context: Any, plan_branch: str | None, snapshot: list[dict[str, Any]] | None) -> None:
    if plan_branch is None:
        return
    if error := _restore_host_widenings(context, plan_branch, snapshot):
        logger.warning("Could not roll back the host widening state of '%s': %s", plan_branch, error)


def record_row_with_scope_widening(
    context: Any,
    row: Mapping[str, Any],
    prepared: AmendmentWidening,
    record_row: Callable[[Any, Mapping[str, Any]], None],
) -> None:
    plan_branch, snapshot = apply_host_scope_widening(context, prepared)
    try:
        record_row(context, row)
    except BaseException:
        rollback_host_scope_widening(context, plan_branch, snapshot)
        raise
