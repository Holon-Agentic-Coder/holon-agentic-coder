from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext, StageStatus
from sandbox_executor.flow.github.adapter_runner import GhResult
from sandbox_executor.flow.github.issues import GitHubIssues
from sandbox_executor.flow.github.pr_metadata import generate_semantic_pr_metadata
from sandbox_executor.flow.stages import intent as intent_module
from sandbox_executor.flow.stages.intent import IntentStage, release_flow_work_item
from sandbox_executor.intent_assumption_rules import default_assumptions_fields

from tests.test_intent_creator import _run_intent_creator

OPEN_ISSUE = {"state": "OPEN", "title": "Add work_item support", "body": "Drive issue #815 from the flow."}


class _ScriptedGh:
    def __init__(self, result: GhResult) -> None:
        self.result = result
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        return subprocess.CompletedProcess(args, self.result.returncode, self.result.stdout, self.result.stderr)


def _stage(tmp_path: Path, intent_data: dict[str, Any]) -> IntentStage:
    context = FlowContext(target_worktree=str(tmp_path), token_reduce=False, intent_data=intent_data)
    return IntentStage(context, "2026-12-14T13:03:51Z", intent_data)


def _issues(run: _ScriptedGh) -> GitHubIssues:
    return GitHubIssues("/tmp/repo", run=run, which=lambda name: "/usr/bin/gh")


def _open_view() -> _ScriptedGh:
    return _ScriptedGh(GhResult(True, 0, json.dumps(OPEN_ISSUE), ""))


def test_an_intent_without_work_item_never_contacts_github(tmp_path: Path) -> None:
    run = _ScriptedGh(GhResult(True, 0, "", ""))
    stage = _stage(tmp_path, {"goal": "Keep behaving as before"})

    assert stage.load_work_item(_issues(run)) is None
    assert run.calls == []
    assert "work_item_context" not in stage.intent_data


@pytest.mark.parametrize(("work_item",), [(True,), ("815",), (0,), (-3,)])
def test_invalid_work_item_values_fail_validation_cleanly(tmp_path: Path, work_item: Any) -> None:
    stage = _stage(tmp_path, {"goal": "g", "work_item": work_item})

    error = stage.validation_error()

    assert error is not None and "work_item" in error


def test_stage_one_populates_work_item_context_without_writing_labels(tmp_path: Path) -> None:
    run = _open_view()
    stage = _stage(tmp_path, {"goal": "g", "work_item": 815})

    assert stage.load_work_item(_issues(run)) is None
    assert stage.intent_data["work_item_context"] == {
        "number": 815,
        "title": OPEN_ISSUE["title"],
        "body": OPEN_ISSUE["body"],
    }
    assert run.calls == [["gh", "issue", "view", "815", "--json", "state,title,body"]]


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (GhResult(True, 0, json.dumps({**OPEN_ISSUE, "state": "CLOSED"}), ""), "closed"),
        (GhResult(True, 1, "", "could not resolve to an issue with number: 815"), "does not exist"),
    ],
)
def test_closed_or_missing_issues_fail_stage_one_naming_the_number(
    tmp_path: Path, result: GhResult, expected: str
) -> None:
    stage = _stage(tmp_path, {"goal": "g", "work_item": 815})

    failure = stage.load_work_item(_issues(_ScriptedGh(result)))

    assert failure is not None and failure.status is StageStatus.FAILED
    assert "#815" in (failure.error or "") and expected in (failure.error or "")


@pytest.mark.parametrize(
    "result",
    [
        GhResult(True, 1, "", "HTTP 401: Bad credentials"),
        GhResult(True, 127, "", "timed out after 60 seconds", error="timed out after 60 seconds"),
    ],
)
def test_github_outages_warn_without_failing_stage_one(tmp_path: Path, result: GhResult) -> None:
    stage = _stage(tmp_path, {"goal": "g", "work_item": 815})

    assert stage.load_work_item(_issues(_ScriptedGh(result))) is None
    assert "work_item_context" not in stage.intent_data


def test_a_missing_gh_cli_warns_without_failing_stage_one(tmp_path: Path) -> None:
    stage = _stage(tmp_path, {"goal": "g", "work_item": 815})
    issues = GitHubIssues(str(tmp_path), run=_ScriptedGh(GhResult(True, 0, "", "")), which=lambda name: None)

    assert stage.load_work_item(issues) is None
    assert "work_item_context" not in stage.intent_data


class _LabelledIssueGh:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        labels = json.dumps({"labels": [{"name": "in-progress"}, {"name": "type:task"}]})
        return subprocess.CompletedProcess(args, 0, labels if "view" in args else "", "")


def test_release_flow_work_item_removes_stale_column_labels_without_closing_the_issue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _LabelledIssueGh()
    monkeypatch.setattr(
        intent_module,
        "GitHubIssues",
        lambda repo_dir, proxy_env: GitHubIssues(repo_dir, proxy_env, run=run, which=lambda name: "/usr/bin/gh"),
    )
    context = FlowContext(target_worktree=str(tmp_path), token_reduce=False, intent_data={"work_item": 815})

    assert release_flow_work_item(context) is True
    assert run.calls == [
        ["gh", "issue", "view", "815", "--json", "labels"],
        ["gh", "issue", "edit", "815", "--remove-label", "in-progress"],
    ]
    assert all("close" not in call for call in run.calls)


def test_an_invalid_work_item_never_emits_a_pr_issue_link() -> None:
    _, body = generate_semantic_pr_metadata({"goal": "g", "work_item": "815"})

    assert "Closes #" not in body and "Refs #" not in body


def test_the_intent_ledger_row_persists_only_the_integer_work_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    intent_json_data = {
        **default_assumptions_fields(),
        "branch": "I-1797253424",
        "slug": "hac-flow-github-issues-v2",
        "goal": "Drive issue #815 from the flow",
        "work_item": 815,
        "work_item_context": {"number": 815, "title": OPEN_ISSUE["title"], "body": OPEN_ISSUE["body"]},
    }

    _run_calls, _start_calls, file_contents = _run_intent_creator(monkeypatch, tmp_path, intent_json_data)
    row_path = next(key for key in file_contents if "ledger/pending/intents/" in key)
    row = json.loads(file_contents[row_path].writes[-1].strip())

    assert row["work_item"] == 815
    assert "work_item_context" not in row
    assert OPEN_ISSUE["title"] not in file_contents[row_path].writes[-1]


def test_release_flow_work_item_ignores_intents_without_a_valid_work_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _forbidden(repo_dir: str, proxy_env: Any) -> None:
        raise AssertionError("GitHub must not be contacted without a valid work_item")

    monkeypatch.setattr(intent_module, "GitHubIssues", _forbidden)
    context = FlowContext(target_worktree=str(tmp_path), token_reduce=False, intent_data={})

    assert release_flow_work_item(context) is False
