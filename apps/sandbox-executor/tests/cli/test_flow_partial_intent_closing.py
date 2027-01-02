from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.cli.commands import _flow_terminal as terminal_mod
from sandbox_executor.cli.commands._flow_terminal import apply_terminal_gate
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.adapter import GitHubAdapter

pytestmark = pytest.mark.usefixtures("asked_criteria_recorded_met")

_EXECUTION_BRANCH = "I-1798731313-hac-refs-partial-intent/P-1/E-1/_"
_CALIBRATION_PATH = "plans/I-1798731313-hac-refs-partial-intent/P-1/P-1_calibration.md"
_PASSING_CHECKS = json.dumps([{"name": "tests", "bucket": "pass", "state": "SUCCESS"}])
_PR_URL = "https://github.com/holon-org/holon-repo/pull/42"
_CRITERION_INCLUDED = "Update `src/feature.py` with new handler"
_CRITERION_EXCLUDED = "Add `src/followup.py` for secondary path"


class _TerminalRecordingGh:
    def __init__(self, *, pr_body: str, issue_body: str, diff_paths: list[str]) -> None:
        self.calls: list[list[str]] = []
        self.pr_body = pr_body
        self.issue_body = issue_body
        self.diff_paths = list(diff_paths)
        self.issue_comments: list[dict[str, Any]] = []
        self.pr_comments: list[str] = []
        self._next_comment_id = 500

    def __call__(self, cmd: list[str], **_kwargs: Any) -> SimpleNamespace:
        self.calls.append(list(cmd))
        args = cmd[1:]
        handlers = {
            "pr view": self._pr_view,
            "pr diff": lambda _a: SimpleNamespace(returncode=0, stdout="\n".join(self.diff_paths) + "\n", stderr=""),
            "pr checks": lambda _a: SimpleNamespace(returncode=0, stdout=_PASSING_CHECKS, stderr=""),
            "pr comment": self._pr_comment,
            "pr edit": self._pr_edit,
            "issue view": self._issue_view,
            "issue edit": self._issue_edit,
            "issue comment": self._issue_comment,
        }
        key = " ".join(args[:2])
        if key not in handlers:
            raise AssertionError(f"unexpected gh argv {cmd}")
        return handlers[key](args)

    def _pr_view(self, args: list[str]) -> SimpleNamespace:
        fields = args[args.index("--json") + 1] if "--json" in args else ""
        if fields == "body":
            return SimpleNamespace(returncode=0, stdout=json.dumps({"body": self.pr_body}), stderr="")
        payload = {
            "number": 42,
            "state": "OPEN",
            "isDraft": False,
            "headRefOid": "abc1234",
            "baseRefName": "main",
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "comments": [],
            "url": _PR_URL,
        }
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    def _pr_comment(self, args: list[str]) -> SimpleNamespace:
        self.pr_comments.append(args[args.index("--body") + 1])
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def _pr_edit(self, args: list[str]) -> SimpleNamespace:
        self.pr_body = args[args.index("--body") + 1]
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def _issue_view(self, _args: list[str]) -> SimpleNamespace:
        payload = {"body": self.issue_body, "comments": self.issue_comments}
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    def _issue_edit(self, args: list[str]) -> SimpleNamespace:
        self.issue_body = args[args.index("--body") + 1]
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def _issue_comment(self, args: list[str]) -> SimpleNamespace:
        self._next_comment_id += 1
        self.issue_comments.append({"id": self._next_comment_id, "body": args[args.index("--body") + 1]})
        return SimpleNamespace(returncode=0, stdout="", stderr="")


def _make_context(tmp_path: Path, *, acceptance_criteria: list[str]) -> FlowContext:
    return FlowContext(
        target_worktree=str(tmp_path),
        intent_data={
            "slug": "hac-refs-partial-intent",
            "work_item": 1958,
            "acceptance_criteria": acceptance_criteria,
        },
        execution_branch=_EXECUTION_BRANCH,
        token_reduce=False,
    )


def test_terminal_gate_keeps_refs_and_reports_excluded_criterion_unmet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue_body = f"## Acceptance Criteria\n- [ ] {_CRITERION_INCLUDED}\n- [ ] {_CRITERION_EXCLUDED}\n"
    gh = _TerminalRecordingGh(
        pr_body="## Summary\n\nPartial slice.\n\n## Linked Issue\n\nRefs #1958\n",
        issue_body=issue_body,
        diff_paths=[_CALIBRATION_PATH, "src/feature.py"],
    )
    adapter = GitHubAdapter(repo_dir="/repo", run=gh)
    monkeypatch.setattr(terminal_mod, "GitHubAdapter", lambda _repo, _proxy: adapter)
    monkeypatch.setattr(terminal_mod, "send_completion_notice", lambda _slug, _pr: None)
    result: dict[str, Any] = {}

    exit_code = apply_terminal_gate(_make_context(tmp_path, acceptance_criteria=[_CRITERION_INCLUDED]), 0, result)

    assert exit_code == 0
    assert "Refs #1958" in gh.pr_body
    assert "Closes #1958" not in gh.pr_body
    assert f"- [x] {_CRITERION_INCLUDED}" in gh.issue_body
    assert f"- [ ] {_CRITERION_EXCLUDED}" in gh.issue_body
    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    verification = state["acceptance_verification"]
    assert verification["all_met"] is False
    assert _CRITERION_EXCLUDED in verification["unmet_boxes"]
    met_boxes = [box["text"] for box in verification["boxes"] if box.get("met")]
    assert _CRITERION_EXCLUDED not in met_boxes
    assert gh.issue_comments
    assert f"- unmet: {_CRITERION_EXCLUDED}" in gh.issue_comments[0]["body"]
    assert f"- met: {_CRITERION_EXCLUDED}" not in gh.issue_comments[0]["body"]


def test_terminal_gate_never_turns_hand_edited_refs_into_closes_even_when_all_criteria_met(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue_body = f"## Acceptance Criteria\n- [ ] {_CRITERION_INCLUDED}\n"
    gh = _TerminalRecordingGh(
        pr_body="## Summary\n\nHand edited.\n\n## Linked Issue\n\nRefs #1958\n",
        issue_body=issue_body,
        diff_paths=[_CALIBRATION_PATH, "src/feature.py"],
    )
    adapter = GitHubAdapter(repo_dir="/repo", run=gh)
    monkeypatch.setattr(terminal_mod, "GitHubAdapter", lambda _repo, _proxy: adapter)
    monkeypatch.setattr(terminal_mod, "send_completion_notice", lambda _slug, _pr: None)
    result: dict[str, Any] = {}

    exit_code = apply_terminal_gate(_make_context(tmp_path, acceptance_criteria=[_CRITERION_INCLUDED]), 0, result)

    assert exit_code == 0
    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    assert state["status"] == "ready"
    assert state["acceptance_verification"]["all_met"] is True
    assert "Refs #1958" in gh.pr_body
    assert "Closes #1958" not in gh.pr_body
    assert "holon-closes" not in gh.pr_body
