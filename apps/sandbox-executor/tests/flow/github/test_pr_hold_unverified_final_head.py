from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.acceptance_contract import evaluated_record
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.pr_halt import hold_halted_pr, is_flow_approved, on_hold_marker

PR_NUMBER = 51
UNVERIFIED_REPORT = "CI on final head abc1234 is not verified (pending). Not merge-ready."
UNVERIFIED_MARKER = on_hold_marker("final-head-ci-unverified")
_ABSENT = object()


class RecordingGhRun:
    def __init__(self, pr_view_stdout: str) -> None:
        self.pr_view_stdout = pr_view_stdout
        self.argvs: list[list[str]] = []

    def __call__(self, argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        self.argvs.append(list(argv))
        stdout = self.pr_view_stdout if argv[:3] == ["gh", "pr", "view"] else ""
        return subprocess.CompletedProcess(argv, 0, stdout, "")

    def commands(self) -> list[list[str]]:
        return [argv[:3] for argv in self.argvs]

    def comment_bodies(self) -> list[str]:
        return [argv[argv.index("--body") + 1] for argv in self.argvs if argv[:3] == ["gh", "pr", "comment"]]


def _hold_pr(
    context: FlowContext, *, is_draft: bool, comments: list[dict[str, str]] | None = None
) -> tuple[RecordingGhRun, dict[str, Any]]:
    view = {"number": PR_NUMBER, "state": "OPEN", "isDraft": is_draft, "comments": comments or []}
    run = RecordingGhRun(json.dumps(view))
    github = GitHubAdapter(context.target_worktree, run=run, which=lambda _: "/usr/bin/gh")
    return run, hold_halted_pr(context, github=github)


def _calibrate_payload(ci_verdict: Any) -> dict[str, Any]:
    return {} if ci_verdict is _ABSENT else {"ci_verdict": ci_verdict}


def _approved_context(tmp_path: Path, ci_verdict: Any) -> FlowContext:
    return FlowContext(
        target_worktree=str(tmp_path),
        execution_branch="feat/unverified-final-head",
        token_reduce=False,
        stage_results={
            "review": StageResult(
                stage=FlowStage.REVIEW,
                status=StageStatus.APPROVED,
                payload={"pr": {"pr_number": PR_NUMBER}},
            ),
            "calibrate": StageResult(
                stage=FlowStage.CALIBRATE,
                status=StageStatus.SUCCESS,
                payload=_calibrate_payload(ci_verdict),
            ),
        },
    )


def _unverified_verdict() -> dict[str, str]:
    return {"verdict": "unverified", "report": UNVERIFIED_REPORT}


def test_unverified_final_head_keeps_draft_pr_on_hold(tmp_path: Path) -> None:
    run, result = _hold_pr(_approved_context(tmp_path, _unverified_verdict()), is_draft=True)

    assert run.commands() == [["gh", "pr", "view"], ["gh", "pr", "comment"]]
    assert not any("ready" in argv for argv in run.argvs)
    [body] = run.comment_bodies()
    assert "`holon flow` ended before CI passed on the final head." in body
    assert UNVERIFIED_REPORT in body
    assert UNVERIFIED_MARKER in body
    assert result["already_draft"] is True
    assert result["ok"] is True


def test_unverified_final_head_reverts_ready_pr_to_draft(tmp_path: Path) -> None:
    run, result = _hold_pr(_approved_context(tmp_path, _unverified_verdict()), is_draft=False)

    assert ["gh", "pr", "ready", "--undo", str(PR_NUMBER)] in run.argvs
    assert ["gh", "pr", "ready", str(PR_NUMBER)] not in run.argvs
    assert result["marked_draft"] is True


@pytest.mark.parametrize(
    "ci_verdict",
    [
        {"verdict": "green", "report": "CI on final head abc1234 passed."},
        {"verdict": "skipped", "report": "CI on final head abc1234 was skipped."},
        _ABSENT,
    ],
    ids=["green", "skipped", "absent"],
)
def test_verified_or_absent_final_head_reports_the_flow_finished(tmp_path: Path, ci_verdict: Any) -> None:
    run, _ = _hold_pr(_approved_context(tmp_path, ci_verdict), is_draft=True)

    assert ["gh", "pr", "ready", str(PR_NUMBER)] not in run.argvs
    [body] = run.comment_bodies()
    assert "flow finished, do not merge yet" in body


def test_green_final_head_clears_earlier_unverified_hold(tmp_path: Path) -> None:
    earlier_hold = {"body": f"**On Hold (Holon Flow Halted)**\n\n{UNVERIFIED_MARKER}"}
    green = {"verdict": "green", "report": "CI on final head def5678 passed."}

    run, _ = _hold_pr(_approved_context(tmp_path, green), is_draft=True, comments=[earlier_hold])

    assert ["gh", "pr", "ready", str(PR_NUMBER)] not in run.argvs
    [body] = run.comment_bodies()
    assert "flow finished, do not merge yet" in body


def test_halted_flow_on_hold_comment_is_unchanged(tmp_path: Path) -> None:
    context = FlowContext(
        target_worktree=str(tmp_path),
        execution_branch="feat/halted",
        token_reduce=False,
        stage_results={
            "review": StageResult(
                stage=FlowStage.REVIEW,
                status=StageStatus.APPROVED,
                payload={"pr": {"pr_number": PR_NUMBER}},
            ),
            "calibrate": StageResult(
                stage=FlowStage.CALIBRATE,
                status=StageStatus.FAILED,
                error="end-of-flow sync blocked",
                payload=_calibrate_payload(_unverified_verdict()),
            ),
        },
    )

    run, _ = _hold_pr(context, is_draft=True)

    assert run.comment_bodies() == [
        "**On Hold (Holon Flow Halted)**\n\n"
        "This PR was reverted to draft because `holon flow` halted before approval.\n\n"
        "- **Cause:** Stage `calibrate` failed: end-of-flow sync blocked\n\n"
        "<!-- holon-pr-on-hold:calibrate-failed -->"
    ]


ACCEPTANCE_HEAD = "a" * 40
ACCEPTANCE_CRITERIA = ["The loop records the verdict", "A failed check halts the flow"]


def _acceptance_record(head_sha: str = ACCEPTANCE_HEAD, *unmet: str) -> dict[str, Any]:
    verdicts = [
        {"criterion": text, "verdict": "unmet" if text in unmet else "met", "reason": f"diff judged {text[:10]}"}
        for text in ACCEPTANCE_CRITERIA
    ]
    return {"head_sha": head_sha, "criteria": list(ACCEPTANCE_CRITERIA), "verdicts": verdicts}


def _approved_with_issue(
    tmp_path: Path, consensus_extra: dict[str, Any], closing_issue: str | None = "#42"
) -> FlowContext:
    consensus = {"approved": True, "target_commit": ACCEPTANCE_HEAD, **consensus_extra}
    context = FlowContext(
        target_worktree=str(tmp_path),
        execution_branch="feat/acceptance",
        token_reduce=False,
        stage_results={
            "review": StageResult(
                stage=FlowStage.REVIEW,
                status=StageStatus.APPROVED,
                payload={"pr": {"pr_number": PR_NUMBER}, "consensus": consensus},
            ),
            "calibrate": StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SUCCESS),
        },
    )
    context.closing_issue = closing_issue
    return context


