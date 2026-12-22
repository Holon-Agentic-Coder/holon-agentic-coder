from __future__ import annotations

import json
import subprocess
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.github.adapter_runner import GhResult
from sandbox_executor.flow.github.issues import (
    COLUMN_STATUS_LABELS,
    GitHubIssues,
    load_open_issue,
    release_work_item,
    work_item_validation_error,
)
from sandbox_executor.flow.stages import intent as intent_module
from sandbox_executor.flow.stages.intent import IntentStage, release_flow_work_item

OPEN_ISSUE = {"state": "OPEN", "title": "Add work_item support", "body": "Drive issue #815 from the flow."}
repo_issues = partial(GitHubIssues, "/tmp/repo", which=lambda name: "/usr/bin/gh")


class _ScriptedGh:
    def __init__(self, result: GhResult) -> None:
        self.result = result
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        return subprocess.CompletedProcess(args, self.result.returncode, self.result.stdout, self.result.stderr)


class _IssueOnGitHub:
    def __init__(self, labels: list[str], failing: frozenset[str] = frozenset()) -> None:
        self.labels = list(labels)
        self.failing = failing
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        if any(flag in args for flag in self.failing):
            return subprocess.CompletedProcess(args, 1, "", "HTTP 502 where is the tower")
        return subprocess.CompletedProcess(args, 0, self._answer(args), "")

    def _answer(self, args: list[str]) -> str:
        if "--json" in args:
            fields = args[args.index("--json") + 1]
            return json.dumps(
                {"labels": [{"name": name} for name in self.labels]} if fields == "labels" else OPEN_ISSUE
            )
        if "--add-label" in args:
            self.labels.append(args[args.index("--add-label") + 1])
        if "--remove-label" in args:
            self.labels.remove(args[args.index("--remove-label") + 1])
        return ""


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


def test_blocked_by_reads_the_dependency_list_through_the_gh_api() -> None:
    run = _ScriptedGh(GhResult(True, 0, "[]", ""))

    repo_issues(run=run).blocked_by(7)

    assert run.calls == [["gh", "api", "repos/{owner}/{repo}/issues/7/dependencies/blocked_by?per_page=100"]]


def test_load_open_issue_returns_the_title_and_body_of_an_open_issue() -> None:
    context, failure = load_open_issue(repo_issues(run=_ScriptedGh(GhResult(True, 0, json.dumps(OPEN_ISSUE), ""))), 815)

    assert failure is None
    assert context == {"number": 815, "title": OPEN_ISSUE["title"], "body": OPEN_ISSUE["body"]}


def test_load_open_issue_fails_hard_on_a_closed_issue_naming_the_number() -> None:
    context, failure = load_open_issue(
        repo_issues(run=_ScriptedGh(GhResult(True, 0, json.dumps({**OPEN_ISSUE, "state": "CLOSED"}), ""))), 815
    )

    assert context is None
    assert failure is not None and "#815" in failure


def test_load_open_issue_fails_hard_on_a_missing_issue_naming_the_number() -> None:
    missing = GhResult(True, 1, "", "could not resolve to an issue with number: 815")

    context, failure = load_open_issue(repo_issues(run=_ScriptedGh(missing)), 815)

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


def test_column_status_labels_are_the_five_board_columns_in_both_spellings() -> None:
    columns: dict[str, set[str]] = {}
    for label in COLUMN_STATUS_LABELS:
        columns.setdefault(label.lower().replace(" ", "-"), set()).add(label)

    assert {
        "ready",
        "in-progress",
        "in-review",
        "blocked",
        "done",
        "Ready",
        "In progress",
        "In review",
        "Blocked",
        "Done",
    } == COLUMN_STATUS_LABELS
    assert sorted(columns) == ["blocked", "done", "in-progress", "in-review", "ready"]
    assert all(len(spellings) == 2 for spellings in columns.values())


def test_release_work_item_removes_every_stale_column_label_and_never_closes_the_issue() -> None:
    issue = _IssueOnGitHub(["in-progress", "type:task", "In review", "priority:P2"])

    assert release_work_item(repo_issues(run=issue), 815) is True
    assert issue.calls == [
        ["gh", "issue", "view", "815", "--json", "labels"],
        ["gh", "issue", "edit", "815", "--remove-label", "in-progress"],
        ["gh", "issue", "edit", "815", "--remove-label", "In review"],
    ]
    assert issue.labels == ["type:task", "priority:P2"]
    assert all("close" not in call for call in issue.calls)


def test_release_work_item_with_no_stale_label_only_reads_the_labels() -> None:
    issue = _IssueOnGitHub(["type:task"])

    assert release_work_item(repo_issues(run=issue), 815) is True
    assert issue.calls == [["gh", "issue", "view", "815", "--json", "labels"]]


@pytest.mark.parametrize("failing_flag", ["--json", "--remove-label"])
def test_label_failures_are_reported_without_raising(failing_flag: str) -> None:
    issue = _IssueOnGitHub(["in-progress"], failing=frozenset({failing_flag}))

    assert release_work_item(repo_issues(run=issue), 815) is False
    assert all("close" not in call for call in issue.calls)


def test_an_unparsable_label_read_is_reported_without_raising() -> None:
    assert release_work_item(repo_issues(run=_ScriptedGh(GhResult(True, 0, "not json", ""))), 815) is False


def _launched_flow(tmp_path: Path, issue: _IssueOnGitHub) -> IntentStage:
    context = FlowContext(
        target_worktree=str(tmp_path), token_reduce=False, intent_data={"goal": "g", "work_item": 815}
    )
    stage = IntentStage(context, "2026-12-16T15:46:51Z", context.intent_data or {})
    assert stage.load_work_item(repo_issues(run=issue)) is None
    return stage


def test_a_flow_launch_leaves_no_column_status_label_on_its_linked_issue(tmp_path: Path) -> None:
    issue = _IssueOnGitHub(["type:task"])

    stage = _launched_flow(tmp_path, issue)

    assert set(issue.labels) & COLUMN_STATUS_LABELS == set()
    assert all("--add-label" not in call for call in issue.calls)
    assert stage.intent_data["work_item_context"]["number"] == 815


@pytest.mark.parametrize("stale_label", ["in-progress", "In progress"])
def test_abandoning_a_flow_sweeps_column_labels_left_by_older_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stale_label: str
) -> None:
    issue = _IssueOnGitHub([stale_label])
    stage = _launched_flow(tmp_path, issue)
    assert issue.labels == [stale_label]
    monkeypatch.setattr(intent_module, "GitHubIssues", lambda repo_dir, proxy_env: repo_issues(run=issue))

    assert release_flow_work_item(stage.context) is True
    assert issue.labels == []
    assert all("close" not in call for call in issue.calls)
