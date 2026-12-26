from __future__ import annotations

from collections.abc import Mapping, Sequence

from sandbox_executor.flow.review.streaming_drops import _DroppedPatch


def reconcile_unlanded_patches(
    input_keys: Sequence[str],
    landed_keys: Sequence[str],
    existing_drops: Sequence[_DroppedPatch],
    finding_ids_by_key: Mapping[str, tuple[str, ...]],
    fallback_reason: str,
    fallback_detail: str,
    *,
    fallback_check: str = "",
) -> list[_DroppedPatch]:
    landed = set(landed_keys)
    recorded = {drop.issue_key for drop in existing_drops}
    reconciled = list(existing_drops)
    for key in input_keys:
        if key in landed or key in recorded:
            continue
        reconciled.append(
            _DroppedPatch(
                key,
                finding_ids_by_key.get(key, ()),
                fallback_reason,
                fallback_detail,
                check=fallback_check,
            )
        )
        recorded.add(key)
    return reconciled
