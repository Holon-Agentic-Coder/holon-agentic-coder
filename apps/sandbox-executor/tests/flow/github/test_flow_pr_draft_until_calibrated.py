from __future__ import annotations

import json
import subprocess
from functools import partial
from typing import Any

from sandbox_executor.calibration_follow_up import _submit_follow_up_pr
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.pr import create_or_update_pr
from sandbox_executor.flow.github.pr_halt import hold_halted_pr

NO_PR = (1, "", "no pull requests found")
CREATED = (0, "https://github.com/o/r/pull/7\n", "")
SUCCEEDED = (0, "", "")
FLOW_PR_CREATE_ARGV = [
    "gh",
    "pr",
    "create",
    "--draft",
    *("--base", "main", "--head", "feat"),
    *("--title", "Title", "--body", "Body"),
]
gh_adapter = partial(GitHubAdapter, "/repo", which=lambda _: "/x/gh")


class RecordingGhRun:
    def __init__(self, *scripted: tuple[int, str, str]) -> None:
        self.scripted = list(scripted)
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        returncode, stdout, stderr = self.scripted.pop(0)
        return subprocess.CompletedProcess(argv, returncode, stdout, stderr)

    def verbs(self) -> list[list[str]]:
        return [argv[:3] for argv in self.calls]


def _open_draft_pr_view(number: int) -> tuple[int, str, str]:
    return 0, json.dumps({"number": number, "state": "OPEN", "isDraft": True, "comments": []}), ""


def _approved_flow_context(calibrate: StageResult) -> FlowContext:
    return FlowContext(
        target_worktree="/repo",
        execution_branch="feat",
        dry_run=False,
        skip_push=False,
        token_reduce=False,
        stage_results={
            "review": StageResult(
                stage=FlowStage.REVIEW, status=StageStatus.APPROVED, payload={"pr": {"pr_number": 51}}
            ),
            "calibrate": calibrate,
        },
    )


def test_a_new_flow_pr_is_created_as_a_draft() -> None:
    run = RecordingGhRun(NO_PR, CREATED)

    result = create_or_update_pr("/repo", "feat", "main", "Title", "Body", github=gh_adapter(run=run))

    assert run.calls[1] == FLOW_PR_CREATE_ARGV
    assert result["action"] == "create"


def test_an_existing_open_flow_pr_is_edited_without_a_draft_change() -> None:
    run = RecordingGhRun((0, json.dumps({"number": 7, "title": "Old", "state": "OPEN", "body": ""}), ""), SUCCEEDED)

    result = create_or_update_pr("/repo", "feat", "main", "Title", "Body", github=gh_adapter(run=run))

    assert result["action"] == "edit"
    assert run.calls[1][:3] == ["gh", "pr", "edit"]
    assert all("--draft" not in argv for argv in run.calls)
    assert ["gh", "pr", "ready"] not in run.verbs()


def test_the_adapter_creates_a_ready_pr_by_default() -> None:
    run = RecordingGhRun(NO_PR, CREATED)

    action, number, _result = gh_adapter(run=run).open_or_update("feat", "main", "Title", "Body")

    assert (action, number) == ("create", 7)
    assert run.calls[1][:3] == ["gh", "pr", "create"]
    assert "--draft" not in run.calls[1]


def test_the_calibration_follow_up_pr_is_created_ready() -> None:
    run = RecordingGhRun(NO_PR, NO_PR, CREATED)

    action, _number, _result = _submit_follow_up_pr(gh_adapter(run=run), "feat-calibration", "main", "Title", "Body")

    creates = [argv for argv in run.calls if argv[:3] == ["gh", "pr", "create"]]
    assert action == "create"
    assert len(creates) == 1
    assert "--draft" not in creates[0]


def test_the_draft_flow_pr_stays_a_draft_after_stage_5_succeeds() -> None:
    run = RecordingGhRun(_open_draft_pr_view(51), SUCCEEDED)
    context = _approved_flow_context(StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SUCCESS))

    outcome = hold_halted_pr(context, github=gh_adapter(run=run))

    assert run.verbs() == [["gh", "pr", "view"], ["gh", "pr", "comment"]]
    assert outcome["commented"] is True


def test_a_stage_5_failure_keeps_the_flow_pr_in_draft() -> None:
    run = RecordingGhRun(_open_draft_pr_view(51), SUCCEEDED)
    context = _approved_flow_context(
        StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.FAILED, error="final head CI failed")
    )

    hold_halted_pr(context, github=gh_adapter(run=run))

    assert run.verbs() == [["gh", "pr", "view"], ["gh", "pr", "comment"]]
    assert ["gh", "pr", "ready"] not in run.verbs()
