from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest
from sandbox_executor.flow.github.adapter_runner import GhResult
from sandbox_executor.flow.github.issues import (
    GitHubIssues,
    load_open_issue,
    mark_work_item_in_progress,
    release_work_item,
    work_item_validation_error,
)

OPEN_ISSUE = {"state": "OPEN", "title": "Add work_item support", "body": "Drive issue #815 from the flow."}


class _ScriptedGh:
    def __init__(self, result: GhResult) -> None:
        self.result = result
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        return subprocess.CompletedProcess(args, self.result.returncode, self.result.stdout, self.result.stderr)


def _view_result(state: str = "OPEN") -> GhResult:
    return GhResult(True, 0, json.dumps({**OPEN_ISSUE, "state": state}), "")


def _issues(run: _ScriptedGh) -> GitHubIssues:
    return GitHubIssues("/tmp/repo", run=run, which=lambda name: "/usr/bin/gh")


@pytest.mark.parametrize(
    ("value", "invalid"),
    [
        (True, True),
        ("815", True),
        (815.0, True),
        (0, True),
        (-3, True),
        (815, False),
        (None, False),
    ],
)
def test_work_item_validation_accepts_only_positive_integers(value: Any, invalid: bool) -> None:
    error = work_item_validation_error(value)
    assert (error is not None) is invalid
    if invalid:
        assert "work_item" in (error or "")


def test_load_open_issue_returns_the_title_and_body_of_an_open_issue() -> None:
    context, failure = load_open_issue(_issues(_ScriptedGh(_view_result())), 815)

    assert failure is None
    assert context == {"number": 815, "title": OPEN_ISSUE["title"], "body": OPEN_ISSUE["body"]}


def test_load_open_issue_fails_hard_on_a_closed_issue_naming_the_number() -> None:
    context, failure = load_open_issue(_issues(_ScriptedGh(_view_result("CLOSED"))), 815)

    assert context is None
    assert failure is not None and "#815" in failure


def test_load_open_issue_fails_hard_on_a_missing_issue_naming_the_number() -> None:
    missing = GhResult(True, 1, "", "could not resolve to an issue with number: 815")

    context, failure = load_open_issue(_issues(_ScriptedGh(missing)), 815)

    assert context is None
    assert failure is not None and "#815" in failure


@pytest.mark.parametrize(
    ("result", "gh_present"),
    [
        (GhResult(False, 127, "", "gh not found", error="gh not found"), False),
        (GhResult(True, 1, "", "HTTP 401: Bad credentials"), True),
        (GhResult(True, 1, "", "could not connect to github.com"), True),
        (GhResult(True, 127, "", "timed out after 60 seconds", error="timed out after 60 seconds"), True),
    ],
)
def test_load_open_issue_warns_without_failing_when_github_is_unreachable(result: GhResult, gh_present: bool) -> None:
    run = _ScriptedGh(result)
    issues = GitHubIssues("/tmp/repo", run=run, which=(lambda name: "/usr/bin/gh") if gh_present else lambda name: None)

    context, failure = load_open_issue(issues, 815)

    assert context is None
    assert failure is None


def test_mark_work_item_in_progress_adds_the_label_without_closing_the_issue() -> None:
    run = _ScriptedGh(GhResult(True, 0, "", ""))

    assert mark_work_item_in_progress(_issues(run), 815) is True
    assert run.calls == [["gh", "issue", "edit", "815", "--add-label", "in-progress"]]


def test_release_work_item_removes_the_label_and_never_closes_the_issue() -> None:
    run = _ScriptedGh(GhResult(True, 0, "", ""))

    assert release_work_item(_issues(run), 815) is True
    assert run.calls == [["gh", "issue", "edit", "815", "--remove-label", "in-progress"]]
    assert all("close" not in call for call in run.calls)


def test_label_failures_are_reported_without_raising() -> None:
    failing = _ScriptedGh(GhResult(True, 1, "", "HTTP 502 where is the tower"))

    assert mark_work_item_in_progress(_issues(failing), 815) is False
    assert release_work_item(_issues(failing), 815) is False
