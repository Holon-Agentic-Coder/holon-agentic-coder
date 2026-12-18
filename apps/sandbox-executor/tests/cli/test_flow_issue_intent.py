from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor import cli
from sandbox_executor.cli import build_parser
from sandbox_executor.cli.commands import _flow_context
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow import FlowContext, FlowStage
from sandbox_executor.flow.intent_questions import validate_intent_questions
from sandbox_executor.flow.stages.intent import IntentStage
from sandbox_executor.intent_assumption_rules import default_assumptions_fields
from sandbox_executor.intent_payload_rules import check_intent_payload

TARGET_ORIGIN = "git@github.com:Owner/target.git"
ISSUE_BODY = "\n".join(["## Acceptance", "- [ ] first box", "- [x] done box", "- [ ] second box"])
OPEN_ISSUE = {"number": 7, "title": "  Seed the intent from the issue  ", "body": ISSUE_BODY}


class IssueReads:
    def __init__(self, result: tuple[dict | None, str | None]) -> None:
        self.result = result
        self.numbers: list[int] = []

    def __call__(self, issues, number: int):
        self.numbers.append(number)
        return self.result


@pytest.fixture(autouse=True)
def _runner(monkeypatch):
    resolved = SimpleNamespace(value="agent")
    monkeypatch.setattr(cli, "resolve_runner_and_model", lambda *_args: (resolved, resolved))


def _stub_issue_reads(monkeypatch, result: tuple[dict | None, str | None]) -> IssueReads:
    reads = IssueReads(result)
    monkeypatch.setattr(_flow_context, "load_open_issue", reads)
    return reads


def _repo(tmp_path: Path) -> str:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "remote", "add", "origin", TARGET_ORIGIN], check=True)
    return str(tmp_path)


def _args(target_worktree: str, *extra: str) -> argparse.Namespace:
    return build_parser().parse_args(["flow", "--target-worktree", target_worktree, *extra])


def _refusal(args: argparse.Namespace) -> str:
    with pytest.raises(CliRefusal) as refused:
        _flow_context._resolve_checkpoint_and_intent(args)
    return refused.value.message


def test_issue_without_intent_file_seeds_a_stage1_valid_intent(tmp_path, monkeypatch):
    reads = _stub_issue_reads(monkeypatch, (OPEN_ISSUE, None))
    target = _repo(tmp_path)
    context, intent_data, *_ = _flow_context._resolve_checkpoint_and_intent(_args(target, "--issue", "#7"))
    assert context is None
    assert reads.numbers == [7]
    assert intent_data["work_item"] == 7
    assert intent_data["goal"] == "Seed the intent from the issue"
    assert intent_data["acceptance_criteria"] == ["first box", "second box"]
    assert {key: intent_data[key] for key in default_assumptions_fields()} == default_assumptions_fields()
    assert check_intent_payload(intent_data).violations == []
    assert validate_intent_questions(intent_data) == (True, [])
    stage_context = FlowContext(target_worktree=target, intent_data=intent_data)
    assert IntentStage(stage_context, "2026-12-18T00:00:00Z", dict(intent_data)).validation_error() is None


def test_explicit_intent_file_wins_over_issue(tmp_path, monkeypatch):
    reads = _stub_issue_reads(monkeypatch, (OPEN_ISSUE, None))
    intent_file = tmp_path / "intent.json"
    intent_file.write_text(json.dumps({"slug": "s", "goal": "from file"}), encoding="utf-8")
    args = _args(_repo(tmp_path), str(intent_file), "--issue", "#7")
    _, intent_data, *_ = _flow_context._resolve_checkpoint_and_intent(args)
    assert intent_data == {"slug": "s", "goal": "from file"}
    assert reads.numbers == []


def test_no_intent_file_and_no_issue_keeps_an_empty_intent(tmp_path, monkeypatch):
    reads = _stub_issue_reads(monkeypatch, (OPEN_ISSUE, None))
    _, intent_data, *_ = _flow_context._resolve_checkpoint_and_intent(_args(_repo(tmp_path)))
    assert intent_data == {}
    assert reads.numbers == []


def test_closed_issue_is_refused_with_the_failure(tmp_path, monkeypatch):
    failure = "GitHub issue #7 is closed; reopen it or remove 'work_item' from the intent."
    _stub_issue_reads(monkeypatch, (None, failure))
    assert _refusal(_args(_repo(tmp_path), "--issue", "#7")) == f"Error: --issue {failure}"


def test_unreadable_issue_is_refused_naming_the_issue(tmp_path, monkeypatch):
    _stub_issue_reads(monkeypatch, (None, None))
    message = _refusal(_args(_repo(tmp_path), "--issue", "#7"))
    assert message.startswith("Error: --issue Owner/target#7 could not be read from the target repository")
    assert "pass an intent file or retry when GitHub is reachable" in message


def test_issue_without_unticked_acceptance_checkbox_is_refused(tmp_path, monkeypatch):
    _stub_issue_reads(monkeypatch, ({**OPEN_ISSUE, "body": "## Acceptance\n- [x] done"}, None))
    message = _refusal(_args(_repo(tmp_path), "--issue", "#7"))
    assert message.startswith("Error: --issue the issue has no unticked acceptance checkbox")


def test_issue_in_another_repository_is_refused_before_reading_it(tmp_path, monkeypatch):
    reads = _stub_issue_reads(monkeypatch, (OPEN_ISSUE, None))
    message = _refusal(_args(_repo(tmp_path), "--issue", "Other/repo#7"))
    assert message == "Error: --issue names Other/repo#7 but the target repository's origin is Owner/target."
    assert reads.numbers == []


def test_issue_repository_matches_origin_case_insensitively(tmp_path, monkeypatch):
    reads = _stub_issue_reads(monkeypatch, (OPEN_ISSUE, None))
    _flow_context._resolve_checkpoint_and_intent(_args(_repo(tmp_path), "--issue", "owner/TARGET#7"))
    assert reads.numbers == [7]


def test_checkpoint_resume_never_reads_the_issue(tmp_path, monkeypatch):
    reads = _stub_issue_reads(monkeypatch, (OPEN_ISSUE, None))
    resumed = SimpleNamespace(intent_data={"goal": "resumed"})
    checkpoint = SimpleNamespace(context=resumed, current_stage=FlowStage.REVIEW)
    monkeypatch.setattr(_flow_context, "_load_resume_checkpoint", lambda _path: checkpoint)
    monkeypatch.setattr(_flow_context, "apply_intent_amendment", lambda *_args: None)
    monkeypatch.setattr(_flow_context, "resolve_resumed_runner", lambda *_args: ("agent", "model"))
    monkeypatch.setattr(_flow_context, "apply_run_switches", lambda *_args: None)
    args = _args(_repo(tmp_path), "--checkpoint", str(tmp_path / "checkpoint.json"), "--issue", "#7")
    context, intent_data, *_ = _flow_context._resolve_checkpoint_and_intent(args)
    assert context is resumed
    assert intent_data == {}
    assert reads.numbers == []
