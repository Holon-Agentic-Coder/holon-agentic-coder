from __future__ import annotations

from typing import Any

from sandbox_executor.flow.recut_guard import _recut_refusal

PRIOR_INTENT: dict[str, Any] = {"branch": "I-100-old", "intent_id": "I-100-old", "work_item": 815}
FAILED_EXECUTION: dict[str, Any] = {
    "entry_type": "summary",
    "execution_id": "E-100",
    "plan_branch": "I-100-old/P-100/_",
    "status": "failed",
}
SUCCESSFUL_EXECUTION: dict[str, Any] = {**FAILED_EXECUTION, "status": "success", "exit_code": 0}
CANDIDATE: dict[str, Any] = {"work_item": 815, "branch": "I-200-new"}


def test_a_fresh_intent_without_a_prior_intent_for_the_work_item_is_accepted() -> None:
    assert _recut_refusal(CANDIDATE, [], []) is None


def test_an_intent_without_a_work_item_never_trips_the_guard() -> None:
    assert _recut_refusal({"branch": "I-200-new"}, [PRIOR_INTENT], [FAILED_EXECUTION]) is None


def test_a_prior_intent_whole_flow_finished_is_not_unfinished() -> None:
    assert _recut_refusal(CANDIDATE, [PRIOR_INTENT], [SUCCESSFUL_EXECUTION]) is None


def test_an_unfinished_prior_intent_is_refused_naming_the_superseded_intent() -> None:
    refusal = _recut_refusal(CANDIDATE, [PRIOR_INTENT], [FAILED_EXECUTION])
    assert refusal is not None
    assert "I-100-old" in refusal and "815" in refusal and "recut" in refusal


def test_a_prior_intent_without_any_execution_row_counts_as_unfinished() -> None:
    refusal = _recut_refusal(CANDIDATE, [PRIOR_INTENT], [])
    assert refusal is not None and "I-100-old" in refusal


def test_a_valid_recut_accepts_the_fresh_intent() -> None:
    payload = {**CANDIDATE, "recut": {"supersedes_intent": "I-100-old", "reason": "the earlier intent was wrong"}}
    assert _recut_refusal(payload, [PRIOR_INTENT], [FAILED_EXECUTION]) is None


def test_a_recut_with_an_empty_reason_is_still_refused() -> None:
    payload = {**CANDIDATE, "recut": {"supersedes_intent": "I-100-old", "reason": "   "}}
    refusal = _recut_refusal(payload, [PRIOR_INTENT], [FAILED_EXECUTION])
    assert refusal is not None and "I-100-old" in refusal


def test_a_recut_naming_a_different_intent_is_still_refused() -> None:
    payload = {**CANDIDATE, "recut": {"supersedes_intent": "I-999-other", "reason": "the earlier intent was wrong"}}
    refusal = _recut_refusal(payload, [PRIOR_INTENT], [FAILED_EXECUTION])
    assert refusal is not None and "I-100-old" in refusal


def test_a_recut_matching_the_prior_branch_is_accepted() -> None:
    payload = {**CANDIDATE, "recut": {"supersedes_intent": "I-100-old", "reason": "the earlier intent was wrong"}}
    branch_only = {"branch": "I-100-old", "work_item": 815}
    assert _recut_refusal(payload, [branch_only], [FAILED_EXECUTION]) is None


def test_a_resume_re_dispatching_its_own_intent_row_is_not_unfinished() -> None:
    own_row = {**CANDIDATE, "work_item": 815}
    assert _recut_refusal(CANDIDATE, [own_row], [FAILED_EXECUTION]) is None


def test_a_finished_prior_intent_does_not_block_even_with_a_failed_earlier_execution() -> None:
    executions = [FAILED_EXECUTION, {**SUCCESSFUL_EXECUTION, "execution_id": "E-101"}]
    assert _recut_refusal(CANDIDATE, [PRIOR_INTENT], executions) is None
