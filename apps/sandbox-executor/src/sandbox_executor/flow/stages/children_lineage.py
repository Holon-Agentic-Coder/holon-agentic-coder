from __future__ import annotations

import copy
from typing import Any

from sandbox_executor.base_ci_gate import REPAIRS_BASE_FIELD, child_repairs_base
from sandbox_executor.flow.child_progress import _PARENT_AMENDMENT_KEY, MERGED, _sub_intent_depth, sub_intent_item
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.stages.work_item_children import propagate_work_item
from sandbox_executor.flow.sub_intent_records import _SUB_INTENT_FIELD, _item_sub_intent
from sandbox_executor.intent_assumption_rules import default_assumptions_fields
from sandbox_executor.naming import parse_stage_id
from sandbox_executor.plan_paths import is_child_plan_branch, split_plan_branch
from sandbox_executor.ref_names import execution_id_of, from_branch_ref, to_branch_ref

_EXECUTION_KIND = "E"
# why: a child must obey the parent's constraints the same way it obeys the parent's exclusions
_INHERITED_SAFETY_LISTS = ("constraints", "out_of_scope", "reserved")


def _deciding_lineage(deciding_branch: str) -> dict[str, str]:
    deciding_path = from_branch_ref(deciding_branch)
    leaf = execution_id_of(deciding_path)
    leaf_stage = parse_stage_id(leaf)
    decided_by_execution = leaf_stage is not None and leaf_stage.kind == _EXECUTION_KIND
    plan_path = deciding_path.removesuffix(f"/{leaf}") if decided_by_execution else deciding_path
    intent_path, plan_id = split_plan_branch(plan_path)
    # why: a sub-intent branch is its own plan, so the intent that lists a grandchild is the child plan path itself
    plan_path_is_the_intent = not plan_id or is_child_plan_branch(plan_path)
    parent_intent_id = plan_path if plan_path_is_the_intent else intent_path or plan_path
    lineage = {
        "parent_intent_id": parent_intent_id,
        "parent_intent_branch": to_branch_ref(parent_intent_id),
        "deciding_branch": to_branch_ref(deciding_path),
    }
    if plan_id:
        lineage["parent_plan_id"] = plan_id
    if decided_by_execution:
        lineage["parent_execution_id"] = leaf
    return lineage


def _inherited_safety_lists(intent_data: dict[str, Any]) -> dict[str, list[Any]]:
    return {
        field_name: copy.deepcopy(intent_data[field_name])
        for field_name in _INHERITED_SAFETY_LISTS
        if isinstance(intent_data.get(field_name), list)
    }


def _effective_amendment(context: FlowContext, payload: dict[str, Any], entry: dict[str, Any]) -> Any:
    if entry.get("status") == MERGED:
        return None
    return payload.get(_PARENT_AMENDMENT_KEY) or context.intent_data.get(_PARENT_AMENDMENT_KEY)


def _build_child_intent(context: FlowContext, payload: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any]:
    amendment = _effective_amendment(context, payload, entry)
    item = sub_intent_item(payload, entry, amendment)
    slug = str(entry["slug"])
    plan_branch = str(payload["plan_branch"])
    sub_intent = _item_sub_intent({**item, "slug": slug}, int(entry["index"]))
    child_data: dict[str, Any] = {
        "branch": str(entry["intent_branch"]).removesuffix("/_"),
        "slug": slug,
        "description": str(item.get("description") or item.get("goal") or slug),
        "goal": sub_intent["acceptance"],
        "target_branch": plan_branch,
        "sub_intent_depth": _sub_intent_depth(context.intent_data) + 1,
    }
    child_data.update(_deciding_lineage(plan_branch))
    if is_child_plan_branch(child_data["branch"]):
        child_data[_SUB_INTENT_FIELD] = sub_intent
    if child_repairs_base(context.intent_data, item):
        child_data[REPAIRS_BASE_FIELD] = True
    if payload.get("entropy_budget") is not None:
        child_data["entropy_budget"] = payload["entropy_budget"]
    labels = context.intent_data.get("labels")
    if isinstance(labels, list):
        child_data["labels"] = list(labels)
    child_data.update(_inherited_safety_lists(context.intent_data))
    if isinstance(amendment, dict):
        child_data[_PARENT_AMENDMENT_KEY] = copy.deepcopy(amendment)
    if entry.get("original_slug"):
        child_data["original_slug"] = entry["original_slug"]
    for field_name, default_value in default_assumptions_fields().items():
        value = item.get(field_name)
        if value is None:
            value = context.intent_data.get(field_name)
        child_data[field_name] = copy.deepcopy(default_value if value is None else value)
    propagate_work_item(context.intent_data, child_data, payload, entry)
    # why: a deeper child inherits the root scope from its parent's root_scope; only the root intent carries scope
    root_scope = context.intent_data.get("root_scope") or context.intent_data.get("scope")
    if isinstance(root_scope, list) and root_scope:
        child_data["root_scope"] = list(root_scope)
    return child_data
