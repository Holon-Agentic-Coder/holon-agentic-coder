from __future__ import annotations

import argparse
import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import intent_refresh
from sandbox_executor.cli.commands import launch_check
from sandbox_executor.cli.commands._flow_issue_coverage import refuse_uncovered_issue
from sandbox_executor.cli.main import build_parser
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow.github.issues import GitHubIssues
from sandbox_executor.git_repository import run_git
from sandbox_executor.orchestration import issue_coverage
from sandbox_executor.orchestration.issue_coverage import FULL_SUITE_DECLARED_DEFERRED
from sandbox_executor.orchestration.slot_card_launcher import CardFlowLauncher, FlowTarget
from sandbox_executor.orchestration.slot_readiness_check import HolonLaunchCheck
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.work_queue import WorkEntry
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
_CARD_REPO = "owner/repo"
_CARD_ENTRY = WorkEntry(entry_id="4242", pick_class="launch_ready")
_CARD_SLOT = SlotRow("slot-1", "agent-1", "model-1", "local", (), True)
_FAILING_FULL_SUITE = {"base_sha": "abc1234", "exit_code": 1, "failed": 0, "passed": 12}
_FAILING_FIELD_ERROR = "full_suite.exit_code must be 0, got 1"


@dataclass
class FakeGh:
    issue: dict[str, Any] = field(default_factory=lambda: {"state": "OPEN", "title": _TITLE, "body": _BODY})
    blockers: list[dict[str, Any]] = field(default_factory=list)
    unreachable: bool = False
    malformed_answer: str = ""
    calls: list[list[str]] = field(default_factory=list)

    def __call__(self, argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        if self.unreachable:
            return subprocess.CompletedProcess(argv, 1, "", "connection refused")
        if argv[1:3] == ["issue", "view"]:
            return subprocess.CompletedProcess(argv, 0, self.malformed_answer or json.dumps(self.issue), "")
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
        "full_suite": FULL_SUITE_DECLARED_DEFERRED,
    }


class _IssueReads:
    def __init__(self) -> None:
        self.refs: list[str] = []

    def __call__(self, ref: str) -> str:
        self.refs.append(ref)
        return _BODY


@pytest.fixture
def issue_reads(monkeypatch: pytest.MonkeyPatch) -> _IssueReads:
    reads = _IssueReads()
    monkeypatch.setattr(issue_coverage, "fetch_issue_markdown", reads)
    return reads


def _launch_check_never_runs(argv: object) -> subprocess.CompletedProcess[str]:
    raise AssertionError(f"the readiness check ran {argv}")


def _readiness_and_launch_argvs(job: dict[str, Any], worktree: Path) -> tuple[list[str], list[str]]:
    intent_path, coverage_path = job["payload"]["writable_paths"]
    flow_state_dir = worktree / "flow-state"
    flow_target = FlowTarget(worktree, flow_state_dir, lambda _intent: flow_state_dir / "state.json")
    readiness = HolonLaunchCheck(
        _launch_check_never_runs, worktree, lambda _entry: (intent_path, coverage_path), repo=_CARD_REPO
    )
    launcher = CardFlowLauncher(
        flow_target, lambda _entry: (intent_path, coverage_path), _CARD_REPO, worktree / "slot-state"
    )
    launch_argv = launcher.flow_argv(_CARD_SLOT, _CARD_ENTRY, Path(intent_path), coverage_path)
    return readiness.argv(_CARD_ENTRY), launch_argv


def _parsed(argv: list[str]) -> argparse.Namespace:
    assert argv[0] == "holon"
    return build_parser().parse_args(argv[1:])


def _launch_refusal(launch_argv: list[str]) -> str | None:
    try:
        refuse_uncovered_issue(_parsed(launch_argv), None)
    except CliRefusal as refused:
        return refused.message
    return None


def test_the_drafted_coverage_record_passes_the_readiness_arguments_and_the_launch_arguments(
    tmp_path: Path, worktree: Path, issue_reads: _IssueReads
) -> None:
    job = _job(tmp_path)
    assert _run(job, worktree, FakeGh()).ok
    coverage_path = job["payload"]["writable_paths"][1]
    readiness_argv, launch_argv = _readiness_and_launch_argvs(job, worktree)
    assert readiness_argv[readiness_argv.index("--coverage") + 1] == coverage_path
    assert launch_argv[launch_argv.index("--coverage") + 1] == coverage_path
    assert "--full-suite" not in launch_argv
    assert launch_check._issue_coverage_errors(_parsed(readiness_argv)) == []
    assert _launch_refusal(launch_argv) is None
    assert issue_reads.refs == [f"{_CARD_REPO}#4242", f"{_CARD_REPO}#4242"]


