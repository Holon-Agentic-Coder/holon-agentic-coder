from __future__ import annotations

import json
import re
import subprocess
from typing import Any

import pytest
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.pr_halt import hold_halted_pr
from sandbox_executor.flow.github.pr_hold_clear import clear_held_pr, hold_cleared_marker


class RecordingRun:
    def __init__(self, *results: Any) -> None:
        self.results = list(results)
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((argv, kwargs))
        result = self.results.pop(0) if self.results else (0, "", "")
        if isinstance(result, BaseException):
            raise result
        returncode, stdout, stderr = result
        return subprocess.CompletedProcess(argv, returncode, stdout, stderr)


def _adapter(run: RecordingRun, *, available: bool = True) -> GitHubAdapter:
    return GitHubAdapter(
        "/repo",
        {"HTTP_PROXY": "http://127.0.0.1:8080"},
        run=run,
        which=(lambda _: "/usr/bin/gh") if available else (lambda _: None),
    )


def _pr_payload(
    number: int = 51,
    *,
    state: str = "OPEN",
    is_draft: bool = True,
    comments: Any = None,
    omit_comments: bool = False,
) -> str:
    payload: dict[str, Any] = {"number": number, "state": state, "isDraft": is_draft}
    if not omit_comments:
        payload["comments"] = [] if comments is None else comments
    return json.dumps(payload)


def test_hold_cleared_marker_formatting() -> None:
    assert hold_cleared_marker(0) == "<!-- holon-pr-hold-cleared:after-0 -->"
    assert hold_cleared_marker(3) == "<!-- holon-pr-hold-cleared:after-3 -->"


def test_clear_held_pr_handles_draft_without_on_hold_comments_and_dedups_marker() -> None:
    logs: list[str] = []
    first_run = RecordingRun((0, _pr_payload(51, is_draft=True, comments=[]), ""), (0, "", ""))

    first = clear_held_pr(_adapter(first_run), "51", logs.append)

    assert first["ok"] is True
    assert first["skipped"] is False
    assert (first["already_commented"], first["commented"]) == (False, True)
    assert [argv[:3] for argv, _ in first_run.calls] == [["gh", "pr", "view"], ["gh", "pr", "comment"]]
    assert hold_cleared_marker(0) in first_run.calls[1][0][5]

    existing_marker_comments = [{"body": f"already cleared\n{hold_cleared_marker(0)}"}]
    retry_run = RecordingRun((0, _pr_payload(51, is_draft=True, comments=existing_marker_comments), ""))
    retry = clear_held_pr(_adapter(retry_run), "51", logs.append)

    assert retry["ok"] is True
    assert (retry["already_commented"], retry["commented"]) == (True, False)
    assert [argv[:3] for argv, _ in retry_run.calls] == [["gh", "pr", "view"]]


def test_the_hold_cleared_comment_says_finished_names_the_head_and_forbids_the_merge() -> None:
    payload = json.dumps({"number": 55, "state": "OPEN", "isDraft": True, "headRefOid": "abc1234", "comments": []})
    run = RecordingRun((0, payload, ""), (0, "", ""))

    clear_held_pr(_adapter(run), "55", [].append)

    body = run.calls[1][0][5]
    assert "flow finished" in body
    assert "head `abc1234`" in body
    assert "independent acceptance check is still open" in body
    assert "must not be merged yet" in body
    assert not re.search(r"ready for [^.]*merge", body, re.IGNORECASE)


@pytest.mark.parametrize("is_draft", [True, False])
def test_clearing_a_hold_never_takes_the_pr_out_of_draft(is_draft: bool) -> None:
    held = [{"body": "held <!-- holon-pr-on-hold:execute-failed -->"}]
    run = RecordingRun((0, _pr_payload(56, is_draft=is_draft, comments=held), ""), (0, "", ""))

    clear_held_pr(_adapter(run), "56", [].append)

    assert not [argv for argv, _ in run.calls if argv[:3] == ["gh", "pr", "ready"]]


