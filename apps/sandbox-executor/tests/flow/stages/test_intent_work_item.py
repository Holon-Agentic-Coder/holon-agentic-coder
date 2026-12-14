from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest
from sandbox_executor.entrypoint.intent_creator import _ledger_intent_row
from sandbox_executor.flow.context import FlowContext, StageStatus
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.pr_metadata import generate_semantic_pr_metadata
from sandbox_executor.flow.stages import intent as intent_stage


class ScriptedGh:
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


def issue_view(number: int, state: str = "OPEN") -> str:
    return json.dumps({"number": number, "state": state, "title": "T", "body": "B"})


def make_stage(
    intent_data: dict[str, Any], monkeypatch: pytest.MonkeyPatch, gh: ScriptedGh
) -> intent_stage.IntentStage:
    monkeypatch.setattr(intent_stage, "GitHubAdapter", lambda _repo_dir: gh.adapter())
    context = FlowContext(target_worktree=".")
    return intent_stage.IntentStage(context, "2026-01-01T00:00:00Z", intent_data)


def test_an_open_work_item_populates_the_context_and_marks_the_issue(monkeypatch, tmp_path):
    gh = ScriptedGh([(0, issue_view(815), ""), (0, "", "")])
    monkeypatch.setattr(intent_stage, "GitHubAdapter", lambda _repo_dir: gh.adapter())
    context = FlowContext(target_worktree=str(tmp_path))
    stage = intent_stage.IntentStage(context, "ts", {"goal": "g", "work_item": 815})
    assert stage.apply_work_item() is None
    assert stage.intent_data["work_item"] == 815
    assert stage.intent_data["work_item_context"]["title"] == "T"
    assert ["gh", "issue", "edit", "815", "--add-label", "in-progress"] in gh.calls


@pytest.mark.parametrize("value", [True, "815", 0, -7, 2.5])
def test_an_invalid_work_item_fails_the_stage(value, monkeypatch):
    gh = ScriptedGh([])
    stage = make_stage({"goal": "g", "work_item": value}, monkeypatch, gh)
    result = stage.apply_work_item()
    assert result is not None and result.status == StageStatus.FAILED
    assert str(value) in str(result.error)
    assert gh.calls == []


def test_a_missing_issue_fails_the_stage_naming_the_issue_number(monkeypatch):
    gh = ScriptedGh([(1, "", "could not find issue")])
    stage = make_stage({"goal": "g", "work_item": 999}, monkeypatch, gh)
    result = stage.apply_work_item()
    assert result is not None and result.status == StageStatus.FAILED
    assert "#999" in str(result.error)


def test_a_closed_issue_fails_the_stage_naming_the_issue_number(monkeypatch):
    gh = ScriptedGh([(0, issue_view(815, state="CLOSED"), "")])
    stage = make_stage({"goal": "g", "work_item": 815}, monkeypatch, gh)
    result = stage.apply_work_item()
    assert result is not None and result.status == StageStatus.FAILED
    assert "#815" in str(result.error)


def test_an_intent_without_work_item_touches_nothing(monkeypatch):
    gh = ScriptedGh([])
    stage = make_stage({"goal": "g"}, monkeypatch, gh)
    assert stage.apply_work_item() is None
    assert "work_item" not in stage.intent_data and "work_item_context" not in stage.intent_data
    assert gh.calls == []


def test_a_github_outage_logs_a_warning_and_keeps_the_stage_alive(monkeypatch):
    gh = ScriptedGh([(1, "", "Could not connect to github.com")])
    stage = make_stage({"goal": "g", "work_item": 815}, monkeypatch, gh)
    assert stage.apply_work_item() is None
    assert any("WARNING" in line and "#815" in line for line in stage.context.logs)
    assert "work_item_context" not in stage.intent_data


def test_a_dry_run_never_contacts_github(monkeypatch):
    gh = ScriptedGh([])
    stage = make_stage({"goal": "g", "work_item": 815}, monkeypatch, gh)
    stage.context.dry_run = True
    assert stage.apply_work_item() is None
    assert gh.calls == []


def test_the_ledger_row_records_only_the_integer_work_item():
    row = _ledger_intent_row({"goal": "g", "work_item": 815, "work_item_context": {"title": "T", "body": "B"}})
    assert row["work_item"] == 815
    assert "work_item_context" not in row


def test_the_ledger_row_of_an_intent_without_work_item_is_unchanged():
    assert _ledger_intent_row({"goal": "g"}) == {"goal": "g"}


def test_a_pr_body_for_a_root_intent_with_work_item_closes_the_issue():
    _, body = generate_semantic_pr_metadata({"goal": "g", "work_item": 815})
    assert "## Work Item\nCloses #815\n" in body


def test_a_non_final_child_references_the_issue_without_closing_it():
    intent = {"goal": "g", "work_item": 815, "parent_intent_id": "I-1-plan"}
    _, body = generate_semantic_pr_metadata(intent)
    assert "Refs #815" in body and "Closes #815" not in body


def test_only_the_final_child_closes_the_issue():
    intent = {"goal": "g", "work_item": 815, "parent_intent_id": "I-1-plan", "final_child": True}
    _, body = generate_semantic_pr_metadata(intent)
    assert "Closes #815" in body and "Refs #815" not in body


def test_a_final_child_flag_in_the_plan_payload_also_closes_the_issue():
    intent = {"goal": "g", "work_item": 815, "parent_intent_id": "I-1-plan"}
    _, body = generate_semantic_pr_metadata(intent, {"final_child": True})
    assert "Closes #815" in body


def test_a_body_without_work_item_has_no_closing_line():
    _, body = generate_semantic_pr_metadata({"goal": "g"})
    assert "Closes #" not in body and "Refs #" not in body


def test_the_flow_never_closes_an_issue_itself(monkeypatch):
    gh = ScriptedGh([(0, issue_view(815), ""), (0, "", "")])
    stage = make_stage({"goal": "g", "work_item": 815}, monkeypatch, gh)
    stage.apply_work_item()
    assert not any("close" in call for call in gh.calls)
