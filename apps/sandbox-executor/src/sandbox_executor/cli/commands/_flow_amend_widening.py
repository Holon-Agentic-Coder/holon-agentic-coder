from __future__ import annotations

import argparse
import contextlib
import copy
import logging
import os
import subprocess
from collections.abc import Generator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from sandbox_executor.cli.commands._flow_amend_record import SCOPE_ONLY_FIELDS, _listed_paths
from sandbox_executor.excluded_paths import ExcludedEntry, excluded_entries, excluded_path_refusal
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow.admission import format_refusal
from sandbox_executor.flow.admission_decision import AdmissionDecision, decide_admission
from sandbox_executor.flow.admission_lock import AdmissionLockError, admission_lock
from sandbox_executor.flow.base_files import list_base_files
from sandbox_executor.flow.git_refs import _resolve_branch_ref
from sandbox_executor.flow.in_flight import AdmissionUnavailable, host_git
from sandbox_executor.flow.in_flight_liveness import fetch_origin
from sandbox_executor.flow.stages.recorded_touch_sets import (
    _effective_plan_branch,
    _effective_touch_set,
    _plan_key,
    _record_host_widening,
    _recorded_touch_set,
    _restore_host_widenings,
    _snapshot_host_widenings,
    _withdraw_host_widening,
)
from sandbox_executor.flow.stages.touch_set_guard import _intent_declared_touch_set
from sandbox_executor.flow.stages.touch_set_widening import widen_touch_set
from sandbox_executor.flow.trusted_widenings import (
    _read_amended_intent,
    _read_origin_widened_paths,
    _read_origin_withdrawn_paths,
    _read_plan_record,
)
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


def _kept_plan_branch(context: Any, changed_fields: Sequence[str], decision: tuple[Any, Any]) -> str | None:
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
    if _resolve_branch_ref(repo_dir, plan_branch) is not None:
        return plan_branch
    record = _read_plan_record(repo_dir, _plan_key(plan_branch))
    # why: the record of an earlier amendment alone holds only the amended intent, no touch set
    return plan_branch if record is not None and (record.accepted is not None or record.widened) else None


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


def _is_directory(repo_dir: str, path: str, base_files: frozenset[str]) -> bool:
    entry = os.path.join(repo_dir, path)
    # why: git tracks a symbolic link as a file, also when it points to a directory
    if os.path.lexists(entry):
        return os.path.isdir(entry) and not os.path.islink(entry)
    return any(base_file.startswith(f"{path}/") for base_file in base_files)


def _base_files_and_ratchets(
    args: argparse.Namespace, context: Any
) -> tuple[frozenset[str], tuple[TouchSetEntry, ...]]:
    # why: a file that origin made a ratchet after the last local fetch must not be taken over
    fetched = fetch_origin(context.target_worktree, _dry_run_git if getattr(args, "dry_run", False) else None)
    base = fetched or list_base_files(context.target_worktree, context.target_branch)
    if isinstance(base, AdmissionUnavailable):
        cause = base.reason
    else:
        ratchets = load_whole_tree_ratchets(context.target_worktree, context.target_branch, base)
        if not isinstance(ratchets, AdmissionUnavailable):
            return base, ratchets.effective_ratchets
        cause = ratchets.reason
    raise CliRefusal(
        f"Error: could not read the whole-tree ratchet list for the amended scope: {cause}. "
        "No amendment row was recorded, the checkpoint is unchanged and no stage ran."
    )


def _filter_added_paths(
    args: argparse.Namespace, context: Any, added: Sequence[str], amended_intent: Mapping[str, Any]
) -> tuple[str, ...]:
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
    base_files, guarded = _base_files_and_ratchets(args, context)
    eligible: list[str] = []
    for path in candidates:
        if _is_directory(context.target_worktree, path, base_files):
            logger.warning("Amended scope did not take over '%s': directory entry.", path)
            continue
        # why: MODULE_BUDGET_CONFIG is in whole_tree_ratchets.json but already authorised above
        if path != MODULE_BUDGET_CONFIG and any(entry_matches(entry, path) for entry in guarded):
            logger.warning("Amended scope did not take over '%s': whole-tree ratchet or gate file.", path)
            continue
        eligible.append(path)
    return tuple(eligible)


def _paths_to_withdraw(
    context: Any, plan_branch: str, amended_intent: Mapping[str, Any], rejected: Sequence[str] = ()
) -> tuple[str, ...]:
    # why: an amendment that failed before its checkpoint save left host entries the checkpoint scope never listed
    active = _read_origin_widened_paths(context.target_worktree, _plan_key(plan_branch), AMENDMENT_WIDENING_ORIGIN)
    scope = set(_listed_paths(amended_intent, "scope"))
    excluded = excluded_entries(amended_intent)
    return tuple(
        path for path in active if path not in scope or path in rejected or excluded_path_refusal(path, excluded)
    )


