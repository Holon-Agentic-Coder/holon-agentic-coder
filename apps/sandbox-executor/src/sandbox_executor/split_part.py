from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sandbox_executor.criterion_owners import (
    criteria_named_by_other_parts,
    description_without_recorded_owners,
    exclusive_owned_criteria,
)
from sandbox_executor.decomposition_rule import DecompositionDecision, InvalidPlanDecisionError
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.plan_paths import bare_branch, is_row_of_plan

_PLANS_LEDGER = os.path.join("holon-knowledge", "ledger", "plans.jsonl")


@dataclass(frozen=True)
class SplitPart:
    plan_branch: str
    slug: str
    description: str
    earlier: tuple[tuple[str, str], ...]
    later: tuple[tuple[str, str], ...]
    owned_criteria: tuple[str, ...] = ()
    criteria_of_other_parts: tuple[str, ...] = ()


def _recorded_parts(repo_dir: str, plan_branch: str) -> list[dict[str, Any]]:
    try:
        rows = [
            row for row in read_merged_rows(os.path.join(repo_dir, _PLANS_LEDGER)) if is_row_of_plan(row, plan_branch)
        ]
        decision = DecompositionDecision.from_plan_row(rows[-1]) if rows else None
    except (OSError, ValueError, InvalidPlanDecisionError):
        return []
    return decision.sub_intents if decision is not None else []


def _position_of(intent: Mapping[str, Any], parts: list[dict[str, Any]]) -> int | None:
    named = [position for position, part in enumerate(parts) if part["slug"] == intent.get("slug")]
    if len(named) > 1:
        named = [position for position in named if parts[position]["description"] == intent.get("description")]
    return named[0] if len(named) == 1 else None


# why: the plan row lies on the branch of every part, so a flow planned before this rule and a resumed one read it too
def split_part_of(repo_dir: str, intent: Mapping[str, Any] | None) -> SplitPart | None:
    plan_branch = bare_branch(str((intent or {}).get("deciding_branch") or ""))
    if intent is None or not plan_branch or not repo_dir:
        return None
    parts = _recorded_parts(repo_dir, plan_branch)
    position = _position_of(intent, parts)
    if position is None:
        return None
    named = tuple((str(part["slug"]), description_without_recorded_owners(part)) for part in parts)
    slug, description = named[position]
    owned = exclusive_owned_criteria(parts, position)
    of_others = criteria_named_by_other_parts(parts, position)
    return SplitPart(plan_branch, slug, description, named[:position], named[position + 1 :], owned, of_others)
