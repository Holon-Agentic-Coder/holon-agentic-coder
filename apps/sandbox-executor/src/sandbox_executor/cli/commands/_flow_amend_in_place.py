from __future__ import annotations

import logging
import os
from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.cli.commands._flow_amend_record import (
    _RECORD_FAILURES,
    SCOPE_ONLY_FIELDS,
    _fetch_failure,
    _listed_paths,
    _unfetched_branches,
    _unpushable_tip_failure,
)
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.flow.child_progress import MERGED, PROGRESS_KEY
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.resolver_partial_edits import _PartialEditsError, _uncommitted_resolver_paths
from sandbox_executor.flow.stages.plan_amend import (
    _PROBE_FAILURES,
    AMENDMENT_IN_PLACE_KEY,
    REVISE_IN_PLACE,
    InPlaceAmendment,
    in_place_replan,
    is_amendable_in_place,
    recorded_in_place_amendment,
    snapshot_in_place_amendment,
)
from sandbox_executor.flow.stages.plan_amend_refusal import (
    _NOTHING_WRITTEN,
    _is_sub_intent_flow,
    _probe_failure_refusal,
    _refuse_child_intent_amendment,
    _refuse_unusable_plan_branch,
)
from sandbox_executor.flow.stages.split_amendment import (
    _AMENDED_PARENT_FIELDS,
    _SPLIT_AMENDMENT_KEY,
    _checkpointed_child_context,
    _checkpointed_child_entries,
    _decomposition_payload,
    _rereviewed_children,
    _snapshot_split_amendment,
    _SplitAmendment,
)
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.ref_names import from_branch_ref

logger = logging.getLogger(__name__)

_ALLOWING_LISTS = ("scope", "scope_expansion")
_EXCLUDING_LISTS = ("out_of_scope", "reserved")


def _narrowed_scope(checkpoint_intent: Mapping[str, Any], amended_intent: Mapping[str, Any]) -> list[str]:
    narrowed: list[str] = []
    for field in _ALLOWING_LISTS:
        after = _listed_paths(amended_intent, field)
        if removed := [path for path in _listed_paths(checkpoint_intent, field) if path not in after]:
            narrowed.append(f"{field} removes {', '.join(removed)}")
    for field in _EXCLUDING_LISTS:
        before = _listed_paths(checkpoint_intent, field)
        if added := [path for path in _listed_paths(amended_intent, field) if path not in before]:
            narrowed.append(f"{field} adds {', '.join(added)}")
    return narrowed


def _refuse_sub_intent_flow_amendment(context: Any, replanning: Sequence[str]) -> None:
    changed = [name for name in _AMENDED_PARENT_FIELDS if name in replanning]
    if not changed or not _is_sub_intent_flow(context):
        return
    raise CliRefusal(
        f"Error: the amendment changes the field(s) {', '.join(changed)} of the sub-intent flow on "
        f"'{context.intent_branch}'. A sub-intent takes its goal, constraints and acceptance criteria from its "
        f"parent, so they are amended on the parent intent only. {_NOTHING_WRITTEN} Amend the parent intent, or "
        "start a fresh flow for the amended sub-intent."
    )


def _refuse_unappliable_amendment(context: Any, amended_intent: Mapping[str, Any], replanning: Sequence[str]) -> None:
    names = ", ".join(replanning)
    if narrowed := _narrowed_scope(context.intent_data, amended_intent):
        raise CliRefusal(
            f"Error: the amendment changes the replanning field(s) {names} and also narrows the scope "
            f"({'; '.join(narrowed)}). Such an amendment is applied in place on the existing plan and execution "
            f"branches, which cannot give up paths the earlier run was allowed to change. {_NOTHING_WRITTEN} "
            "Amend without narrowing the scope, or start a fresh flow."
        )


# why: the real run records the row on the plan branch and refuses there, so a dry run must refuse alike
def _refuse_unpublished_plan_revision(context: Any, snapshot: InPlaceAmendment) -> None:
    if (unpushable := _unpushable_tip_failure(context, snapshot.plan_branch)) is not None:
        raise CliRefusal(
            f"Error: the local plan branch '{snapshot.plan_branch}' holds an unpublished plan revision (revision "
            f"{snapshot.plan_revision}) that origin does not have ({unpushable}), and an amendment applied in place "
            f"records its row on that branch. {_NOTHING_WRITTEN} Publish or discard the local plan revision, then "
            "run the same command again."
        )


