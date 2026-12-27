from __future__ import annotations

import json
import subprocess
from functools import partial
from typing import Any

import pytest
from sandbox_executor.acceptance_contract import (
    ACCEPTANCE_RECORD_KEY,
    MET,
    UNMET,
    CriterionVerdict,
    acceptance_record,
    evaluated_record,
)
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.pr_halt import hold_halted_pr, on_hold_marker
from sandbox_executor.flow.github.pr_halt_classify import HaltClassification, HaltRootCause, classify_halt_cause
from sandbox_executor.flow.github.pr_hold_clear import hold_cleared_marker

PR_NUMBER = 42
gh_adapter = partial(GitHubAdapter, "/repo", which=lambda _: "/usr/bin/gh")


class RecordingRun:
    def __init__(self, *results: Any) -> None:
        self.results = list(results)
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        returncode, stdout, stderr = self.results.pop(0) if self.results else (0, "", "")
        return subprocess.CompletedProcess(argv, returncode, stdout, stderr)


def _pr_view_json(
    number: int = PR_NUMBER, *, is_draft: bool = False, comments: list[dict[str, str]] | None = None
) -> str:
    return json.dumps(
        {"number": number, "state": "OPEN", "isDraft": is_draft, "comments": comments if comments is not None else []}
    )


def _context(stage_results: dict[str, StageResult] | None = None) -> FlowContext:
    return FlowContext(
        target_worktree="/repo",
        execution_branch="feat/halted",
        token_reduce=False,
        stage_results=dict(stage_results or {}),
    )


def _failed_execute(error: str) -> dict[str, StageResult]:
    return {"execute": StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED, error=error)}


@pytest.mark.parametrize(
    ("error", "expected_label"),
    [
        ("capacity cancel with no step run", "pre-step capacity cancel"),
        ("stage cancelled by noise_cancelled routing", "cancelled-run noise class"),
        ("stage failed via noise_infra routing", "runner-failure noise class"),
        ("runner died: out of memory", "runner out of memory"),
        ("runner OOM killed the job", "runner OOM"),
        ("process killed by signal 9 (exit 137)", "runner exit 137"),
        ("step timed out after 3600s", "transient runner timeout"),
        ("runner connection reset by peer", "runner connection reset"),
    ],
    ids=["capacity", "noise-cancelled", "noise-infra", "oom-text", "oom-token", "exit-137", "timeout", "conn-reset"],
)
def test_classify_halt_cause_marks_resourcing_errors_auto_continuable(error: str, expected_label: str) -> None:
    context = _context(_failed_execute(error))

    classification = classify_halt_cause(context, "execute-failed", f"Stage `execute` failed: {error}")

    assert classification.root_cause is HaltRootCause.RESOURCING
    assert (classification.auto_continuable, classification.revert_to_draft) == (True, False)
    assert expected_label in classification.reason


def test_classify_halt_cause_marks_pending_ci_verdict_as_resourcing() -> None:
    context = _context(
        {
            "review": StageResult(
                stage=FlowStage.REVIEW,
                status=StageStatus.HALTED_FOR_HUMAN,
                error="consensus could not settle",
                payload={
                    "ci_verdict": {"verdict": "PENDING_CI", "report": "CI outcome pending on the final head"},
                    "pr": {"pr_number": PR_NUMBER},
                },
            )
        }
    )

    classification = classify_halt_cause(context, "review-halted_for_human", "Stage `review` did not approve")

    assert classification.root_cause is HaltRootCause.RESOURCING
    assert classification.auto_continuable is True and classification.revert_to_draft is False


def test_classify_halt_cause_marks_expired_pending_ci_wait_as_resourcing() -> None:
    context = _context(
        {
            "calibrate": StageResult(
                stage=FlowStage.CALIBRATE,
                status=StageStatus.FAILED,
                error="final head CI did not finish",
                payload={
                    "ci_verdict": {
                        "verdict": "unverified",
                        "report": "CI checks were still pending when the wait budget ran out: lint, test",
                    }
                },
            )
        }
    )

    classification = classify_halt_cause(context, "calibrate-failed", "final head CI did not finish")

    assert classification.root_cause is HaltRootCause.RESOURCING
    assert "wait budget expired" in classification.reason


