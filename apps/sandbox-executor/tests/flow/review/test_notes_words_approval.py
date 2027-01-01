from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.execution_notes_format import own_execution_notes_for_branch
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.acceptance_gate import acceptance_gate_blockers
from sandbox_executor.flow.review.approval_gates import (
    APPROVED_REVIEWERS,
    GREEN,
    RED,
    diff_gate_of,
    pipeline_gate_of,
    reusable_approved_reviewers,
)
from sandbox_executor.flow.review.recorded_test_blockers import recorded_test_run
from sandbox_executor.plan_ev_calibration import EXECUTIONS_LEDGER_REL

from tests.cli.test_flow_resumed_review_cli import LEFT_OPEN, ResumedReview, flow, review
from tests.flow.helpers import DEFERRED_EXECUTION_BRANCH, _append_jsonl, _git
from tests.flow.review.test_acceptance_check import (
    CRITERIA,
    LoopSetup,
    RecordingResolver,
    ScriptedCheck,
    run_loop,
    verdicts_reply,
)
from tests.flow.review.test_acceptance_gate import (
    EARLIER_RUN_COUNT_LINES,
    RULE_AND_REASON_LINES,
    VERDICT_DESCRIPTION_LINES,
)
from tests.flow.review.test_approval_gates import (
    GATE_PREFIX,
    GREEN_COUNTS,
    HEAD,
    NO_EVIDENCE,
    RED_COUNTS,
    RED_STAGE_3_ROW,
    _gate_blockers,
    _record_gates,
    _status,
    _three_clean,
    asked_context,
    run_facts,
)
from tests.review_loop_stubs import EXEC_TARGET

__all__ = ["flow", "review"]

NOTES_REL = own_execution_notes_for_branch(DEFERRED_EXECUTION_BRANCH) or ""
TICKED = "- [x] the greeting is returned"
OPEN = "- [ ] the greeting is returned"
OPEN_BOX_LINE = 9
OPEN_BOX_BLOCKER = f"{NOTES_REL}:{OPEN_BOX_LINE}: unchecked acceptance checklist item: the greeting is returned"
BEFORE_CHANGE_FAILURE_LINES = (
    (
        "Red before green (fourth acceptance criterion): "
        "before the guard existed the eight cases failed because the resume"
    ),
    (
        "**Fourth criterion: the tamper cases failed before the change.** "
        "Before the guard existed the eight tamper cases of the"
    ),
)


def notes_with(*prose: str, box: str = TICKED) -> str:
    lines = ["# Execution Record", "", "## Steps Executed", "", *prose, "", "## Acceptance Criteria", "", box, ""]
    return "\n".join(lines)


def write_notes(root: Path, notes: str, notes_rel: str = NOTES_REL) -> None:
    path = root / notes_rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(notes, encoding="utf-8")


def commit_notes(review: ResumedReview, notes: str) -> None:
    host = review.flow.host
    write_notes(host, notes)
    _git(host, "add", NOTES_REL)
    _git(host, "commit", "-q", "-m", "docs: record the execution notes")
    _git(host, "push", "-q", "origin", "HEAD")


def ask_for_criteria(review: ResumedReview) -> None:
    checkpoint = review.flow.repo.checkpoint
    saved = json.loads(checkpoint.read_text(encoding="utf-8"))
    saved["context"]["intent_data"]["acceptance_criteria"] = list(CRITERIA)
    checkpoint.write_text(json.dumps(saved), encoding="utf-8")


def saved_review_state(review: ResumedReview) -> dict[str, Any]:
    saved = json.loads(review.flow.repo.checkpoint.read_bytes())
    return saved["context"]["review_state"]


@pytest.mark.parametrize(
    "prose",
    [
        pytest.param(VERDICT_DESCRIPTION_LINES, id="verdict-descriptions"),
        pytest.param(EARLIER_RUN_COUNT_LINES, id="counts-of-earlier-runs"),
        pytest.param(RULE_AND_REASON_LINES, id="a-rule-and-a-reason"),
        pytest.param(BEFORE_CHANGE_FAILURE_LINES, id="before-change-failure-prose"),
    ],
)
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


def test_an_open_box_keeps_the_approval_from_being_saved_and_the_log_names_its_line(review: ResumedReview) -> None:
    ask_for_criteria(review)
    commit_notes(review, notes_with(RULE_AND_REASON_LINES[0], box=OPEN))

    review.run(LEFT_OPEN, objecting=False)

    state = saved_review_state(review)
    assert state["gates"]["diff"]["approved"] is False
    assert APPROVED_REVIEWERS not in state
    assert review.logged(f"{GATE_PREFIX}{OPEN_BOX_BLOCKER}")


