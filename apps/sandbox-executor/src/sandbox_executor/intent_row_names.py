from __future__ import annotations

from sandbox_executor.ref_names import from_branch_ref, to_branch_ref


def intent_row_names(intent_id: str) -> dict[str, str]:
    bare_intent_id = from_branch_ref(intent_id)
    return {"intent_id": bare_intent_id, "intent_branch": to_branch_ref(bare_intent_id), "branch": bare_intent_id}
