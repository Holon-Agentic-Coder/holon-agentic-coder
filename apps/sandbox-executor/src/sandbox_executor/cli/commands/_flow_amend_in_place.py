from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.cli.commands._flow_amend_record import (
    SCOPE_ONLY_FIELDS,
    _fetch_failure,
    _listed_paths,
    _unpushable_tip_failure,
)
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow.checkpoint import load_checkpoint
from sandbox_executor.flow.child_progress import PROGRESS_KEY
from sandbox_executor.flow.context import FlowContext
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
    _probe_failure_refusal,
    _refuse_child_intent_amendment,
    _refuse_unusable_plan_branch,
)
from sandbox_executor.flow.stages.split_amendment import (
    _SPLIT_AMENDMENT_KEY,
    _checkpointed_child_entries,
    _decomposition_payload,
    _snapshot_split_amendment,
    _SplitAmendment,
)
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
            children.append((entry, load_checkpoint(path).context))
        except (OSError, ValueError) as exc:
            raise CliRefusal(
                f"Error: could not read the checkpoint {path} of sub-intent '{entry.get('slug')}' to record the "
                f"intent amendment on its branches: {exc}. {_NOTHING_WRITTEN} The checkpoint is unchanged and no "
                "stage ran."
            ) from exc
    return children


def decide_split_amendment(
    context: Any, amended_intent: dict[str, Any], changed_fields: Sequence[str]
) -> _SplitAmendment | None:
    replanning = [name for name in changed_fields if name not in SCOPE_ONLY_FIELDS]
    if not replanning or _decomposition_payload(context) is None:
        return None
    # why: metadata of an earlier amendment no longer describes the pending one
    amended_intent.pop(AMENDMENT_IN_PLACE_KEY, None)
    amended_intent.pop(_SPLIT_AMENDMENT_KEY, None)
    _refuse_child_intent_amendment(context, replanning)
    if not is_amendable_in_place(context):
        return None
    _refuse_unappliable_amendment(context, amended_intent, replanning)
    _fetch_flow_branches(context)
    _refuse_unusable_plan_branch(context)
    # why: the real run records a row on each checkpointed child, so an unreadable one refuses before any write
    checkpointed_child_contexts(context)
    snapshot = _snapshot_split_amendment(context, replanning)
    if snapshot is not None:
        amended_intent[_SPLIT_AMENDMENT_KEY] = snapshot.as_metadata()
    return snapshot


def decide_in_place_amendment(
    context: Any, amended_intent: dict[str, Any], changed_fields: Sequence[str]
) -> InPlaceAmendment | None:
    replanning = [name for name in changed_fields if name not in SCOPE_ONLY_FIELDS]
    if not replanning:
        # why: the planner of a pending in-place amendment reads the intent on the plan branch, scope included
        return _amendment_awaiting_replan(context, amended_intent)
    # why: metadata of an earlier amendment no longer describes the pending one
    amended_intent.pop(AMENDMENT_IN_PLACE_KEY, None)
    amended_intent.pop(_SPLIT_AMENDMENT_KEY, None)
    _refuse_child_intent_amendment(context, replanning)
    if not is_amendable_in_place(context) or _decomposition_payload(context) is not None:
        return None
    _refuse_unappliable_amendment(context, amended_intent, replanning)
    _fetch_flow_branches(context)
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