def _added_paths(context: Any, plan_branch: str, amended_intent: Mapping[str, Any]) -> list[str]:
    checkpoint_intent = context.intent_data if isinstance(context.intent_data, dict) else {}
    before = _listed_paths(checkpoint_intent, "scope")
    repo_dir, plan_id = context.target_worktree, _plan_key(plan_branch)
    withdrawn = _read_origin_withdrawn_paths(repo_dir, plan_id, AMENDMENT_WIDENING_ORIGIN)
    # why: a saved lift leaves the entry withdrawn too, so only the last recorded amendment tells an unsaved removal
    recorded_intent = {**checkpoint_intent, **(_read_amended_intent(repo_dir, plan_id) or {})}
    recorded_scope, recorded_excluded = _listed_paths(recorded_intent, "scope"), excluded_entries(recorded_intent)
    given_up = [
        path for path in withdrawn if path not in recorded_scope or excluded_path_refusal(path, recorded_excluded)
    ]
    excluded = excluded_entries(checkpoint_intent)
    lost = {path for path in given_up if not excluded_path_refusal(path, excluded)}
    return [path for path in _listed_paths(amended_intent, "scope") if path not in before or path in lost]


# why: an intent file equal to the checkpoint must still undo an amendment whose checkpoint save failed
def fields_of_unsaved_amendment(args: argparse.Namespace, context: Any) -> list[str]:
    if not getattr(args, "amend_intent", False) or not isinstance(context.intent_data, dict):
        return []
    plan_branch = _kept_plan_branch(context, (), (None, None))
    if plan_branch is None:
        return []
    if _paths_to_withdraw(context, plan_branch, context.intent_data):
        return ["scope"]
    lost = _added_paths(context, plan_branch, context.intent_data)
    # why: a file that can never be taken over must not make every rerun a new amendment
    return ["scope"] if _filter_added_paths(args, context, lost, context.intent_data) else []


def _dry_run_git(args: list[str], cwd: str) -> subprocess.CompletedProcess[str]:
    # why: a dry run must write nothing under .git, so origin fetch is skipped while local read-only git still runs
    if args and args[0] == "fetch":
        return subprocess.CompletedProcess(args, 0, "", "")
    return host_git(args, cwd)


def _touch_set_without_withdrawn(
    context: Any, prepared: AmendmentWidening, amended_intent: Mapping[str, Any]
) -> TouchSet | None:
    repo_dir, plan_branch = context.target_worktree, str(prepared.plan_branch)
    recorded = _recorded_touch_set(context, repo_dir, plan_branch)
    # why: a path that a review, execution or sub-intent widening admitted too stays in the plan touch set
    held_otherwise = _read_origin_widened_paths(
        repo_dir, _plan_key(plan_branch), AMENDMENT_WIDENING_ORIGIN, other_origins=True
    )
    given_up = set(prepared.withdrawn_paths).difference(held_otherwise)
    accepted = recorded.accepted if recorded.accepted is not None else _intent_declared_touch_set(dict(amended_intent))
    widened = tuple(path for path in recorded.widened if path not in given_up)
    return _effective_touch_set(replace(recorded, accepted=accepted, widened=widened))


def _admit_widened_scope(
    args: argparse.Namespace, context: Any, prepared: AmendmentWidening, amended_intent: Mapping[str, Any]
) -> AdmissionDecision:
    added_paths = prepared.added_paths
    current = _touch_set_without_withdrawn(context, prepared, amended_intent)
    widened = (
        widen_touch_set(current, added_paths)
        if current is not None
        else TouchSet(tuple(TouchSetEntry(path) for path in added_paths))
    )
    admission_ctx = copy.copy(context)
    admission_ctx.plan_branch = prepared.plan_branch
    # why: the current command's switches decide admission, never stale flags stored in the checkpoint
    admission_ctx.dry_run = bool(getattr(args, "dry_run", False))
    admission_ctx.allow_overlap = bool(getattr(args, "allow_overlap", False))
    # why: the resume merges the current command's --supersedes numbers into the context only after the amendment
    admission_ctx.superseded_pull_requests = sorted(
        {*context.superseded_pull_requests, *(getattr(args, "supersedes", None) or ())}
    )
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
    plan_branch = _kept_plan_branch(context, changed_fields, decision)
    if plan_branch is None:
        return AmendmentWidening()
    added = _added_paths(context, plan_branch, amended_intent)
    eligible = _filter_added_paths(args, context, added, amended_intent)
    rejected = [path for path in added if path not in eligible]
    withdrawn = _paths_to_withdraw(context, plan_branch, amended_intent, rejected)
    prepared = AmendmentWidening(plan_branch=plan_branch, added_paths=eligible, withdrawn_paths=withdrawn)
    if eligible:
        admission = _admit_widened_scope(args, context, prepared, amended_intent)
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
    return prepared


def apply_host_scope_widening(context: Any, prepared: AmendmentWidening) -> tuple[str | None, dict[str, Any] | None]:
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


def rollback_host_scope_widening(context: Any, plan_branch: str | None, snapshot: dict[str, Any] | None) -> None:
    if plan_branch is None:
        return
    if error := _restore_host_widenings(context, plan_branch, snapshot):
        logger.warning("Could not roll back the host widening state of '%s': %s", plan_branch, error)


@contextlib.contextmanager
def host_scope_widening(context: Any, prepared: AmendmentWidening) -> Generator[None]:
    plan_branch, snapshot = apply_host_scope_widening(context, prepared)
    try:
        yield
    except BaseException:
        rollback_host_scope_widening(context, plan_branch, snapshot)
        raise
