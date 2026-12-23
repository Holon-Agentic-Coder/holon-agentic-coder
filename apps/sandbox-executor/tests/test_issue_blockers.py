from __future__ import annotations

import json
import logging
import subprocess
from typing import Any

import pytest
from sandbox_executor.flow.github.adapter_runner import GhResult
from sandbox_executor.flow.github.issues import GitHubIssues
from sandbox_executor.issue_blockers import blockers_refusal, load_open_blockers, open_blockers

LOGGER_NAME = "sandbox_executor.flow.github.issues"


class _ScriptedGh:
    def __init__(self, result: GhResult) -> None:
        self.result = result
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        return subprocess.CompletedProcess(args, self.result.returncode, self.result.stdout, self.result.stderr)


def _blocker(number: int, state: str, repository: str = "Owner/target") -> dict[str, str]:
    return {
        "number": number,
        "state": state,
        "repository_url": f"https://api.github.com/repos/{repository}",
        "html_url": f"https://github.com/{repository}/issues/{number}",
        "title": f"card {number}",
    }


def test_open_entries_are_returned_as_references_in_payload_order() -> None:
    payload = json.dumps([_blocker(42, "open"), _blocker(7, "OPEN"), _blocker(12, "closed")])

    assert open_blockers(payload) == ["Owner/target#42", "Owner/target#7"]


def test_a_blocker_in_another_repository_keeps_its_own_repository() -> None:
    payload = json.dumps([_blocker(12, "open", "Other/repo")])

    assert open_blockers(payload) == ["Other/repo#12"]


def test_entries_missing_a_number_or_a_repository_url_are_skipped() -> None:
    payload = json.dumps([{"state": "open"}, {"state": "open", "repository_url": "https://api.github.com/repos/O/r"}])

    assert open_blockers(payload) == []


@pytest.mark.parametrize("payload", ["", "   ", "not json", json.dumps({"number": 1}), "null"])
def test_unusable_payloads_give_no_blockers(payload: str) -> None:
    assert open_blockers(payload) == []


def test_load_open_blockers_returns_the_open_blockers_of_an_ok_read() -> None:
    ok = GhResult(True, 0, json.dumps([_blocker(9, "open"), _blocker(3, "closed")]), "")

    issues = GitHubIssues("/tmp/repo", run=_ScriptedGh(ok), which=lambda name: "/usr/bin/gh")

    assert load_open_blockers(issues, 7) == ["Owner/target#9"]


def test_load_open_blockers_warns_and_continues_on_a_failed_read(caplog) -> None:
    failed = GhResult(True, 1, "", "HTTP 502 where is the tower")
    issues = GitHubIssues("/tmp/repo", run=_ScriptedGh(failed), which=lambda name: "/usr/bin/gh")

    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        blockers = load_open_blockers(issues, 7)

    assert blockers == []
    assert "#7" in caplog.text


def test_load_open_blockers_warns_and_continues_when_gh_is_missing(caplog) -> None:
    run = _ScriptedGh(GhResult(True, 0, "[]", ""))
    issues = GitHubIssues("/tmp/repo", run=run, which=lambda name: None)

    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        blockers = load_open_blockers(issues, 7)

    assert blockers == []
    assert "#7" in caplog.text


def test_blockers_refusal_returns_none_without_blockers() -> None:
    assert blockers_refusal("Owner/target#7", []) is None


def test_blockers_refusal_names_one_blocker_exactly() -> None:
    message = blockers_refusal("Owner/target#7", ["Other/repo#12"])

    assert message == (
        "Error: --issue Owner/target#7 is blocked by open Other/repo#12; "
        "finish or close them first, or pass an intent file."
    )


def test_blockers_refusal_joins_two_blockers_with_commas() -> None:
    message = blockers_refusal("Owner/target#7", ["Other/repo#12", "Owner/other#3"])

    assert message == (
        "Error: --issue Owner/target#7 is blocked by open Other/repo#12, Owner/other#3; "
        "finish or close them first, or pass an intent file."
    )