@pytest.mark.parametrize(
    ("error", "expected_label"),
    [
        ("touch_set_violation: files beyond the plan", "touch set violation"),
        ("changed files outside the plan's touch set: src/app.py", "touch set"),
        ("intent scope violation detected", "intent scope violation"),
        ("review blocked on the design of the retry loop", "design or approach block"),
        ("consensus rejected the chosen approach", "design or approach block"),
    ],
    ids=["touch-set-violation", "touch-set", "scope", "design", "approach"],
)
def test_classify_halt_cause_marks_scope_and_design_blocks(error: str, expected_label: str) -> None:
    context = _context(_failed_execute(error))

    classification = classify_halt_cause(context, "execute-failed", f"Stage `execute` failed: {error}")

    assert classification.root_cause is HaltRootCause.DESIGN_OR_SCOPE
    assert (classification.auto_continuable, classification.revert_to_draft) == (False, True)
    assert expected_label in classification.reason


def test_classify_halt_cause_ignores_loose_timeout_token_in_review_prose() -> None:
    context = _context(
        {
            "review": StageResult(
                stage=FlowStage.REVIEW,
                status=StageStatus.HALTED_FOR_HUMAN,
                error="consensus blocked: the retry step timed out waiting for the linter, and the approach never ran",
            )
        }
    )

    classification = classify_halt_cause(context, "review-halted_for_human", "Stage `review` did not approve")

    assert classification.root_cause is HaltRootCause.DESIGN_OR_SCOPE
    assert (classification.auto_continuable, classification.revert_to_draft) == (False, True)


def test_classify_halt_cause_defaults_to_code_defect_when_review_prose_quotes_infra_tokens() -> None:
    context = _context(
        {
            "review": StageResult(
                stage=FlowStage.REVIEW,
                status=StageStatus.HALTED_FOR_HUMAN,
                error="consensus blocked: the retry step timed out and the runner reported exit 137",
            )
        }
    )

    classification = classify_halt_cause(context, "review-halted_for_human", "Stage `review` did not approve")

    assert classification.root_cause is HaltRootCause.CODE_DEFECT
    assert (classification.auto_continuable, classification.revert_to_draft) == (False, True)


def test_hold_halted_pr_reverts_to_draft_when_review_halt_quotes_timeout() -> None:
    run = RecordingRun((0, _pr_view_json(is_draft=False), ""), (0, "", ""), (0, "", ""))
    context = _context(
        {
            "review": StageResult(
                stage=FlowStage.REVIEW,
                status=StageStatus.HALTED_FOR_HUMAN,
                error="consensus blocked: the retry step timed out waiting for the linter",
            )
        }
    )

    outcome = hold_halted_pr(context, github=gh_adapter(run=run))

    assert outcome["ok"] is True and outcome["skipped"] is False
    assert outcome["marked_draft"] is True and outcome["commented"] is True
    assert outcome["root_cause"] == "code_defect"
    assert run.calls[1] == ["gh", "pr", "ready", "--undo", str(PR_NUMBER)]
    assert on_hold_marker("review-halted_for_human") in run.calls[2][5]


@pytest.mark.parametrize("error", ["unit tests failed", "consensus blocked", "end-of-flow sync blocked", "boom"])
def test_classify_halt_cause_defaults_to_code_defect(error: str) -> None:
    context = _context(_failed_execute(error))

    classification = classify_halt_cause(context, "execute-failed", f"Stage `execute` failed: {error}")

    assert classification == HaltClassification(HaltRootCause.CODE_DEFECT, False, True, classification.reason)
    assert classification.root_cause is HaltRootCause.CODE_DEFECT


@pytest.mark.parametrize(
    "error",
    [
        "capacity cancel with no step run",
        "runner died: out of memory",
        "step timed out after 3600s",
    ],
    ids=["capacity", "oom", "timeout"],
)
def test_hold_halted_pr_skips_draft_revert_on_resourcing_exit(error: str) -> None:
    run = RecordingRun()
    context = _context(_failed_execute(error))

    outcome = hold_halted_pr(context, github=gh_adapter(run=run))

    assert outcome == {
        "target": "feat/halted",
        "ok": True,
        "skipped": True,
        "reason": "resourcing_auto_continue",
        "root_cause": "resourcing",
        "auto_continuable": True,
        "cause_key": "execute-failed",
    }
    assert run.calls == []