def test_a_failing_run_in_the_drafted_record_is_refused_by_the_readiness_and_the_launch_arguments(
    tmp_path: Path, worktree: Path, issue_reads: _IssueReads
) -> None:
    job = _job(tmp_path)
    assert _run(job, worktree, FakeGh()).ok
    coverage_path = _writable(job)[1]
    drafted = json.loads(coverage_path.read_text(encoding="utf-8"))
    coverage_path.write_text(json.dumps({**drafted, "full_suite": _FAILING_FULL_SUITE}), encoding="utf-8")
    readiness_argv, launch_argv = _readiness_and_launch_argvs(job, worktree)
    assert launch_check._issue_coverage_errors(_parsed(readiness_argv)) == [_FAILING_FIELD_ERROR]
    launch_refusal = _launch_refusal(launch_argv)
    assert launch_refusal is not None
    assert launch_refusal.endswith(f"coverage gaps:\n  {_FAILING_FIELD_ERROR}")
    assert len(issue_reads.refs) == 2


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


@pytest.mark.parametrize("kind", ["diagnose_halt", "mystery"])
def test_every_other_job_kind_is_unsupported(tmp_path: Path, worktree: Path, kind: str) -> None:
    gh = FakeGh()
    job = _job(tmp_path, kind=kind)
    result = _run(job, worktree, gh)
    cause = f"unsupported job kind {kind}: the built-in worker drafts intents and verifies acceptance"
    assert result == WorkerResult(False, cause)
    assert gh.calls == []
    assert not any(path.exists() for path in _writable(job))


def _issue(body: str, *comments: str) -> dict[str, Any]:
    return {"body": body, "comments": [{"body": comment} for comment in comments]}


def test_ticked_criteria_in_body_and_comments_are_verified_with_one_issue_read(tmp_path: Path, worktree: Path) -> None:
    gh = FakeGh(issue=_issue("- [x] first\n- plain bullet\n", "1. [X] second\n", "+ [x] third\n"))
    result = _run(_job(tmp_path, "verify_acceptance"), worktree, gh)
    assert result == WorkerResult(True, "GitHub issue #4242 has no unticked acceptance criterion")
    assert [argv[1:] for argv in gh.calls] == [["issue", "view", "4242", "--json", "body,comments"]]


def test_an_issue_without_checkboxes_is_verified(tmp_path: Path, worktree: Path) -> None:
    assert _run(_job(tmp_path, "verify_acceptance"), worktree, FakeGh(issue=_issue("", "looks good"))).ok


@pytest.mark.parametrize(
    "line",
    [
        "- [ ] open item",
        "* [ ] open item",
        "+ [ ] open item",
        "1. [ ] open item",
        "2) [ ] open item",
        "\t- [ ] open item",
        "> - [ ] open item",
        "> [!NOTE]\n> - [ ] open item",
        ">> 1. [ ] open item",
        "> + [ ] open item",
        "1. - [ ] open item",
        "- + [ ] open item",
        "- > - [ ] open item",
        "-\n [ ] open item",
        "1.\n   [ ] open item",
        "> -\n>   [ ] open item",
    ],
)
@pytest.mark.parametrize("in_comment", [False, True])
def test_an_unticked_criterion_is_refused_and_named(
    tmp_path: Path, worktree: Path, line: str, in_comment: bool
) -> None:
    texts = ("- [x] done\n", line) if in_comment else (line, "- [x] done\n")
    result = _run(_job(tmp_path, "verify_acceptance"), worktree, FakeGh(issue=_issue(*texts)))
    assert result == WorkerResult(False, "GitHub issue #4242 has unticked acceptance criteria: open item")


def test_every_unticked_criterion_is_named_on_one_line(tmp_path: Path, worktree: Path) -> None:
    result = _run(
        _job(tmp_path, "verify_acceptance"),
        worktree,
        FakeGh(issue=_issue("- [ ] first\n- [x] done\n- [ ]\n-\n  [ ]\n", "- [ ] second\n")),
    )
    assert not result.ok
    assert result.detail.endswith("criteria: first; unnamed criterion; unnamed criterion; second")


