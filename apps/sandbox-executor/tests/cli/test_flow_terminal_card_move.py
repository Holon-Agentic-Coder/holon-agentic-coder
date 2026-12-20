from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.cli.commands import _flow_terminal as terminal_mod
from sandbox_executor.cli.commands._flow_terminal import apply_terminal_gate
from sandbox_executor.cli.commands._flow_terminal_card_move import move_card_to_in_review
from sandbox_executor.cli.commands._flow_terminal_gate import GateSeams, TerminalVerdict
from sandbox_executor.flow.calibrate_staleness import HeadMoveCheck
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.adapter import GitHubAdapter

EXECUTION_BRANCH = "I-1797805994-hac-terminal-move-in-review/P-1/E-1/_"
CALIBRATION_PATH = "plans/I-1797805994-hac-terminal-move-in-review/P-1/P-1_calibration.md"
PASSING_CHECKS = json.dumps([{"name": "tests", "bucket": "pass", "state": "SUCCESS"}])
FAKE_TOKEN = "ghp_1234567890abcdef1234567890abcdef1234"
BOARD_PAYLOAD = {
    "data": {
        "repository": {
            "issue": {"projectItems": {"nodes": [{"id": "PVTI_item1", "project": {"number": 2}}]}},
            "owner": {
                "projectV2": {
                    "id": "PVT_proj2",
                    "field": {
                        "id": "PVTSSF_status",
                        "options": [
                            {"id": "opt_in_progress", "name": "In progress"},
                            {"id": "opt_in_review", "name": "In review"},
                        ],
                    },
                }
            },
        }
    }
}


class CardMoveFakeGh:
    def __init__(
        self,
        *,
        issue_body: str = "- [ ] Update `src/feature.py`\n",
        mergeable: str = "MERGEABLE",
        merge_state: str = "CLEAN",
        pr_comment_fail: bool = False,
        graphql_error: str | None = None,
    ) -> None:
        self.calls: list[list[str]] = []
        self.mutations: list[list[str]] = []
        self.issue_body = issue_body
        self.issue_comments: list[dict[str, Any]] = []
        self.mergeable = mergeable
        self.merge_state = merge_state
        self.pr_comment_fail = pr_comment_fail
        self.graphql_error = graphql_error

    def __call__(self, cmd: list[str], **_kwargs: Any) -> SimpleNamespace:
        self.calls.append(list(cmd))
        args = cmd[1:]
        key = " ".join(args[:2])
        handlers = {
            "pr view": self._handle_pr_view,
            "pr diff": self._handle_pr_diff,
            "pr checks": lambda _a: SimpleNamespace(returncode=0, stdout=PASSING_CHECKS, stderr=""),
            "pr comment": self._handle_pr_comment,
            "pr edit": lambda _a: SimpleNamespace(returncode=0, stdout="", stderr=""),
            "issue view": self._handle_issue_view,
            "issue edit": self._handle_issue_edit,
            "issue comment": self._handle_issue_comment,
            "repo view": self._handle_repo_view,
            "api graphql": self._handle_graphql,
        }
        if key in handlers:
            return handlers[key](args)
        raise AssertionError(f"unexpected gh argv {cmd}")

    def _handle_pr_view(self, args: list[str]) -> SimpleNamespace:
        if "--json" in args and args[args.index("--json") + 1] == "body":
            return SimpleNamespace(returncode=0, stdout=json.dumps({"body": "Closes #1843\n"}), stderr="")
        payload = {
            "number": 42,
            "state": "OPEN",
            "isDraft": False,
            "headRefOid": "abc1234",
            "baseRefName": "main",
            "mergeable": self.mergeable,
            "mergeStateStatus": self.merge_state,
            "comments": [],
        }
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    def _handle_pr_diff(self, _args: list[str]) -> SimpleNamespace:
        return SimpleNamespace(returncode=0, stdout=f"{CALIBRATION_PATH}\nsrc/feature.py\n", stderr="")

    def _handle_pr_comment(self, _args: list[str]) -> SimpleNamespace:
        if self.pr_comment_fail:
            return SimpleNamespace(returncode=1, stdout="", stderr="comment post failed")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def _handle_issue_view(self, _args: list[str]) -> SimpleNamespace:
        payload = {"body": self.issue_body, "comments": self.issue_comments}
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    def _handle_issue_edit(self, args: list[str]) -> SimpleNamespace:
        self.issue_body = args[args.index("--body") + 1]
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def _handle_issue_comment(self, args: list[str]) -> SimpleNamespace:
        self.issue_comments.append({"id": 100, "body": args[args.index("--body") + 1]})
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def _handle_repo_view(self, _args: list[str]) -> SimpleNamespace:
        payload = {"owner": {"login": "holon-org"}, "name": "holon-repo"}
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    def _handle_graphql(self, args: list[str]) -> SimpleNamespace:
        if self.graphql_error is not None:
            return SimpleNamespace(returncode=1, stdout="", stderr=self.graphql_error)
        if any("updateProjectV2ItemFieldValue" in arg for arg in args):
            self.mutations.append(list(args))
            payload = {"data": {"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": "PVTI_item1"}}}}
            return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")
        return SimpleNamespace(returncode=0, stdout=json.dumps(BOARD_PAYLOAD), stderr="")

    def subcommands(self) -> list[str]:
        return [" ".join(call[1:3]) for call in self.calls]