def _refuse_unfetched_branches(repo_dir: str, intent_prefix: str) -> None:
    try:
        unfetched = _unfetched_branches(repo_dir, intent_prefix)
    except _RECORD_FAILURES as exc:
        logger.warning(
            "Could not list the origin branches under '%s' for the dry run of the amendment: %s. The decision uses "
            "the remote-tracking refs already present.",
            intent_prefix,
            redact_agent_secrets(str(exc)) or type(exc).__name__,
        )
        return
    if unfetched:
        raise CliRefusal(
            f"Error: origin holds commits on {', '.join(unfetched)} that this checkout has not fetched, and a dry "
            f"run fetches nothing, so it cannot decide as the real run would. {_NOTHING_WRITTEN} Run `git fetch "
            "origin` in the flow worktree, then run the dry run again."
        )


def _fetch_flow_branches(context: Any, dry_run: bool = False) -> str:
    intent_prefix = from_branch_ref(context.intent_branch or "")
    if dry_run:
        _refuse_unfetched_branches(context.target_worktree or ".", intent_prefix)
        return intent_prefix
    if (fetch_error := _fetch_failure(context.target_worktree or ".", intent_prefix)) is not None:
        logger.warning(
            "Could not fetch the origin branches under '%s' before deciding the in-place amendment: %s. "
            "The decision uses the remote-tracking refs already present.",
            intent_prefix,
            fetch_error,
        )
    return intent_prefix


def _amendment_awaiting_replan(
    context: Any, amended_intent: Mapping[str, Any], dry_run: bool
) -> InPlaceAmendment | None:
    recorded = recorded_in_place_amendment(context.intent_data)
    if recorded is None:
        return None
    try:
        replan = in_place_replan(context, _fetch_flow_branches(context, dry_run))
    except _PROBE_FAILURES as exc:
        raise _probe_failure_refusal(exc, recorded.plan_branch) from exc
    if replan is None or replan.action != REVISE_IN_PLACE:
        return None
    if narrowed := _narrowed_scope(context.intent_data, amended_intent):
        raise CliRefusal(
            f"Error: the in-place amendment of {', '.join(recorded.amended_fields)} still awaits its re-plan, and "
            f"this amendment narrows the scope ({'; '.join(narrowed)}). It would be applied in place on the existing "
            f"plan and execution branches, which cannot give up paths the earlier run was allowed to change. "
            f"{_NOTHING_WRITTEN} Amend without narrowing the scope, or start a fresh flow."
        )
    logger.info(
        "The in-place amendment of %s still awaits its re-plan, so this amendment is also recorded on plan "
        "branch '%s' and the resume stays at planning.",
        ", ".join(recorded.amended_fields),
        recorded.plan_branch,
    )
    return recorded


def checkpointed_child_contexts(context: Any) -> list[tuple[Mapping[str, Any], FlowContext]]:
    payload = _decomposition_payload(context)
    if payload is None:
        return []
    progress = [entry for entry in payload[PROGRESS_KEY] if isinstance(entry, dict)]
    children: list[tuple[Mapping[str, Any], FlowContext]] = []
    for entry, path in _checkpointed_child_entries(context, progress):
        try:
            child = _checkpointed_child_context(context, path)
        except (OSError, ValueError) as exc:
            raise CliRefusal(
                f"Error: could not read the checkpoint {path} of sub-intent '{entry.get('slug')}' to record the "
                f"intent amendment on its branches: {exc}. {_NOTHING_WRITTEN} The checkpoint is unchanged and no "
                "stage ran."
            ) from exc
        children.append((entry, child))
    return children


def _child_branches(entry: Mapping[str, Any], child: FlowContext | None) -> list[str]:
    recorded = [entry.get("intent_branch"), entry.get("execution_branch")]
    if child is not None:
        recorded += [child.intent_branch, child.plan_branch, child.execution_branch]
    return list(dict.fromkeys(str(branch) for branch in recorded if branch))


def _uncommitted_source_paths(repo_dir: str) -> list[str]:
    checkpoint_dir = os.path.dirname(get_default_checkpoint_path("", "flow"))
    try:
        paths = _uncommitted_resolver_paths(repo_dir)
    except (_PartialEditsError, OSError) as exc:
        raise CliRefusal(
            f"Error: could not read the uncommitted changes in the flow worktree '{repo_dir}' before amending the "
            f"flow split into sub-intents: {exc}. {_NOTHING_WRITTEN}"
        ) from exc
    return [path for path in paths if not path.startswith(f"{checkpoint_dir}/")]


