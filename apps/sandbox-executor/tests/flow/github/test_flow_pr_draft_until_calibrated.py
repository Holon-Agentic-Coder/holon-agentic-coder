from __future__ import annotations

import json
import subprocess
from typing import Any

from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.pr_halt import hold_halted_pr


class ScriptedGh:
    def __init__(self, *replies: tuple[int, str, str]) -> None:
        self.replies = list(replies)
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        returncode, stdout, stderr = self.replies.pop(0) if self.replies else (0, "", "")
        return subprocess.CompletedProcess(argv, returncode, stdout, stderr)

    def started(self, *prefix: str) -> bool:
        return any(argv[: len(prefix)] == list(prefix) for argv in self.calls)


def _adapter(gh: ScriptedGh) -> GitHubAdapter:
    return GitHubAdapter("/repo", run=gh, which=lambda _: "/usr/bin/gh")


def _open_pr_json(number: int, *, is_draft: bool) -> str:
    return json.dumps({"number": number, "state": "OPEN", "isDraft": is_draft, "comments": []})


def _context(calibrate_status: StageStatus) -> FlowContext:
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
            "calibrate": StageResult(stage=FlowStage.CALIBRATE, status=calibrate_status),
        },
    )


def test_a_new_flow_pr_is_created_as_a_draft() -> None:
    gh = ScriptedGh((1, "", "no pull requests found"), (0, "https://github.com/o/r/pull/51\n", ""))

    action, number, _result = _adapter(gh).open_or_update("feat", "main", "Title", "Body")

    assert (action, number) == ("create", 51)
    assert gh.calls[1] == [
        "gh",
        "pr",
        "create",
        "--draft",
        "--base",
        "main",
        "--head",
        "feat",
        "--title",
        "Title",
        "--body",
        "Body",
    ]


def test_an_existing_open_pr_is_edited_without_a_draft_change() -> None:
    gh = ScriptedGh((0, json.dumps({"number": 7, "state": "OPEN", "title": "t"}), ""), (0, "", ""))

    action, _number, _result = _adapter(gh).open_or_update("feat", "main", "Title", "Body")

    assert action == "edit"
    assert gh.calls[1][:4] == ["gh", "pr", "edit", "feat"]
    assert not any("--draft" in argv for argv in gh.calls)
    assert not gh.started("gh", "pr", "ready")


def test_an_approved_flow_with_calibration_success_marks_the_draft_ready() -> None:
    gh = ScriptedGh((0, _open_pr_json(51, is_draft=True), ""), (0, "", ""), (0, "", ""))

    result = hold_halted_pr(_context(StageStatus.SUCCESS), github=_adapter(gh))

    assert ["gh", "pr", "ready", "51"] in gh.calls
    assert result["marked_ready"] is True


def test_a_failed_calibration_keeps_the_pr_in_draft() -> None:
    gh = ScriptedGh((0, _open_pr_json(51, is_draft=True), ""), (0, "", ""), (0, "", ""))

    hold_halted_pr(_context(StageStatus.FAILED), github=_adapter(gh))

    assert not gh.started("gh", "pr", "ready")
    assert len(gh.calls) == 2
    assert gh.calls[0][:3] == ["gh", "pr", "view"]
    assert gh.calls[1][:3] == ["gh", "pr", "comment"]


def test_a_calibration_follow_up_pr_is_created_ready_for_review() -> None:
    gh = ScriptedGh((1, "", "no pull requests found"), (0, "https://github.com/o/r/pull/52\n", ""))

    action, number, _result = _adapter(gh).open_or_update("feat/follow-up", "main", "Title", "Body")

    assert (action, number) == ("create", 52)
    assert gh.calls[1][:5] == ["gh", "pr", "create", "--base", "main"]
    assert not any("--draft" in argv for argv in gh.calls)