@pytest.mark.parametrize(
    ("texts", "ok"),
    [
        (("```\n- [ ] sample\n```\n", "~~~\n```\n- [ ] sample\n~~~\n"), True),
        (("```\n- [ ] sample\n```\n- [ ] real\n",), False),
        (("```\n```text\n- [ ] sample\n```\n- [ ] real\n",), False),
        (("```\nopen\n", "- [ ] real\n"), False),
        (("```\n- [ ] real\n",), False),
        (("```\n- [x] done\n",), True),
        (("* * *\n  ```\n  - [ ] sample\n```\n- [ ] real\n",), False),
        (("- - -\n  ```\n  - [ ] sample\n```\n- [ ] real\n```\ncode\n```\n",), False),
        (("- step\nwrapped\n  ```\n  code\n- [ ] real\n",), False),
        (("- step\nwrapped\n  ```\n  code\n- [ ] real\n```\ncode\n```\n",), False),
        (("1. step\nwrapped\n   ```\n   code\n     ```\n- [ ] real\n",), False),
        (("- step\nwrapped\n  ```\n  code\n- [ ] real\n```bash\ncode\n```\n",), False),
        (("1. step\nwrapped\n   ```\n   code\n     ```\n- [ ] real\n```bash\ncode\n```\n",), False),
        (("- step\nwrapped\n  ```\n  code\n- [ ] real\n- step\nwrapped\n  ```\n  code\n",), False),
        (("- step\nwrapped\n  ```\n  - [ ] sample\n  ```\n- [ ] real\n",), False),
        (("- step\nwrapped\n  ```\n  - [ ] sample\n  ```\n",), True),
        (("- step\n  ===\ntext\n  ```\n  - [ ] sample\n```\n- [ ] real\n",), False),
        (("- step\n# head\n  ```\n  - [ ] sample\n```\n- [ ] real\n",), False),
        (("<p>\n\n  ```\ncode\n- [ ] real\n  ```\n",), False),
        (("- step\n<https://e.co> wraps\n  ```\n  code\n     ```\n  - [ ] real\n  ```bash\n  code\n  ```\n",), False),
        (("- step\n<b>wraps</b>\n  ```\n  code\n     ```\n  - [ ] real\n  ```bash\n  code\n  ```\n",), False),
        (("<div>\n```\n\n- [ ] real\n\n```bash\ncode\n```\n",), False),
        (("- <div>\n  ```\n\n  - [ ] real\n\n  ```bash\n  code\n  ```\n",), False),
        (("```\n<b>\n- [ ] sample\n```\n<b>text</b>\n- [ ] real\n",), False),
        (("1. ```bash\n   - [ ] sample\n   ```\n- [ ] real\n",), False),
        (("- - ~~~\n    - [ ] sample\n    ~~~\n- [ ] real\n",), False),
        (("-\t```\n\t- [ ] sample\n\t```\n- [ ] real\n",), False),
        (("1. ```bash\n   - [ ] sample\n\n- [ ] real\n",), False),
        (("- step\n  ```bash\n  - [ ] sample\n- [ ] real\n",), False),
        (("1. step\n   ```\n   - [ ] sample\n    ```\n2. [ ] real\n",), False),
        (("10. step\n    ```\n    - [ ] sample\n    ```\n",), True),
        (("```cmd``` runs it\n- [ ] real\n",), False),
        (("- ```cmd``` runs it\n- [ ] real\n",), False),
        (("~~~ `info`\n- [ ] sample\n~~~\n- [ ] real\n",), False),
        (("    ```\n- [ ] real\n",), False),
        (("> ```\n> code\n> ```\n> - [ ] real\n",), False),
        (("> ```\n> code\n\n- [ ] real\n",), False),
        (("```\n> - [ ] sample\n1. - [ ] sample\n```\n", "[ ](https://e.co) sample\n"), True),
        (("-\n  ```\n  code\n     ```\n  - [ ] real\n  ```bash\n  code\n  ```\n",), False),
        (("-\n  ```\n  - [ ] sample\n  ```\n", "-\n  ```\n  [ ] sample\n  ```\n-\n  [x] done\n"), True),
        (("-\n\n  ```\n  code\n```\n- [ ] real\n```bash\ncode\n```\n",), False),
        (("- step\n  -\n\n    ```\n    code\n  ```\n  - [ ] real\n  ```bash\n  code\n  ```\n",), False),
        (("text\n-\n  ```\n  code\n```\n- [ ] real\n```bash\ncode\n```\n",), False),
        (("text\n*\n  ```\n  code\n```\n- [ ] real\n```bash\ncode\n```\n",), False),
        (("text\n1.\n   ```\n   code\n```\n- [ ] real\n```bash\ncode\n```\n",), False),
        (("text\n2. more\n   ```\n   code\n```\n- [ ] real\n```bash\ncode\n```\n",), False),
        (("text\u2028```\n- [ ] real\n```\n",), False),
        (("text\v```\n- [ ] real\n```\n",), False),
        (("| a |\n| - |\n2. b\n   ```\n   code\n      ```\n   - [ ] real\n   ```bash\n   code\n   ```\n",), False),
        (("a | b\n:-|-:\n-\n  ```\n  code\n     ```\n  - [ ] real\n  ```bash\n  code\n  ```\n",), False),
        (("a | b\n-|-\n==\nc\n2. d\n   ```\n   e\n      ```\n   - [ ] real\n   ```bash\n   f\n   ```\n",), False),
        (("- | a |\n  | - |\nleft\n  ```\n  code\n```\n- [ ] real\n```bash\ncode\n```\n",), False),
        (("a|b\n-|-\n5 | 6\n```\n- [ ] sample\n```\n", "a | b\n-|-\n\n2. c\n   ```\n   - [ ] sample\n   ```\n"), True),
        (("- | a |\n  | - |\n- step\n  ```\n  - [ ] sample\n  ```\n",), True),
        (("```\r\n- [ ] sample\r\n```\r\n- [ ] real\r\n",), False),
        (("```\n```\u00a0\n```\n- [ ] real\n```\n",), False),
    ],
)
def test_only_unticked_boxes_outside_a_fence_count(
    tmp_path: Path, worktree: Path, texts: tuple[str, ...], ok: bool
) -> None:
    result = _run(_job(tmp_path, "verify_acceptance"), worktree, FakeGh(issue=_issue(*texts)))
    assert result.ok is ok
    assert "sample" not in result.detail
    assert ok or result.detail.endswith("criteria: real")


