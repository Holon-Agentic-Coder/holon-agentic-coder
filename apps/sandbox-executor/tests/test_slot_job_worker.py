from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import intent_refresh
from sandbox_executor.flow.github.issues import GitHubIssues
from sandbox_executor.git_repository import run_git
from sandbox_executor.slot_job_worker import SELF_EXPLAINING_SENTENCE, DraftTarget, WorkerResult, main, run_job

_TRACKED_FILE = "pkg/target.py"
_TITLE = "Builtin worker card for idle slots"
_SHORT_CRITERION = "the worker drafts the intent"
_LONG_CRITERION = (
    "the coverage record maps a criterion longer than eighty characters under both its exact text and its prefix"
)
_BODY = f"Change {_TRACKED_FILE}.\n\n## Acceptance\n- [ ] {_SHORT_CRITERION}\n- [ ] {_LONG_CRITERION}\n"
_TICKED_BODY = f"Change {_TRACKED_FILE}.\n\n## Acceptance\n- [x] {_SHORT_CRITERION}\n"
_UNTRACKED_BODY = f"Change missing/file.py.\n\n## Acceptance\n- [ ] {_SHORT_CRITERION}\n"
_OPEN_BLOCKER = {"number": 7, "state": "open", "repository_url": "https://api.github.com/repos/owner/repo"}


@dataclass
class FakeGh:
    issue: dict[str, Any] = field(default_factory=lambda: {"state": "OPEN", "title": _TITLE, "body": _BODY})
    blockers: list[dict[str, Any]] = field(default_factory=list)
    unreachable: bool = False
    calls: list[list[str]] = field(default_factory=list)

    def __call__(self, argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        if self.unreachable:
            return subprocess.CompletedProcess(argv, 1, "", "connection refused")
        if argv[1:3] == ["issue", "view"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.issue), "")
        return subprocess.CompletedProcess(argv, 0, json.dumps(self.blockers), "")


@pytest.fixture
def worktree(tmp_path: Path) -> Path:
    repo = tmp_path / "worktree"
    (repo / "pkg").mkdir(parents=True)
    (repo / _TRACKED_FILE).write_text("VALUE = 1\n", encoding="utf-8")
    run_git(["init", "-q"], cwd=str(repo))
    run_git(["add", _TRACKED_FILE], cwd=str(repo))
    return repo


def _job(tmp_path: Path, kind: str = "draft_intent", card_id: str = "4242") -> dict[str, Any]:
    writable = [str(tmp_path / "intent-4242.json"), str(tmp_path / "intent-coverage-4242.json")]
    return {
        "kind": kind,
        "card_id": card_id,
        "slot_id": "slot-1",
        "agent": "agent-1",
        "model": "model-1",
        "payload": {"target_access": "read_only", "writable_paths": writable},
    }


def _run(job: dict[str, Any], worktree: Path, gh: FakeGh) -> WorkerResult:
    issues = GitHubIssues(str(worktree), run=gh, which=lambda _name: "/usr/bin/gh")
    return run_job(job, DraftTarget(str(worktree), issues))


def _writable(job: dict[str, Any]) -> list[Path]:
    return [Path(path) for path in job["payload"]["writable_paths"]]


def test_a_draft_job_writes_the_intent_then_the_coverage_record(tmp_path: Path, worktree: Path) -> None:
    job = _job(tmp_path)
    result = _run(job, worktree, FakeGh())
    assert result == WorkerResult(True, "drafted on agent-1/model-1", job["payload"]["writable_paths"])
    intent_path, coverage_path = _writable(job)
    intent = json.loads(intent_path.read_text(encoding="utf-8"))
    assert len(intent["slug"]) <= 32
    assert re.fullmatch(r"[a-z0-9-]+", intent["slug"])
    assert intent["slug"].startswith("card-4242")
    assert intent["target_branch"] == "main"
    assert intent["description"] == f"{_TITLE} {intent_refresh.SELF_EXPLAINING_SENTENCE}"
    assert intent["required_files"] == intent["scope"] == [_TRACKED_FILE]
    assert intent["out_of_scope"] == []
    assert intent["acceptance_criteria"] == [_SHORT_CRITERION, _LONG_CRITERION]
    assert SELF_EXPLAINING_SENTENCE in intent["goal"]
    assert intent_refresh.SELF_EXPLAINING_SENTENCE in intent["goal"]
    assert intent_refresh.goal_states_self_explaining_code(intent["goal"])
    assert _SHORT_CRITERION in intent["goal"] and _LONG_CRITERION in intent["goal"]
    assert "maintainer_instruction" not in intent
    assert {"assumptions", "assumption_validation", "assumption_risk"} <= intent.keys()
    coverage = json.loads(coverage_path.read_text(encoding="utf-8"))
    assert coverage == {
        _SHORT_CRITERION: _SHORT_CRITERION,
        _LONG_CRITERION: _LONG_CRITERION,
        _LONG_CRITERION[:80]: _LONG_CRITERION,
        "excluded": {},
    }