@pytest.mark.parametrize(
    "record",
    [
        _acceptance_record(),
        {**_acceptance_record("b" * 40), "covers_head_sha": ACCEPTANCE_HEAD},
        {"head_sha": ACCEPTANCE_HEAD, "criteria": [], "verdicts": []},
    ],
)
def test_an_approved_flow_with_a_covering_acceptance_record_leaves_draft(
    tmp_path: Path, record: dict[str, Any]
) -> None:
    context = _approved_with_issue(tmp_path, {"acceptance_record": record})

    assert is_flow_approved(context) is True
    run, outcome = _hold_pr(context, is_draft=False)
    assert outcome["reason"] == "not_held"
    assert run.comment_bodies() == []
    assert ["gh", "pr", "ready", "--undo", str(PR_NUMBER)] not in run.argvs


@pytest.mark.parametrize(
    "consensus_extra",
    [{}, {"acceptance_record": _acceptance_record("c" * 40)}, {"acceptance_record": {"head_sha": ACCEPTANCE_HEAD}}],
)
def test_an_approved_flow_without_a_covering_record_stays_draft(
    tmp_path: Path, consensus_extra: dict[str, Any]
) -> None:
    context = _approved_with_issue(tmp_path, consensus_extra)

    assert is_flow_approved(context) is False
    run, outcome = _hold_pr(context, is_draft=False)
    assert outcome["ok"] is True
    assert ["gh", "pr", "ready", "--undo", str(PR_NUMBER)] in run.argvs
    [comment] = run.comment_bodies()
    assert f"No acceptance record covers head {ACCEPTANCE_HEAD}." in comment
    assert on_hold_marker("acceptance-unverified") in comment


