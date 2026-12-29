from __future__ import annotations

import weakref
from collections.abc import Iterable, Sequence
from dataclasses import replace
from typing import Any

from sandbox_executor.acceptance_contract import evaluated_record, normalised_criterion
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.criterion_evidence import AskedIssueState
from sandbox_executor.flow.issue_criteria import is_among_intent_criteria
from sandbox_executor.plan_paths import bare_branch
from sandbox_executor.split_part import SplitPart, split_part_of

JUDGED_AT_ROOT_KEY = "judged_at_root"
SPLIT_PART_KEY = "split_part"

# why: the log of a resumed run already holds the line of the run before, so the lines of a run are counted here
_ROOT_NOTES_OF_LIVE_RUNS: dict[int, set[tuple[str, tuple[str, ...]]]] = {}


def _split_part_reviewed_on(context: FlowContext, base_branch: str | None) -> SplitPart | None:
    part = split_part_of(context.target_worktree, context.intent_data)
    # why: only a pull request into the plan branch that made the split is followed by one that judges every criterion
    return part if part is not None and bare_branch(base_branch or "") == part.plan_branch else None


def part_reviewed_on(context: FlowContext, base_branch: str | None) -> str:
    part = _split_part_reviewed_on(context, base_branch)
    return part.slug if part is not None else ""


def _equal_criteria(card_criteria: Sequence[str], named_criteria: Sequence[str]) -> set[int]:
    wanted = {normalised_criterion(named) for named in named_criteria}
    return {place for place, text in enumerate(card_criteria) if normalised_criterion(text) in wanted}


def _criteria_claimed_by_texts(card_criteria: Sequence[str], named_criteria: Sequence[str]) -> set[int]:
    claimed: set[int] = set()
    # why: no named text claims nothing, although the partial matching answers yes for an empty list
    for named in named_criteria:
        claimed |= _equal_criteria(card_criteria, (named,)) or {
            place for place, text in enumerate(card_criteria) if is_among_intent_criteria(text, (named,))
        }
    return claimed


def _claimed_criteria(card_criteria: Sequence[str], part: SplitPart) -> set[int]:
    claimed_by_others = _criteria_claimed_by_texts(card_criteria, part.criteria_of_other_parts)
    # why: a text whose own criterion left the card must not take the one that a text of another part claims
    claimed_alone = _criteria_claimed_by_texts(card_criteria, part.owned_criteria) - claimed_by_others
    return _equal_criteria(card_criteria, part.owned_criteria) | claimed_alone


def _log_judged_at_root_once(context: FlowContext, part_slug: str, judged_at_root: tuple[str, ...]) -> None:
    if not judged_at_root:
        return
    run = id(context)
    if run not in _ROOT_NOTES_OF_LIVE_RUNS:
        _ROOT_NOTES_OF_LIVE_RUNS[run] = set()
        weakref.finalize(context, _ROOT_NOTES_OF_LIVE_RUNS.pop, run, None)
    note = (part_slug, judged_at_root)
    if note in _ROOT_NOTES_OF_LIVE_RUNS[run]:
        return
    _ROOT_NOTES_OF_LIVE_RUNS[run].add(note)
    noun = "criterion" if len(judged_at_root) == 1 else "criteria"
    context.log(
        f"[Review Loop] Acceptance check: {len(judged_at_root)} {noun} of the card not owned by part '{part_slug}', "
        f"judged at the root: {'; '.join(judged_at_root)}"
    )


def asked_on(context: FlowContext, issue_state: AskedIssueState, base_branch: str | None) -> AskedIssueState:
    part = _split_part_reviewed_on(context, base_branch)
    if part is None:
        return issue_state
    claimed = _claimed_criteria(issue_state.criteria, part)
    owned_boxes = tuple(box for place, box in enumerate(issue_state.boxes) if place in claimed)
    judged_at_root = tuple(text for place, text in enumerate(issue_state.criteria) if place not in claimed)
    if owned_boxes:
        # why: a part that is asked nothing keeps the one line of a plan without owners, the note that names them
        _log_judged_at_root_once(context, part.slug, judged_at_root)
    return replace(issue_state, boxes=owned_boxes, split_part=part.slug, judged_at_root=judged_at_root)


def evaluated_asked_record(
    record: dict[str, Any], issue_state: AskedIssueState, head_sha: str, unmet: Iterable[tuple[str, str]]
) -> dict[str, Any]:
    evaluated = evaluated_record(record, head_sha, unmet)
    if not issue_state.split_part:
        # why: a record reused for a pull request that left the plan branch judged everything, so it is no part's record
        return {key: value for key, value in evaluated.items() if key not in (SPLIT_PART_KEY, JUDGED_AT_ROOT_KEY)}
    return {**evaluated, SPLIT_PART_KEY: issue_state.split_part, JUDGED_AT_ROOT_KEY: list(issue_state.judged_at_root)}


def met_note(record: dict[str, Any] | None, head_sha: str | None) -> str:
    part = (record or {}).get(SPLIT_PART_KEY)
    if record is None or not part:
        return f"[Review Loop] Acceptance check: every asked criterion is met at {head_sha}."
    if record.get("criteria"):
        return f"[Review Loop] Acceptance check: every criterion owned by part '{part}' is met at {head_sha}."
    left = record[JUDGED_AT_ROOT_KEY]
    return (
        f"[Review Loop] Acceptance check: no criterion of the card is asked of part '{part}' at {head_sha}; "
        f"{len(left)} judged at the root: {'; '.join(left)}"
    )
