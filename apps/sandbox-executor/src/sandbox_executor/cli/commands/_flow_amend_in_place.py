from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.cli.commands._flow_amend_record import SCOPE_ONLY_FIELDS, _fetch_failure, _listed_paths
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow.child_progress import has_recorded_decomposition
from sandbox_executor.flow.context import FlowStage
from sandbox_executor.flow.git_refs import LOCAL_HEAD_REF_PREFIX, ORIGIN_REF_PREFIX
from sandbox_executor.flow.review.ledger_commit import (
    _approved_unpushed_heads,
    _is_ancestor,
    _only_ledger_commits_ahead,
    _verified_rev,
)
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
from sandbox_executor.ref_names import from_branch_ref

logger = logging.getLogger(__name__)

_ALLOWING_LISTS = ("scope", "scope_expansion")
_EXCLUDING_LISTS = ("out_of_scope", "reserved")
_NOTHING_WRITTEN = "Nothing was written: no ledger row, no branch and no pull request."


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


def _refuse_unappliable_amendment(context: Any, amended_intent: Mapping[str, Any], replanning: Sequence[str]) -> None:
    names = ", ".join(replanning)
    if narrowed := _narrowed_scope(context.intent_data, amended_intent):
        raise CliRefusal(
            f"Error: the amendment changes the replanning field(s) {names} and also narrows the scope "
            f"({'; '.join(narrowed)}). Such an amendment is applied in place on the existing plan and execution "
            f"branches, which cannot give up paths the earlier run was allowed to change. {_NOTHING_WRITTEN} "
            "Amend without narrowing the scope, or start a fresh flow."
        )
    if has_recorded_decomposition(context.stage_results.get(FlowStage.EXECUTE.value), context.plan_branch):
        raise CliRefusal(
            f"Error: the amendment changes the field(s) {names}, but the plan of this flow was split into "
            f"sub-intents, and a plan split into sub-intents cannot be amended in place. {_NOTHING_WRITTEN} "
            "Start a fresh flow for the amended intent."
        )


def _holds_unpublished_plan_commits(context: Any, plan_branch: str) -> bool:
    repo_dir = context.target_worktree
    try:
        local = _verified_rev(repo_dir, f"{LOCAL_HEAD_REF_PREFIX}{plan_branch}")
        origin = _verified_rev(repo_dir, f"{ORIGIN_REF_PREFIX}{plan_branch}")
        if not local or not origin or _is_ancestor(repo_dir, local, origin):
            return False
        if not _is_ancestor(repo_dir, origin, local):
            return True
        return not _only_ledger_commits_ahead(repo_dir, local, plan_branch, _approved_unpushed_heads(context))
    except _PROBE_FAILURES:
        return False


# why: the real run records the row on the plan branch and refuses there, so a dry run must refuse alike
def _refuse_unpublished_plan_revision(context: Any, snapshot: InPlaceAmendment) -> None:
    if _holds_unpublished_plan_commits(context, snapshot.plan_branch):
        raise CliRefusal(
            f"Error: the local plan branch '{snapshot.plan_branch}' holds an unpublished plan revision (revision "
            f"{snapshot.plan_revision}) that origin does not have, and an amendment applied in place records its "
            f"row on that branch. {_NOTHING_WRITTEN} Publish or discard the local plan revision, then run the same "
            "command again."
        )


def _fetch_flow_branches(context: Any) -> str:
    intent_prefix = from_branch_ref(context.intent_branch or "")
    if (fetch_error := _fetch_failure(context.target_worktree or ".", intent_prefix)) is not None:
        logger.warning(
            "Could not fetch the origin branches under '%s' before deciding the in-place amendment: %s. "
            "The decision uses the remote-tracking refs already present.",
            intent_prefix,
            fetch_error,
        )
    return intent_prefix


def _amendment_awaiting_replan(context: Any, amended_intent: Mapping[str, Any]) -> InPlaceAmendment | None:
    recorded = recorded_in_place_amendment(context.intent_data)
    if recorded is None:
        return None
    try:
        replan = in_place_replan(context, _fetch_flow_branches(context))
    except _PROBE_FAILURES:
        return None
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


def decide_in_place_amendment(
    context: Any, amended_intent: dict[str, Any], changed_fields: Sequence[str]
) -> InPlaceAmendment | None:
    replanning = [name for name in changed_fields if name not in SCOPE_ONLY_FIELDS]
    if not replanning:
        # why: the planner of a pending in-place amendment reads the intent on the plan branch, scope included
        return _amendment_awaiting_replan(context, amended_intent)
    # why: metadata of an earlier amendment no longer describes the pending one
    amended_intent.pop(AMENDMENT_IN_PLACE_KEY, None)
    if not is_amendable_in_place(context):
        return None
    _refuse_unappliable_amendment(context, amended_intent, replanning)
    _fetch_flow_branches(context)
    snapshot = snapshot_in_place_amendment(context, list(changed_fields))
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