def test_hold_halted_pr_skips_draft_revert_on_pending_ci_halt() -> None:
    run = RecordingRun()
    context = _context(
        {
            "review": StageResult(
                stage=FlowStage.REVIEW,
                status=StageStatus.HALTED_FOR_HUMAN,
                error="consensus could not settle",
                payload={
                    "ci_verdict": {"verdict": "PENDING_CI", "report": "CI outcome pending on the final head"},
                    "pr": {"pr_number": PR_NUMBER},
                },
            )
        }
    )

    outcome = hold_halted_pr(context, github=gh_adapter(run=run))

    assert outcome["reason"] == "resourcing_auto_continue"
    assert outcome["root_cause"] == "resourcing" and outcome["auto_continuable"] is True
    assert outcome["cause_key"] == "review-halted_for_human"
    assert run.calls == []


def test_hold_halted_pr_skips_draft_revert_on_unverified_pending_final_head() -> None:
    run = RecordingRun()
    context = _context(
        {
            "review": StageResult(
                stage=FlowStage.REVIEW,
                status=StageStatus.APPROVED,
                payload={"pr": {"pr_number": PR_NUMBER}},
            ),
            "calibrate": StageResult(
                stage=FlowStage.CALIBRATE,
                status=StageStatus.FAILED,
                error="final head CI did not finish",
                payload={
                    "ci_verdict": {
                        "verdict": "unverified",
                        "report": "CI checks were still pending when the wait budget ran out.",
                    }
                },
            ),
        }
    )

    outcome = hold_halted_pr(context, github=gh_adapter(run=run))

    assert outcome == {
        "target": str(PR_NUMBER),
        "ok": True,
        "skipped": True,
        "reason": "resourcing_auto_continue",
        "root_cause": "resourcing",
        "auto_continuable": True,
        "cause_key": "calibrate-failed",
    }
    assert run.calls == []


@pytest.mark.parametrize(
    ("error", "expected_root_cause"),
    [
        ("touch_set_violation beyond the plan", "design_or_scope"),
        ("review blocked on the design of the loop", "design_or_scope"),
        ("unit tests failed", "code_defect"),
        ("consensus blocked", "code_defect"),
    ],
    ids=["touch-set", "design", "code", "review"],
)
def test_hold_halted_pr_reverts_to_draft_on_non_resourcing_halt(error: str, expected_root_cause: str) -> None:
    run = RecordingRun((0, _pr_view_json(is_draft=False), ""), (0, "", ""), (0, "", ""))
    context = _context(_failed_execute(error))

    outcome = hold_halted_pr(context, github=gh_adapter(run=run))

    assert outcome["ok"] is True and outcome["skipped"] is False
    assert outcome["marked_draft"] is True and outcome["commented"] is True
    assert outcome["root_cause"] == expected_root_cause
    assert run.calls[1] == ["gh", "pr", "ready", "--undo", str(PR_NUMBER)]
    assert on_hold_marker("execute-failed") in run.calls[2][5]


def test_hold_halted_pr_approved_resume_clears_hold_via_clear_held_pr() -> None:
    comments = [{"body": f"held earlier\n{on_hold_marker('execute-failed')}"}]
    run = RecordingRun((0, _pr_view_json(is_draft=True, comments=comments), ""), (0, "", ""), (0, "", ""))
    context = _context(
        {
            "review": StageResult(
                stage=FlowStage.REVIEW,
                status=StageStatus.APPROVED,
                payload={"pr": {"pr_number": PR_NUMBER}},
            ),
            "calibrate": StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SUCCESS),
        }
    )

    outcome = hold_halted_pr(context, github=gh_adapter(run=run))

    assert outcome["ok"] is True and outcome["marked_ready"] is True and outcome["commented"] is True
    assert run.calls[1] == ["gh", "pr", "ready", str(PR_NUMBER)]
    assert "Hold Cleared — Ready for Merge" in run.calls[2][5]
    assert hold_cleared_marker(1) in run.calls[2][5]


