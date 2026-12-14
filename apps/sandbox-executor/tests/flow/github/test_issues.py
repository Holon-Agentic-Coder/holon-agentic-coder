from __future__ import annotations

import json
import subprocess

import pytest
from sandbox_executor.flow.github import issues
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.issues import (
    IN_PROGRESS_LABEL,
    WorkItemIssue,
    abandon_work_item,
    clear_work_item_in_progress,
    lookup_work_item,
    mark_work_item_in_progress,
    valid_work_item,
    work_item_error,
)


class FakeGh:
    def __init__(self, responses: list[tuple[int, str, str]], *, gh_installed: bool = True) -> None:
        self.responses = list(responses)
        self.gh_installed = gh_installed
        self.calls: list[list[str]] = []

    def run(self, argv, **_kwargs):
        self.calls.append(list(argv))
        returncode, stdout, stderr = self.responses.pop(0)
        return subprocess.CompletedProcess(argv, returncode, stdout, stderr)

    def adapter(self):
        return GitHubAdapter("repo", run=self.run, which=lambda _name: "/usr/bin/gh" if self.gh_installed else None)


def issue_view(number: int, state: str = "OPEN", title: str = "Title", body: str = "Body") -> str:
    return json.dumps({"number": number, "state": state, "title": title, "body": body})


def ok(stdout: str) -> tuple[int, str, str]:
    return 0, stdout, ""


@pytest.mark.parametrize("value", [1, 815, 100000])
def test_any_positive_integer_is_a_valid_work_item(value):
    assert valid_work_item(value) == value


@pytest.mark.parametrize("value", [True, False, "815", 0, -3, None, 2.5, [], {}])
def test_booleans_non_integers_and_non_positive_numbers_are_rejected(value):
    assert valid_work_item(value) is None


def test_work_item_error_names_the_rejected_value():
    assert "'abc'" in work_item_error("abc")


def test_an_open_issue_is_fetched_with_its_state_title_and_body():
    gh = FakeGh([ok(issue_view(815, title="Fix the bug", body="Details here"))])
    verdict = lookup_work_item(gh.adapter(), 815)
    assert verdict.issue == WorkItemIssue(815, "OPEN", "Fix the bug", "Details here")
    assert verdict.issue is not None
    assert verdict.issue.context == {
        "number": 815,
        "state": "OPEN",
        "title": "Fix the bug",
        "body": "Details here",
    }
    assert verdict.failure is None and verdict.outage is None
    assert gh.calls == [["gh", "issue", "view", "815", "--json", "number,state,title,body"]]


def test_a_closed_issue_is_a_hard_failure_naming_the_issue_number():
    gh = FakeGh([ok(issue_view(815, state="CLOSED"))])
    verdict = lookup_work_item(gh.adapter(), 815)
    assert verdict.issue is None and verdict.outage is None
    assert verdict.failure is not None and "#815" in verdict.failure


def test_a_missing_issue_is_a_hard_failure_naming_the_issue_number():
    gh = FakeGh([(1, "", "could not find issue at 'https://github.com/o/r/issues/999'")])
    verdict = lookup_work_item(gh.adapter(), 999)
    assert verdict.issue is None and verdict.outage is None
    assert verdict.failure is not None and "#999" in verdict.failure


def test_a_404_from_github_is_a_missing_issue_failure():
    gh = FakeGh([(1, "", "HTTP 404: Not found (HTTP 404)")])
    verdict = lookup_work_item(gh.adapter(), 42)
    assert verdict.failure is not None and "#42" in verdict.failure


@pytest.mark.parametrize(
    "stderr",
    [
        "Could not connect to github.com: network is unreachable",
        "authentication required",
        "HTTP 502: Bad gateway",
    ],
)
def test_github_network_and_auth_problems_are_warnings_not_failures(stderr):
    gh = FakeGh([(1, "", stderr)])
    verdict = lookup_work_item(gh.adapter(), 815)
    assert verdict.issue is None and verdict.failure is None
    assert verdict.outage is not None and "#815" in verdict.outage


def test_an_uninstalled_gh_cli_is_an_outage_not_a_failure():
    gh = FakeGh([], gh_installed=False)
    verdict = lookup_work_item(gh.adapter(), 815)
    assert verdict.issue is None and verdict.failure is None
    assert verdict.outage is not None


def test_unparsable_gh_output_is_an_outage_not_a_failure():
    gh = FakeGh([ok("not json")])
    verdict = lookup_work_item(gh.adapter(), 815)
    assert verdict.issue is None and verdict.failure is None
    assert verdict.outage is not None


def test_marking_in_progress_runs_gh_issue_edit_with_add_label():
    gh = FakeGh([ok("")])
    assert mark_work_item_in_progress(gh.adapter(), 815) is None
    assert gh.calls == [["gh", "issue", "edit", "815", "--add-label", IN_PROGRESS_LABEL]]


def test_clearing_in_progress_runs_gh_issue_edit_with_remove_label():
    gh = FakeGh([ok("")])
    assert clear_work_item_in_progress(gh.adapter(), 815) is None
    assert gh.calls == [["gh", "issue", "edit", "815", "--remove-label", IN_PROGRESS_LABEL]]


def test_a_failing_label_edit_returns_a_warning_message_instead_of_raising():
    gh = FakeGh([(1, "", "can't find the label")])
    warning = mark_work_item_in_progress(gh.adapter(), 815)
    assert warning is not None and "can't find the label" in warning


def test_label_edits_never_close_the_issue():
    gh = FakeGh([ok(""), ok(""), ok("")])
    adapter = gh.adapter()
    mark_work_item_in_progress(adapter, 815)
    clear_work_item_in_progress(adapter, 815)
    assert not any("close" in call for call in gh.calls)


def test_an_abandoned_flow_removes_the_in_progress_marker_from_its_issue(monkeypatch):
    gh = FakeGh([ok("")])
    monkeypatch.setattr(issues, "GitHubAdapter", lambda _repo_dir: gh.adapter())
    assert abandon_work_item({"work_item": 815}, "repo") is None
    assert gh.calls == [["gh", "issue", "edit", "815", "--remove-label", IN_PROGRESS_LABEL]]


def test_an_abandon_without_a_work_item_makes_no_gh_call(monkeypatch):
    gh = FakeGh([])
    monkeypatch.setattr(issues, "GitHubAdapter", lambda _repo_dir: gh.adapter())
    assert abandon_work_item({"goal": "no issue"}, "repo") is None
    assert gh.calls == []


def test_a_failed_marker_removal_on_abandon_is_logged_as_a_warning(monkeypatch):
    gh = FakeGh([(1, "", "auth failed")])
    monkeypatch.setattr(issues, "GitHubAdapter", lambda _repo_dir: gh.adapter())
    logged: list[str] = []
    abandon_work_item({"work_item": 815}, "repo", log=logged.append)
    assert logged and "#815" in logged[0] and IN_PROGRESS_LABEL in logged[0]