def _make_context(
    tmp_path: Path, *, work_item: int | None = 1843, closing_issue: str | None = None
) -> FlowContext:
    intent: dict[str, Any] = {"slug": "demo-card-move"}
    if work_item is not None:
        intent["work_item"] = work_item
    return FlowContext(
        target_worktree=str(tmp_path),
        intent_data=intent,
        execution_branch=EXECUTION_BRANCH,
        closing_issue=closing_issue,
        token_reduce=False,
    )


def _wire_gate(monkeypatch: pytest.MonkeyPatch, gh: CardMoveFakeGh) -> None:
    seams = GateSeams(
        adapter=GitHubAdapter(repo_dir="/repo", run=gh, which=lambda _: "/usr/bin/gh"),
        read_carried_report=lambda _repo, sha, _path: f"- **Evaluated Commit SHA:** {sha}\n",
        head_move_rule=lambda _repo, ev, head, _base: HeadMoveCheck(False, ev, head),
    )
    monkeypatch.setattr(terminal_mod, "_gate_seams", lambda _ctx: seams)
    monkeypatch.setattr(terminal_mod, "send_completion_notice", lambda _slug, _pr: None)


def test_all_boxes_met_reports_ready_and_moves_card_to_in_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = CardMoveFakeGh()
    _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}

    exit_code = apply_terminal_gate(_make_context(tmp_path), 0, result)

    assert exit_code == 0
    assert len(gh.mutations) == 1
    assert "option=opt_in_review" in gh.mutations[0]
    assert "project=PVT_proj2" in gh.mutations[0]
    assert "item=PVTI_item1" in gh.mutations[0]
    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    assert state["status"] == "ready"
    assert state["card_move"] == {"moved": True, "issue_number": 1843, "column": "In review"}


def test_unmet_acceptance_box_returns_one_without_moving_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = CardMoveFakeGh(issue_body="- [ ] Add `src/missing.py`\n")
    _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}

    exit_code = apply_terminal_gate(_make_context(tmp_path), 0, result)

    assert exit_code == 1
    assert "repo view" not in gh.subcommands()
    assert "api graphql" not in gh.subcommands()
    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    assert "card_move" not in state


def test_not_ready_verdict_returns_one_without_moving_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = CardMoveFakeGh(mergeable="CONFLICTING", merge_state="DIRTY")
    _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}

    exit_code = apply_terminal_gate(_make_context(tmp_path), 0, result)

    assert exit_code == 1
    assert "repo view" not in gh.subcommands()
    assert "api graphql" not in gh.subcommands()
    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    assert "card_move" not in state


