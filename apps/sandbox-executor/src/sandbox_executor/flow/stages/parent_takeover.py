from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.excluded_paths import excluded_entries, excluded_path_refusal
from sandbox_executor.flow.base_files import list_base_files
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.in_flight import AdmissionUnavailable
from sandbox_executor.flow.stages.recorded_touch_sets import (
    _plan_key,
    _record_host_widening,
    _recorded_touch_set,
)
from sandbox_executor.flow.trusted_widenings import _read_amended_intent, _read_plan_record
from sandbox_executor.flow.whole_tree_ratchets import load_whole_tree_ratchets
from sandbox_executor.git_ref_helpers import _execution_parent_plan_branch
from sandbox_executor.intent_refresh import listed_expansion_path
from sandbox_executor.module_budget_guard import MODULE_BUDGET_CONFIG, module_budget_change_authorised
from sandbox_executor.touch_set import _GLOB_CHARS, TouchSet, TouchSetEntry, entry_matches

_BY_WIDENING = "admitted_widening"
_BY_AMENDED_SCOPE = "sub_intent_plan_file_named_in_amended_scope"


def _guarded_entries(context: FlowContext) -> tuple[TouchSetEntry, ...] | None:
    base = list_base_files(context.target_worktree, context.target_branch)
    ratchets = (
        base
        if isinstance(base, AdmissionUnavailable)
        else load_whole_tree_ratchets(context.target_worktree, context.target_branch, base)
    )
    if isinstance(ratchets, AdmissionUnavailable):
        context.log(f"Stage 3: the amended scope brings in no file, the ratchet list is unreadable: {ratchets.reason}")
        return None
    return ratchets.effective_ratchets


def _may_come_by_amendment(path: str, amended: Mapping[str, Any], guarded: Sequence[TouchSetEntry]) -> bool:
    if path.endswith("/") or any(char in path for char in _GLOB_CHARS):
        return False
    if path == MODULE_BUDGET_CONFIG:
        return module_budget_change_authorised(amended)
    # why: no intent field allows a ratchet or gate file, so this rule never brings one in.
    return not any(entry_matches(entry, path) for entry in guarded)


def _files_named_by_amendment(context: FlowContext) -> frozenset[str]:
    # why: the host copy written by --amend-intent; every ledger row and intent file is within an agent's reach.
    amended = _read_amended_intent(context.target_worktree, _plan_key(str(context.plan_branch)))
    if amended is None or amended.get("intent_branch") != str(context.intent_branch):
        return frozenset()
    guarded = _guarded_entries(context)
    if guarded is None:
        return frozenset()
    # why: the checkpoint's lists only ever add exclusions, since a later amendment file may omit an unchanged list.
    excluded = (*excluded_entries(amended), *excluded_entries(context.intent_data))
    named = map(listed_expansion_path, amended.get("scope") or [])
    return frozenset(
        path
        for path in named
        if path and _may_come_by_amendment(path, amended, guarded) and not excluded_path_refusal(path, excluded)
    )


def _child_files(context: FlowContext, child_plan: str, named: frozenset[str]) -> dict[str, str]:
    record = _read_plan_record(context.target_worktree, _plan_key(child_plan))
    if record is None:
        return {}
    planned = TouchSet.from_row(list(record.accepted or ()))
    listed = planned.entries if planned is not None else ()
    by_scope = {entry.path: _BY_AMENDED_SCOPE for entry in listed if entry.path in named}
    # why: a widening was admitted by itself; the planning agent writes the accepted set, so only amended scope counts.
    return by_scope | dict.fromkeys(record.widened, _BY_WIDENING)


def _take_over_child_files(
    context: FlowContext, plan_branch: str, children: Sequence[dict[str, Any]]
) -> tuple[str | None, list[dict[str, str]]]:
    taken: list[dict[str, str]] = []
    if not context.target_worktree or context.dry_run:
        return None, taken
    accepted = _recorded_touch_set(context, context.target_worktree, plan_branch).accepted
    if accepted is None:
        return None, taken
    named = _files_named_by_amendment(context)
    nested_under_this_plan = plan_branch.removesuffix("_")
    for child in children:
        child_plan = _execution_parent_plan_branch(str(child.get("execution_branch") or ""))
        if not child_plan or not child_plan.startswith(nested_under_this_plan):
            continue
        files = {
            path: rule
            for path, rule in _child_files(context, child_plan, named).items()
            if not any(entry_matches(entry, path) for entry in accepted.entries)
        }
        slug = str(child.get("slug"))
        error = _record_host_widening(context, plan_branch, list(files), f"admitted for sub-intent {slug}")
        if error is not None:
            return error, taken
        taken += [
            {"path": path, "sub_intent": slug, "plan_id": _plan_key(child_plan), "rule": rule}
            for path, rule in files.items()
        ]
    return None, taken