def test_unmet_acceptance_criteria_keep_the_pr_draft_and_name_every_criterion(tmp_path: Path) -> None:
    record = _acceptance_record(ACCEPTANCE_HEAD, *ACCEPTANCE_CRITERIA)
    context = _approved_with_issue(tmp_path, {"acceptance_record": record})

    assert is_flow_approved(context) is False
    run, _outcome = _hold_pr(context, is_draft=False)
    [comment] = run.comment_bodies()
    assert "2 acceptance criteria unmet" in comment
    assert all(f"{text}: diff judged {text[:10]}" in comment for text in ACCEPTANCE_CRITERIA)
    assert on_hold_marker("acceptance-unmet") in comment


def test_a_criterion_green_ci_decided_as_met_never_holds_the_pr_on_the_raw_unmet_verdict(tmp_path: Path) -> None:
    raw_unmet = _acceptance_record(ACCEPTANCE_HEAD, ACCEPTANCE_CRITERIA[0])
    context = _approved_with_issue(tmp_path, {"acceptance_record": evaluated_record(raw_unmet, ACCEPTANCE_HEAD, ())})

    assert is_flow_approved(context) is True
    run, outcome = _hold_pr(context, is_draft=False)
    assert outcome["reason"] == "not_held"
    assert run.comment_bodies() == []


def test_a_met_verdict_a_gate_rule_refused_keeps_the_pr_draft_and_is_named(tmp_path: Path) -> None:
    refused = (ACCEPTANCE_CRITERIA[1], "met verdict cited no evidence")
    record = evaluated_record(_acceptance_record("b" * 40), ACCEPTANCE_HEAD, [refused])
    context = _approved_with_issue(tmp_path, {"acceptance_record": record})

    assert is_flow_approved(context) is False
    run, _outcome = _hold_pr(context, is_draft=False)
    [comment] = run.comment_bodies()
    assert "1 acceptance criteria unmet" in comment
    assert f"{refused[0]}: {refused[1]}" in comment
    assert ACCEPTANCE_CRITERIA[0] not in comment


@pytest.mark.parametrize("evaluated", [None, "none", ["The loop"], [{"criterion": "The loop"}]])
def test_a_malformed_evaluated_list_never_counts_as_a_covering_record(tmp_path: Path, evaluated: Any) -> None:
    record = {**_acceptance_record(), "evaluated_unmet": evaluated}

    assert is_flow_approved(_approved_with_issue(tmp_path, {"acceptance_record": record})) is False


def test_a_failed_acceptance_check_keeps_the_pr_draft_and_names_the_cause(tmp_path: Path) -> None:
    context = _approved_with_issue(tmp_path, {"acceptance_failure": "the judge wrote no reply"})

    assert is_flow_approved(context) is False
    run, _outcome = _hold_pr(context, is_draft=False)
    [comment] = run.comment_bodies()
    assert "Acceptance check failed: the judge wrote no reply" in comment
    assert on_hold_marker("acceptance-check-failed") in comment


@pytest.mark.parametrize("consensus_extra", [{}, {"status": "merged"}])
def test_a_flow_without_a_linked_issue_or_with_a_merged_pr_keeps_todays_ready_rule(
    tmp_path: Path, consensus_extra: dict[str, Any]
) -> None:
    closing_issue = None if not consensus_extra else "#42"

    assert is_flow_approved(_approved_with_issue(tmp_path, consensus_extra, closing_issue)) is True