def test_an_old_hold_cleared_marker_still_prevents_a_second_comment() -> None:
    old = [{"body": f"**Hold Cleared — Ready for Merge**\n\n{hold_cleared_marker(0)}"}]
    run = RecordingRun((0, _pr_payload(57, is_draft=True, comments=old), ""))

    outcome = clear_held_pr(_adapter(run), "57", [].append)

    assert (outcome["already_commented"], outcome["commented"]) == (True, False)
    assert len(run.calls) == 1


@pytest.mark.parametrize("state", ["CLOSED", "MERGED"])
def test_clear_held_pr_skips_closed_or_merged_pr_with_zero_writes(state: str) -> None:
    logs: list[str] = []
    run = RecordingRun((0, _pr_payload(52, state=state, is_draft=True), ""))

    outcome = clear_held_pr(_adapter(run), "52", logs.append)

    assert outcome == {"target": "52", "ok": True, "skipped": True, "reason": "not_open"}
    assert len(run.calls) == 1


@pytest.mark.parametrize(
    ("comments", "omit_comments"),
    [
        (None, True),
        ("unexpected", False),
        ({"body": "not-a-list"}, False),
    ],
)
def test_clear_held_pr_handles_missing_or_non_list_comments(comments: Any, omit_comments: bool) -> None:
    logs: list[str] = []
    non_draft_payload = json.dumps(
        {"number": 53, "state": "OPEN", "isDraft": False}
        if omit_comments
        else {"number": 53, "state": "OPEN", "isDraft": False, "comments": comments}
    )
    non_draft_run = RecordingRun((0, non_draft_payload, ""))
    non_draft = clear_held_pr(_adapter(non_draft_run), "53", logs.append)
    assert non_draft == {"target": "53", "ok": True, "skipped": True, "reason": "not_held"}
    assert len(non_draft_run.calls) == 1

    draft_payload = json.dumps(
        {"number": 53, "state": "OPEN", "isDraft": True}
        if omit_comments
        else {"number": 53, "state": "OPEN", "isDraft": True, "comments": comments}
    )
    draft_run = RecordingRun((0, draft_payload, ""), (0, "", ""))
    draft = clear_held_pr(_adapter(draft_run), "53", logs.append)
    assert draft["ok"] is True
    assert draft["commented"] is True
    assert hold_cleared_marker(0) in draft_run.calls[1][0][5]


@pytest.mark.parametrize(
    ("ctx_kwargs", "expected_reason"),
    [
        ({"dry_run": True}, "dry_run"),
        ({"skip_push": True}, "skip_push"),
        ({"execution_branch": None}, "no_pr_target"),
        ({"execution_branch": "   "}, "no_pr_target"),
    ],
)
def test_hold_halted_pr_skips_guarded_approved_contexts_before_adapter(
    monkeypatch: pytest.MonkeyPatch,
    ctx_kwargs: dict[str, Any],
    expected_reason: str,
) -> None:
    adapter_created: list[Any] = []
    monkeypatch.setattr(
        "sandbox_executor.flow.github.pr_halt.GitHubAdapter",
        lambda *args, **kwargs: adapter_created.append((args, kwargs)),
    )
    ctx = FlowContext(
        target_worktree="/repo",
        execution_branch=ctx_kwargs.get("execution_branch", "feat/approved"),
        dry_run=ctx_kwargs.get("dry_run", False),
        skip_push=ctx_kwargs.get("skip_push", False),
        token_reduce=False,
        stage_results={
            "review": StageResult(stage=FlowStage.REVIEW, status=StageStatus.APPROVED),
            "calibrate": StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SUCCESS),
        },
    )

    outcome = hold_halted_pr(ctx)

    assert outcome == {"ok": True, "skipped": True, "reason": expected_reason}
    assert adapter_created == []
