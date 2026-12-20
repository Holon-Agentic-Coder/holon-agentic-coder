from __future__ import annotations

from sandbox_executor.ref_names import from_branch_ref, to_branch_ref


def plan_branch_prefix(plan_branch: str) -> str:
    return from_branch_ref(plan_branch)


def execution_branch_ref(plan_prefix: str, exec_id: str) -> str:
    return to_branch_ref(f"{from_branch_ref(plan_prefix)}/{exec_id}")


def fallback_intent_branch(plan_prefix: str) -> str:
    return to_branch_ref(from_branch_ref(plan_prefix).rsplit("/", 1)[0])