@pytest.mark.parametrize("unmet", [(), CRITERIA[1:2]], ids=["met", "unmet"])
def test_the_verdict_of_the_acceptance_check_decides_and_the_same_words_in_the_notes_do_not(
    tmp_path: Path, unmet: tuple[str, ...]
) -> None:
    write_notes(tmp_path, notes_with(*VERDICT_DESCRIPTION_LINES), own_execution_notes_for_branch(EXEC_TARGET) or "")
    resolver = RecordingResolver()
    asked = {"acceptance_criteria": list(CRITERIA)}

    result, ctx = run_loop(
        tmp_path, ScriptedCheck(verdicts_reply(*unmet)), LoopSetup(resolver=resolver), intent_data=asked
    )

    handed_over = [finding.summary for finding in resolver.findings[0]] if resolver.findings else []
    assert result["consensus"]["approved"] is not bool(unmet)
    assert handed_over == [f"Acceptance criterion unmet: {criterion}" for criterion in unmet]
    assert _gate_blockers(ctx) == []


@pytest.mark.parametrize(
    ("prose", "counts", "blockers"),
    [
        pytest.param("before the fix 2 failed", GREEN_COUNTS, [], id="failures-in-the-notes-green-run"),
        pytest.param(
            "all passed",
            RED_COUNTS,
            [f"{EXECUTIONS_LEDGER_REL}:1: recorded test run of {HEAD[:9]} failed (stage_3)"],
            id="all-passed-in-the-notes-red-run",
        ),
    ],
)
def test_the_recorded_run_decides_against_what_the_notes_say(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prose: str, counts: dict[str, Any], blockers: list[str]
) -> None:
    ctx = asked_context(tmp_path)
    write_notes(tmp_path, notes_with(prose))
    _append_jsonl(tmp_path / EXECUTIONS_LEDGER_REL, {**RED_STAGE_3_ROW, **counts})

    _record_gates(ctx, _three_clean(), **run_facts(ctx, monkeypatch, counts))

    assert _gate_blockers(ctx) == blockers
    assert diff_gate_of(ctx).approved is not bool(blockers)
    assert (APPROVED_REVIEWERS in ctx.review_state) is not bool(blockers)


@pytest.mark.parametrize(("ci_passed", "pipeline"), [(True, GREEN), (False, RED)])
def test_without_a_recorded_result_the_ci_rule_decides_and_the_notes_claim_no_pass(
    tmp_path: Path, ci_passed: bool, pipeline: str
) -> None:
    ctx = asked_context(tmp_path)
    write_notes(tmp_path, notes_with("all passed"))
    facts = _status(ci_passed, **NO_EVIDENCE)

    _record_gates(ctx, _three_clean(), **facts)

    assert recorded_test_run(HEAD, **facts).state == "unmeasured"
    assert pipeline_gate_of(ctx).state == pipeline
    assert diff_gate_of(ctx).approved is True
    assert not any("passed" in line or "test run" in line for line in ctx.logs)


def test_every_blocker_line_names_an_existing_file_and_the_line_that_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = asked_context(tmp_path)
    write_notes(tmp_path, notes_with("all passed", box=OPEN))
    _append_jsonl(tmp_path / EXECUTIONS_LEDGER_REL, {"execution_id": "E-9-c-d"})
    _append_jsonl(tmp_path / EXECUTIONS_LEDGER_REL, RED_STAGE_3_ROW)

    _record_gates(ctx, _three_clean(), **run_facts(ctx, monkeypatch, RED_COUNTS))

    named_lines = []
    for blocker in _gate_blockers(ctx):
        rel, number, _reason = blocker.split(":", 2)
        named_lines.append((tmp_path / rel).read_text(encoding="utf-8").splitlines()[int(number) - 1])
    assert named_lines == [OPEN, json.dumps(RED_STAGE_3_ROW)]


def test_a_checkpoint_and_notes_from_before_the_change_keep_their_saved_approval(review: ResumedReview) -> None:
    ask_for_criteria(review)
    commit_notes(review, notes_with(*EARLIER_RUN_COUNT_LINES))
    assert review.run(LEFT_OPEN, objecting=False) == "approved"
    saved = json.loads(review.flow.repo.checkpoint.read_bytes())["context"]
    older_keys = ("gates", APPROVED_REVIEWERS)
    saved["review_state"] = {key: saved["review_state"][key] for key in older_keys}

    context = FlowContext.from_dict(saved)
    head = saved["review_state"]["gates"]["diff"]["reviewed_head"]

    assert set(saved["review_state"]["gates"]) == {"diff", "pipeline"}
    assert len(reusable_approved_reviewers(context, str(review.flow.host), head, 3) or []) == 3
    assert acceptance_gate_blockers(context, str(review.flow.host)) == ()
