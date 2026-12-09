from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.pr_halt import hold_halted_pr, on_hold_marker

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


def _recording_run(*, is_draft: bool, comments: list[dict[str, str]] | None = None) -> RecordingGhRun:
    view = {"number": PR_NUMBER, "state": "OPEN", "isDraft": is_draft, "comments": comments or []}
    return RecordingGhRun(json.dumps(view))


def _adapter(tmp_path: Path, run: RecordingGhRun) -> GitHubAdapter:
    return GitHubAdapter(str(tmp_path), run=run, which=lambda _: "/usr/bin/gh")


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
    run = _recording_run(is_draft=True)

    result = hold_halted_pr(_approved_context(tmp_path, _unverified_verdict()), github=_adapter(tmp_path, run))

    assert run.commands() == [["gh", "pr", "view"], ["gh", "pr", "comment"]]
    assert not any("ready" in argv for argv in run.argvs)
    [body] = run.comment_bodies()
    assert "`holon flow` ended before CI passed on the final head." in body
    assert UNVERIFIED_REPORT in body
    assert UNVERIFIED_MARKER in body
    assert result["already_draft"] is True
    assert result["ok"] is True


def test_unverified_final_head_reverts_ready_pr_to_draft(tmp_path: Path) -> None:
    run = _recording_run(is_draft=False)

    result = hold_halted_pr(_approved_context(tmp_path, _unverified_verdict()), github=_adapter(tmp_path, run))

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
def test_verified_or_absent_final_head_marks_draft_ready(tmp_path: Path, ci_verdict: Any) -> None:
    run = _recording_run(is_draft=True)

    hold_halted_pr(_approved_context(tmp_path, ci_verdict), github=_adapter(tmp_path, run))

    assert ["gh", "pr", "ready", str(PR_NUMBER)] in run.argvs
    [body] = run.comment_bodies()
    assert "Hold Cleared — Ready for Merge" in body


def test_green_final_head_clears_earlier_unverified_hold(tmp_path: Path) -> None:
    earlier_hold = {"body": f"**On Hold (Holon Flow Halted)**\n\n{UNVERIFIED_MARKER}"}
    run = _recording_run(is_draft=True, comments=[earlier_hold])
    green = {"verdict": "green", "report": "CI on final head def5678 passed."}

    hold_halted_pr(_approved_context(tmp_path, green), github=_adapter(tmp_path, run))

    assert ["gh", "pr", "ready", str(PR_NUMBER)] in run.argvs
    [body] = run.comment_bodies()
    assert "Hold Cleared — Ready for Merge" in body


def test_halted_flow_on_hold_comment_is_unchanged(tmp_path: Path) -> None:
    run = _recording_run(is_draft=True)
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

    hold_halted_pr(context, github=_adapter(tmp_path, run))

    assert run.comment_bodies() == [
        "**On Hold (Holon Flow Halted)**\n\n"
        "This PR was reverted to draft because `holon flow` halted before approval.\n\n"
        "- **Cause:** Stage `calibrate` failed: end-of-flow sync blocked\n\n"
        "<!-- holon-pr-on-hold:calibrate-failed -->"
    ]
