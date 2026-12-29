from __future__ import annotations

import json
from typing import Any

import pytest
from sandbox_executor.execution_notes_format import own_execution_notes_for_branch
from sandbox_executor.flow.review.approval_gates import APPROVED_REVIEWERS

from tests.cli.test_flow_resumed_review_cli import LEFT_OPEN, ResumedReview, flow, review
from tests.flow.helpers import DEFERRED_EXECUTION_BRANCH, _git
from tests.flow.review.test_acceptance_gate import VERDICT_DESCRIPTION_LINES

__all__ = ["flow", "review"]

CRITERIA = ["The handler returns the greeting", "The unit tests pass on the flow branch"]
NOTES_REL = own_execution_notes_for_branch(DEFERRED_EXECUTION_BRANCH) or ""
TICKED = "- [x] the greeting is returned"


def notes_with(*prose: str, box: str = TICKED) -> str:
    lines = ["# Execution Record", "", "## Steps Executed", "", *prose, "", "## Acceptance Criteria", "", box, ""]
    return "\n".join(lines)


def commit_notes(review: ResumedReview, notes: str) -> None:
    host = review.flow.host
    path = host / NOTES_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(notes, encoding="utf-8")
    _git(host, "add", NOTES_REL)
    _git(host, "commit", "-q", "-m", "docs: record the execution notes")
    _git(host, "push", "-q", "origin", "HEAD")


def ask_for_criteria(review: ResumedReview) -> None:
    checkpoint = review.flow.repo.checkpoint
    saved = json.loads(checkpoint.read_text(encoding="utf-8"))
    saved["context"]["intent_data"]["acceptance_criteria"] = CRITERIA
    checkpoint.write_text(json.dumps(saved), encoding="utf-8")


def saved_review_state(review: ResumedReview) -> dict[str, Any]:
    return json.loads(review.flow.repo.checkpoint.read_bytes())["context"]["review_state"]


@pytest.mark.parametrize("prose", [pytest.param(VERDICT_DESCRIPTION_LINES, id="verdict-descriptions")])
def test_words_in_the_notes_leave_an_approval_that_the_next_round_reuses(
    review: ResumedReview, prose: tuple[str, ...]
) -> None:
    ask_for_criteria(review)
    commit_notes(review, notes_with(*prose))

    assert review.run(LEFT_OPEN, objecting=False) == "approved"
    assert review.agents.reviews == 1
    state = saved_review_state(review)
    assert state["gates"]["diff"]["approved"] is True
    assert len(state[APPROVED_REVIEWERS]) == 3

    assert review.run(LEFT_OPEN, objecting=False) == "approved"
    assert review.agents.reviews == 0
    assert review.logged("DiffGate holds")
    assert review.logged("skipping ensemble dispatch")