@pytest.mark.parametrize(("body", "ok"), [("- [x] done\n", True), ("- [ ] open\n", False)])
def test_a_closed_issue_is_judged_by_the_same_rule(tmp_path: Path, worktree: Path, body: str, ok: bool) -> None:
    gh = FakeGh(issue={"state": "CLOSED", **_issue(body)})
    assert _run(_job(tmp_path, "verify_acceptance"), worktree, gh).ok is ok


@pytest.mark.parametrize(
    "gh",
    [
        FakeGh(unreachable=True),
        FakeGh(malformed_answer="not json"),
        FakeGh(issue={"comments": []}),
        FakeGh(issue={"body": None, "comments": []}),
        FakeGh(issue={"body": "- [x] done"}),
        FakeGh(issue={"body": "- [x] done", "comments": {}}),
        FakeGh(issue={"body": "- [x] done", "comments": ["text"]}),
        FakeGh(issue={"body": "- [x] done", "comments": [{"body": "- [x] done"}, {}]}),
    ],
)
def test_an_issue_that_cannot_be_read_in_full_is_refused(tmp_path: Path, worktree: Path, gh: FakeGh) -> None:
    assert _run(_job(tmp_path, "verify_acceptance"), worktree, gh) == WorkerResult(
        False, "GitHub issue #4242 could not be read"
    )


@pytest.mark.parametrize(
    "card_id", ["acceptance:slot-1", "resume:slot-1", "abc", "", "0", "042", "42\n", "\u0664\u0662"]
)
def test_a_card_id_that_names_no_issue_is_refused_without_reading_one(
    tmp_path: Path, worktree: Path, card_id: str
) -> None:
    gh = FakeGh(issue=_issue("- [x] done\n"))
    result = _run(_job(tmp_path, "verify_acceptance", card_id), worktree, gh)
    assert not result.ok
    assert "names no issue" in result.detail
    assert gh.calls == []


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