def test_no_linked_issue_skips_card_move_without_crashing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = CardMoveFakeGh()
    adapter = GitHubAdapter(repo_dir="/repo", run=gh, which=lambda _: "/usr/bin/gh")
    ctx = _make_context(tmp_path, work_item=None)

    assert move_card_to_in_review(adapter, ctx) == {"moved": False, "reason": "no_linked_issue"}
    assert gh.calls == []

    _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}
    assert apply_terminal_gate(ctx, 0, result) == 0
    assert "repo view" not in gh.subcommands()
    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    assert "card_move" not in state


def test_github_unavailable_records_reason_without_crashing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = CardMoveFakeGh()
    adapter = GitHubAdapter(repo_dir="/repo", run=gh, which=lambda _: None)
    ctx = _make_context(tmp_path)

    assert move_card_to_in_review(adapter, ctx) == {
        "moved": False,
        "issue_number": 1843,
        "reason": "github_unavailable",
    }
    assert gh.calls == []

    verdict = TerminalVerdict(
        ready=True,
        pr_number="42",
        head_sha="abc1234",
        comments=({"body": "<!-- holon-pr-ready:abc1234 -->"},),
    )
    monkeypatch.setattr(terminal_mod, "_gate_seams", lambda _ctx: GateSeams(adapter=adapter))
    monkeypatch.setattr(terminal_mod, "evaluate_terminal_gate", lambda *_a: verdict)
    monkeypatch.setattr(
        terminal_mod, "verify_and_sync_acceptance", lambda *_a: {"checked": False, "all_met": True, "boxes": []}
    )
    monkeypatch.setattr(terminal_mod, "send_completion_notice", lambda _slug, _pr: None)

    result: dict[str, Any] = {}
    assert apply_terminal_gate(ctx, 0, result) == 0
    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    assert state["card_move"] == {"moved": False, "issue_number": 1843, "reason": "github_unavailable"}


def test_card_move_error_redacts_secrets_warns_and_exits_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = CardMoveFakeGh(graphql_error=f"auth failed with token {FAKE_TOKEN}")
    _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}

    exit_code = apply_terminal_gate(_make_context(tmp_path), 0, result)

    assert exit_code == 0
    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    card_move = state["card_move"]
    assert card_move["moved"] is False
    assert card_move["issue_number"] == 1843
    assert card_move["column"] == "In review"
    assert FAKE_TOKEN not in card_move["error"]
    stderr = capsys.readouterr().err
    assert "WARNING:" in stderr
    assert FAKE_TOKEN not in stderr


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(OSError(f"spawn failed {FAKE_TOKEN}"), id="os-error"),
        pytest.param(subprocess.SubprocessError(f"proc failed {FAKE_TOKEN}"), id="subprocess-error"),
    ],
)
def test_os_and_subprocess_errors_return_redacted_error_dict(tmp_path: Path, exc: Exception) -> None:
    def _failing_run(_cmd: list[str], **_kwargs: Any) -> SimpleNamespace:
        raise exc

    adapter = GitHubAdapter(repo_dir="/repo", run=_failing_run, which=lambda _: "/usr/bin/gh")
    outcome = move_card_to_in_review(adapter, _make_context(tmp_path))

    assert outcome["moved"] is False
    assert outcome["issue_number"] == 1843
    assert outcome["column"] == "In review"
    assert FAKE_TOKEN not in outcome["error"]


def test_comment_error_is_preserved_alongside_card_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = CardMoveFakeGh(pr_comment_fail=True)
    _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}

    exit_code = apply_terminal_gate(_make_context(tmp_path), 0, result)

    assert exit_code == 0
    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    assert "comment_error" in state
    assert state["card_move"] == {"moved": True, "issue_number": 1843, "column": "In review"}