# why: a sub-intent continues from its branches and the shared worktree, so work they hold must never be lost
def _refuse_unsafe_child_work(context: Any) -> None:
    payload = _decomposition_payload(context) or {}
    unmerged = [entry for entry in payload[PROGRESS_KEY] if isinstance(entry, dict) and entry.get("status") != MERGED]
    checkpointed = {id(entry): child for entry, child in checkpointed_child_contexts(context)}
    for split_child in (child for child in checkpointed.values() if _decomposition_payload(child) is not None):
        # why: a review-done sub-intent that cannot be reviewed again is refused at every depth before any write
        _rereviewed_children(split_child)
        _refuse_unsafe_child_work(split_child)
    for entry in unmerged:
        for branch in _child_branches(entry, checkpointed.get(id(entry))):
            if (unpushable := _unpushable_tip_failure(context, branch)) is not None:
                raise CliRefusal(
                    f"Error: branch '{branch}' of sub-intent '{entry.get('slug')}' holds work origin does not have "
                    f"({unpushable}). {_NOTHING_WRITTEN} Push or discard that work, then run the same command again."
                )
    if unmerged and (uncommitted := _uncommitted_source_paths(context.target_worktree or ".")):
        raise CliRefusal(
            f"Error: the flow worktree holds uncommitted work ({', '.join(uncommitted)}) that a sub-intent may own. "
            f"{_NOTHING_WRITTEN} Commit or discard that work, then run the same command again."
        )


# why: the real run records the row on the parent's own branches and refuses there, so a dry run must refuse alike
def _refuse_unpushed_parent_work(context: Any) -> None:
    payload = _decomposition_payload(context) or {}
    recorded_on = (context.intent_branch, context.execution_branch or payload.get("execution_branch"))
    for branch in dict.fromkeys(str(name) for name in recorded_on if name):
        if (unpushable := _unpushable_tip_failure(context, branch)) is not None:
            raise CliRefusal(
                f"Error: branch '{branch}' of the flow split into sub-intents holds work origin does not have "
                f"({unpushable}), and the amendment records its row on that branch. {_NOTHING_WRITTEN} Push or "
                "discard that work, then run the same command again."
            )


def decide_split_amendment(
    context: Any, amended_intent: dict[str, Any], changed_fields: Sequence[str], dry_run: bool = False
) -> _SplitAmendment | None:
    replanning = [name for name in changed_fields if name not in SCOPE_ONLY_FIELDS]
    if not replanning:
        return None
    _refuse_sub_intent_flow_amendment(context, replanning)
    if _decomposition_payload(context) is None:
        return None
    # why: metadata of an earlier amendment no longer describes the pending one
    amended_intent.pop(AMENDMENT_IN_PLACE_KEY, None)
    amended_intent.pop(_SPLIT_AMENDMENT_KEY, None)
    _refuse_child_intent_amendment(context, replanning)
    if not is_amendable_in_place(context):
        return None
    _refuse_unappliable_amendment(context, amended_intent, replanning)
    _fetch_flow_branches(context, dry_run)
    _refuse_unusable_plan_branch(context)
    _refuse_unpushed_parent_work(context)
    # why: the real run records a row on each checkpointed child, so an unreadable one refuses before any write
    _refuse_unsafe_child_work(context)
    snapshot = _snapshot_split_amendment(context, replanning)
    if snapshot is not None:
        amended_intent[_SPLIT_AMENDMENT_KEY] = snapshot.as_metadata()
    return snapshot


def decide_in_place_amendment(
    context: Any, amended_intent: dict[str, Any], changed_fields: Sequence[str], dry_run: bool = False
) -> InPlaceAmendment | None:
    replanning = [name for name in changed_fields if name not in SCOPE_ONLY_FIELDS]
    if not replanning:
        # why: the planner of a pending in-place amendment reads the intent on the plan branch, scope included
        return _amendment_awaiting_replan(context, amended_intent, dry_run)
    # why: metadata of an earlier amendment no longer describes the pending one
    amended_intent.pop(AMENDMENT_IN_PLACE_KEY, None)
    amended_intent.pop(_SPLIT_AMENDMENT_KEY, None)
    _refuse_sub_intent_flow_amendment(context, replanning)
    _refuse_child_intent_amendment(context, replanning)
    if not is_amendable_in_place(context) or _decomposition_payload(context) is not None:
        return None
    _refuse_unappliable_amendment(context, amended_intent, replanning)
    _fetch_flow_branches(context, dry_run)
    _refuse_unusable_plan_branch(context)
    try:
        snapshot = snapshot_in_place_amendment(context, list(changed_fields))
    except _PROBE_FAILURES as exc:
        raise _probe_failure_refusal(exc, str(context.plan_branch)) from exc
    if snapshot is None:
        logger.info("The amendment is not applied in place: origin holds no plan branch '%s'.", context.plan_branch)
        return None
    _refuse_unpublished_plan_revision(context, snapshot)
    amended_intent[AMENDMENT_IN_PLACE_KEY] = snapshot.as_metadata()
    logger.info(
        "The amendment of %s is applied in place: plan branch '%s' (revision %d) and execution branch '%s'.",
        ", ".join(replanning),
        snapshot.plan_branch,
        snapshot.plan_revision,
        snapshot.execution_branch or "none yet",
    )
    return snapshot