def test_the_slug_is_cut_to_32_characters_without_a_trailing_dash(tmp_path: Path, worktree: Path) -> None:
    gh = FakeGh(issue={"state": "OPEN", "title": "Aaaa " + "b" * 16 + " cc", "body": _BODY})
    job = _job(tmp_path)
    _run(job, worktree, gh)
    intent = json.loads(_writable(job)[0].read_text(encoding="utf-8"))
    assert intent["slug"] == "card-4242-aaaa-" + "b" * 16


@pytest.mark.parametrize(
    ("gh", "cause"),
    [
        (FakeGh(unreachable=True), "could not be read"),
        (FakeGh(issue={"state": "CLOSED", "title": _TITLE, "body": _BODY}), "is closed"),
        (FakeGh(blockers=[_OPEN_BLOCKER]), "is blocked by open owner/repo#7"),
        (FakeGh(issue={"state": "OPEN", "title": _TITLE, "body": _TICKED_BODY}), "no unticked acceptance checkbox"),
        (FakeGh(issue={"state": "OPEN", "title": _TITLE, "body": _UNTRACKED_BODY}), "names no tracked file"),
    ],
)
def test_an_issue_that_cannot_be_drafted_writes_no_file(tmp_path: Path, worktree: Path, gh: FakeGh, cause: str) -> None:
    job = _job(tmp_path)
    result = _run(job, worktree, gh)
    assert not result.ok
    assert cause in result.detail
    assert "\n" not in result.detail
    assert result.written_paths == []
    assert not any(path.exists() for path in _writable(job))


def test_a_card_id_without_an_issue_number_is_refused_before_gh_is_called(tmp_path: Path, worktree: Path) -> None:
    gh = FakeGh()
    job = _job(tmp_path, card_id="abc")
    result = _run(job, worktree, gh)
    assert result == WorkerResult(False, "card id abc ends in no issue number")
    assert gh.calls == []
    assert not any(path.exists() for path in _writable(job))


@pytest.mark.parametrize("kind", ["verify_acceptance", "diagnose_halt", "mystery"])
def test_every_other_job_kind_is_unsupported(tmp_path: Path, worktree: Path, kind: str) -> None:
    gh = FakeGh()
    job = _job(tmp_path, kind=kind)
    result = _run(job, worktree, gh)
    assert result == WorkerResult(False, f"unsupported job kind {kind}: the built-in worker only drafts intents")
    assert gh.calls == []
    assert not any(path.exists() for path in _writable(job))


def _main_result(tmp_path: Path, job_text: str) -> dict[str, Any]:
    job_file, result_file = tmp_path / "job.json", tmp_path / "result.json"
    job_file.write_text(job_text, encoding="utf-8")
    argv = ["--target-worktree", str(tmp_path / "worktree"), str(job_file), str(result_file)]
    assert main(argv) == 0
    return json.loads(result_file.read_text(encoding="utf-8"))


def _assert_result_shape(result: dict[str, Any]) -> None:
    assert set(result) == {"ok", "detail", "written_paths"}
    assert isinstance(result["ok"], bool) and isinstance(result["detail"], str)
    assert isinstance(result["written_paths"], list)


def test_main_writes_a_refusal_for_a_card_id_without_an_issue_number(tmp_path: Path, worktree: Path) -> None:
    result = _main_result(tmp_path, json.dumps(_job(tmp_path, card_id="abc")))
    _assert_result_shape(result)
    assert result == {"ok": False, "detail": "card id abc ends in no issue number", "written_paths": []}


@pytest.mark.parametrize(
    ("job_text", "cause"),
    [
        ("not json", "could not be read"),
        ("[1, 2]", "holds no JSON object"),
        (json.dumps({"kind": "draft_intent", "card_id": "4242", "payload": {}}), "no two writable paths"),
        (json.dumps({"kind": "draft_intent", "payload": {"writable_paths": ["only-one"]}}), "no two writable paths"),
    ],
)
def test_main_always_writes_a_well_formed_result(tmp_path: Path, job_text: str, cause: str) -> None:
    result = _main_result(tmp_path, job_text)
    _assert_result_shape(result)
    assert result["ok"] is False
    assert cause in result["detail"]
    assert result["written_paths"] == []