def test_hold_halted_pr_preserves_unmet_criteria_on_non_approval_halt_and_long_description() -> None:
    unmet_one = "Handle still pending, pending_ci and ci budget cleanly"
    unmet_two = "Keep every unmet criterion visible when truncated"
    record = acceptance_record(
        "deadbeef",
        [unmet_one, unmet_two],
        [CriterionVerdict(unmet_one, UNMET, "missing retry"), CriterionVerdict(unmet_two, UNMET, "cut off")],
    )
    long_error = "reviewer objected: " + ("x" * 4500)
    run = RecordingRun((0, _pr_view_json(is_draft=False), ""), (0, "", ""), (0, "", ""))
    context = _context(
        {
            "review": StageResult(
                stage=FlowStage.REVIEW,
                status=StageStatus.HALTED_FOR_HUMAN,
                error=long_error,
                payload={
                    "pr": {"pr_number": PR_NUMBER},
                    "consensus": {"approved": False, "target_commit": "newhead", ACCEPTANCE_RECORD_KEY: record},
                },
            )
        }
    )

    outcome = hold_halted_pr(context, github=gh_adapter(run=run))

    assert outcome["ok"] is True and outcome["marked_draft"] is True and outcome["commented"] is True
    assert outcome["root_cause"] == HaltRootCause.CODE_DEFECT.value
    comment_body = run.calls[2][5]
    assert f"- {unmet_one}: missing retry" in comment_body
    assert f"- {unmet_two}: cut off" in comment_body
    assert len(comment_body) <= 4100


def test_hold_comment_names_every_rule_only_unmet_criterion_after_a_resolver_error_at_the_cap() -> None:
    criteria = [f"Add `src/missing_{number}.py` with parser {number}" for number in range(40)]
    judged_met = [CriterionVerdict(text, MET, "the diff adds it", ("src/app.py",)) for text in criteria]
    refused = [(text, f"named file not in the diff: src/missing_{number}.py") for number, text in enumerate(criteria)]
    record = evaluated_record(acceptance_record("deadbeef", criteria, judged_met), "deadbeef", refused)
    run = RecordingRun((0, _pr_view_json(is_draft=False), ""), (0, "", ""), (0, "", ""))
    context = _context(
        {
            "review": StageResult(
                stage=FlowStage.REVIEW,
                status=StageStatus.HALTED_FOR_HUMAN,
                error="resolver failed: exited with code 1 at the iteration cap",
                payload={
                    "pr": {"pr_number": PR_NUMBER},
                    "consensus": {"approved": False, "target_commit": "newhead", ACCEPTANCE_RECORD_KEY: record},
                },
            )
        }
    )

    outcome = hold_halted_pr(context, github=gh_adapter(run=run))

    assert outcome["marked_draft"] is True and outcome["commented"] is True
    assert all(f"  - {text}: {reason}\n" in run.calls[2][5] for text, reason in refused)


@pytest.mark.parametrize("phrase", ["still pending", "pending_ci", "ci budget"])
def test_unmet_criterion_prose_never_changes_halt_kind_to_resourcing(phrase: str) -> None:
    criterion = f"Ensure checks marked {phrase} are reported accurately"
    record = acceptance_record("abc1234", [criterion], [CriterionVerdict(criterion, UNMET, f"failed on {phrase}")])
    context = _context(
        {
            "review": StageResult(
                stage=FlowStage.REVIEW,
                status=StageStatus.HALTED_FOR_HUMAN,
                error=f"Acceptance criterion unmet: {criterion}: failed on {phrase}",
                payload={
                    "pr": {"pr_number": PR_NUMBER},
                    "consensus": {"approved": False, "target_commit": "abc1234", ACCEPTANCE_RECORD_KEY: record},
                },
            )
        }
    )

    classification = classify_halt_cause(
        context, "review-halted_for_human", f"Stage `review` did not approve: {criterion}"
    )
    assert classification.root_cause is HaltRootCause.CODE_DEFECT
    assert classification.revert_to_draft is True and classification.auto_continuable is False
