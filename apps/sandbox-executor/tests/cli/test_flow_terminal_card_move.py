from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple

import pytest
from sandbox_executor.cli.commands import _flow_terminal as terminal_mod
from sandbox_executor.cli.commands import _flow_terminal_acceptance as acceptance_mod
from sandbox_executor.cli.commands._flow_terminal import apply_terminal_gate
from sandbox_executor.cli.commands._flow_terminal_acceptance import verify_and_sync_acceptance
from sandbox_executor.cli.commands._flow_terminal_card_move import move_card_to_in_review
from sandbox_executor.cli.commands._flow_terminal_closing import (
    hold_closing_keyword,
    ready_comment_body,
    restore_closing_keyword,
)
from sandbox_executor.cli.commands._flow_terminal_gate import TerminalVerdict
from sandbox_executor.cli.commands._flow_terminal_record import recorded_verdicts
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.limit_wait import BEYOND_WINDOW, LIMIT_WAIT_KEY

pytestmark = pytest.mark.usefixtures("asked_criteria_recorded_met")

EXECUTION_BRANCH = "I-1797805994-hac-terminal-move-in-review/P-1/E-1/_"
CALIBRATION_PATH = "plans/I-1797805994-hac-terminal-move-in-review/P-1/P-1_calibration.md"
PASSING_CHECKS = json.dumps([{"name": "tests", "bucket": "pass", "state": "SUCCESS"}])
FAKE_TOKEN = "ghp_" + "a" * 36
END_OF_COMMAND = ""
PARTLY_MET_ISSUE_BODY = "- [ ] Update `src/feature.py`\n- [ ] Add `src/missing.py`\n"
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
        self.is_draft = False
        self.mergeable = mergeable
        self.merge_state = merge_state
        self.pr_comment_fail = pr_comment_fail
        self.graphql_error = graphql_error
        self.failing_commands: tuple[tuple[str, ...], ...] = ()
        self.merged_pull_requests: frozenset[str] = frozenset()
        self.pr_body = "Closes #1843\n"
        self.pr_comments: list[dict[str, Any]] = []
        self.issue_body_on_reread: str | None = None
        self._next_pr_comment_id = 900
        self.comment_body_on_reread: dict[str, str] = {}

    def __call__(self, cmd: list[str], **_kwargs: Any) -> SimpleNamespace:
        self.calls.append(list(cmd))
        args = cmd[1:]
        terminated = (*args, END_OF_COMMAND)
        if any(terminated[: len(command)] == command for command in self.failing_commands):
            return SimpleNamespace(returncode=1, stdout="", stderr="simulated command failure")
        key = " ".join(args[:2])
        handlers = {
            "pr view": self._handle_pr_view,
            "pr diff": lambda _a: SimpleNamespace(
                returncode=0, stdout=f"{CALIBRATION_PATH}\nsrc/feature.py\n", stderr=""
            ),
            "pr checks": lambda _a: SimpleNamespace(returncode=0, stdout=PASSING_CHECKS, stderr=""),
            "pr comment": self._handle_pr_comment,
            "pr edit": self._handle_pr_edit,
            "issue view": self._handle_issue_view,
            "issue edit": self._handle_issue_edit,
            "issue comment": self._handle_issue_comment,
            "repo view": self._handle_repo_view,
            "api graphql": self._handle_graphql,
            "api -X": self._handle_comment_patch,
        }
        if key in handlers:
            return handlers[key](args)
        if args[0] == "api" and len(args) == 2 and "issues/comments/" in args[1]:
            return self._handle_comment_get(args)
        raise AssertionError(f"unexpected gh argv {cmd}")

    def _handle_pr_view(self, args: list[str]) -> SimpleNamespace:
        if "--json" in args and args[args.index("--json") + 1] == "body":
            return SimpleNamespace(returncode=0, stdout=json.dumps({"body": self.pr_body}), stderr="")
        if args[2] in self.merged_pull_requests:
            return SimpleNamespace(returncode=0, stdout=json.dumps({"state": "MERGED"}), stderr="")
        payload = {
            "number": 42,
            "state": "OPEN",
            "isDraft": self.is_draft,
            "headRefOid": "abc1234",
            "baseRefName": "main",
            "mergeable": self.mergeable,
            "mergeStateStatus": self.merge_state,
            "comments": self.pr_comments,
            "url": "https://github.com/holon-org/holon-repo/pull/42",
        }
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    def _handle_pr_comment(self, args: list[str]) -> SimpleNamespace:
        if self.pr_comment_fail:
            return SimpleNamespace(returncode=1, stdout="", stderr="comment post failed")
        self._next_pr_comment_id += 1
        self.pr_comments.append({"id": self._next_pr_comment_id, "body": args[args.index("--body") + 1]})
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def _handle_comment_get(self, args: list[str]) -> SimpleNamespace:
        comment_id = args[1].rsplit("/", 1)[1]
        for comment in [*self.issue_comments, *self.pr_comments]:
            if str(comment["id"]) == comment_id:
                comment["body"] = self.comment_body_on_reread.get(comment_id, comment["body"])
                return SimpleNamespace(returncode=0, stdout=json.dumps({"body": comment["body"]}), stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="not found")

    def _handle_pr_edit(self, args: list[str]) -> SimpleNamespace:
        self.pr_body = args[args.index("--body") + 1]
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def _handle_issue_view(self, args: list[str]) -> SimpleNamespace:
        if args[-1] == "body" and self.issue_body_on_reread is not None:
            self.issue_body = self.issue_body_on_reread
        payload = {"body": self.issue_body, "comments": self.issue_comments}
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    def _handle_issue_edit(self, args: list[str]) -> SimpleNamespace:
        self.issue_body = args[args.index("--body") + 1]
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def _handle_issue_comment(self, args: list[str]) -> SimpleNamespace:
        self.issue_comments.append({"id": 100, "body": args[args.index("--body") + 1]})
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def _handle_comment_patch(self, args: list[str]) -> SimpleNamespace:
        comment_id = args[3].rsplit("/", 1)[1]
        body = args[args.index("-f") + 1].removeprefix("body=")
        for comment in [*self.issue_comments, *self.pr_comments]:
            if str(comment["id"]) == comment_id:
                comment["body"] = body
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


def _make_context(tmp_path: Path, *, work_item: int | None = 1843, closing_issue: str | None = None) -> FlowContext:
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
    adapter = GitHubAdapter(repo_dir="/repo", run=gh, which=lambda _: "/usr/bin/gh")
    monkeypatch.setattr(terminal_mod, "GitHubAdapter", lambda _repo, _proxy: adapter)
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


def test_partly_met_card_reports_ready_and_moves_to_in_review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gh = CardMoveFakeGh(issue_body=PARTLY_MET_ISSUE_BODY)
    _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}

    exit_code = apply_terminal_gate(_make_context(tmp_path), 0, result)

    assert exit_code == 0
    assert len(gh.mutations) == 1
    assert "option=opt_in_review" in gh.mutations[0]
    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    assert state["status"] == "ready"
    assert state["acceptance_verification"]["all_met"] is False
    assert state["acceptance_verification"]["verified"] is True
    assert state["acceptance_verification"]["unmet_boxes"] == ["Add `src/missing.py`"]
    assert state["card_move"] == {"moved": True, "issue_number": 1843, "column": "In review"}


class FailedRecord(NamedTuple):
    failing_command: tuple[str, ...]
    name_in_cause: str
    issue_body: str = PARTLY_MET_ISSUE_BODY
    issue_comments: tuple[dict[str, Any], ...] = ()


@pytest.mark.parametrize(
    "failed_record",
    [
        FailedRecord(("pr", "view", "42", "--json", "url"), "the pull request URL read"),
        FailedRecord(("issue", "edit", "1843"), "the issue body edit"),
        FailedRecord(
            ("api", "-X", "PATCH"),
            "a comment tick",
            issue_body="- [ ] Add `src/missing.py`\n",
            issue_comments=({"id": 555, "body": "- [ ] Update `src/feature.py`\n"},),
        ),
        FailedRecord(("issue", "comment", "1843"), "the resolution comment"),
    ],
    ids=[
        "pull_request_url_read",
        "issue_body_edit",
        "comment_tick",
        "resolution_comment",
    ],
)
def test_a_verification_that_could_not_be_recorded_leaves_the_card_unmoved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], failed_record: FailedRecord
) -> None:
    gh = CardMoveFakeGh(issue_body=failed_record.issue_body)
    gh.failing_commands = (failed_record.failing_command,)
    gh.issue_comments = [dict(comment) for comment in failed_record.issue_comments]
    _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}

    exit_code = apply_terminal_gate(_make_context(tmp_path), 0, result)

    assert "— ready\n" in capsys.readouterr().err
    assert exit_code == 1
    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    acceptance = state["acceptance_verification"]
    assert state["status"] == "not_ready"
    assert acceptance["error"] == "acceptance_record_failed"
    assert acceptance["cause"] == (
        f"the acceptance verification could not be recorded: {failed_record.name_in_cause} failed"
    )
    assert "verified" not in acceptance
    assert gh.mutations == [] and "api graphql" not in gh.subcommands()
    assert "pr comment" not in gh.subcommands()
    assert "card_move" not in state


def test_not_ready_verdict_returns_one_without_moving_card(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gh = CardMoveFakeGh(mergeable="CONFLICTING", merge_state="DIRTY")
    _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}

    exit_code = apply_terminal_gate(_make_context(tmp_path), 0, result)

    assert exit_code == 1
    assert "repo view" not in gh.subcommands()
    assert "api graphql" not in gh.subcommands()
    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    assert "card_move" not in state


def test_no_linked_issue_skips_card_move_without_crashing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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


def test_github_unavailable_records_reason_without_crashing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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
    monkeypatch.setattr(terminal_mod, "GitHubAdapter", lambda _repo, _proxy: adapter)
    monkeypatch.setattr(terminal_mod, "evaluate_terminal_gate", lambda *_a: verdict)
    monkeypatch.setattr(
        terminal_mod, "verify_and_sync_acceptance", lambda *_a: {"checked": False, "all_met": True, "boxes": []}
    )
    monkeypatch.setattr(terminal_mod, "send_completion_notice", lambda _slug, _pr: None)
    monkeypatch.setattr(terminal_mod, "hold_closing_keyword", lambda *_a: None)
    monkeypatch.setattr(terminal_mod, "restore_closing_keyword", lambda *_a: None)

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


def test_comment_error_is_preserved_alongside_card_move(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gh = CardMoveFakeGh(pr_comment_fail=True)
    _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}

    exit_code = apply_terminal_gate(_make_context(tmp_path), 0, result)

    assert exit_code == 0
    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    assert "comment_error" in state
    assert state["card_move"] == {"moved": True, "issue_number": 1843, "column": "In review"}


EARLIER_ALL_MET_ISSUE_BODY = (
    "## Pull request\n\nhttps://github.com/holon-org/holon-repo/pull/42 at head `0ld0000`\n\n"
    "All 2 acceptance criteria met\n\n<!-- holon-pull-request-section:end -->\n\n"
    "- [x] Update `src/feature.py`\n- [x] {second}\n"
)
EARLIER_READY_COMMENT = {"id": 901, "body": "**Ready to merge** — head `0ld0000`\n\n<!-- holon-pr-ready:0ld0000 -->"}


def _gate_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gh: CardMoveFakeGh) -> tuple[int, dict[str, Any]]:
    _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}
    exit_code = apply_terminal_gate(_make_context(tmp_path), 0, result)
    return exit_code, json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))


def test_a_waiting_draft_withdraws_the_ready_comment_of_an_earlier_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = CardMoveFakeGh()
    gh.is_draft = True
    gh.pr_comments = [dict(EARLIER_READY_COMMENT)]

    exit_code, state = _gate_once(tmp_path, monkeypatch, gh)

    assert (exit_code, state["status"]) == (4, "awaiting_independent_check")
    assert "<!-- holon-pr-ready-superseded:0ld0000 -->" in gh.pr_comments[0]["body"]
    assert "ready_withdrawal_error" not in state


def test_a_waiting_draft_records_a_ready_comment_it_could_not_withdraw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = CardMoveFakeGh()
    gh.is_draft = True
    gh.pr_comments = [dict(EARLIER_READY_COMMENT)]
    gh.failing_commands = (("api", "-X", "PATCH"),)

    exit_code, state = _gate_once(tmp_path, monkeypatch, gh)

    assert exit_code == 4 and state["ready_withdrawal_error"]


@pytest.mark.parametrize(
    ("is_draft", "expected"), [(True, (1, "not_ready")), (False, (0, "ready"))], ids=["draft", "open"]
)
def test_a_definitely_unmet_criterion_fails_a_draft_and_keeps_the_partial_report_of_an_open_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, is_draft: bool, expected: tuple[int, str]
) -> None:
    gh = CardMoveFakeGh(issue_body=PARTLY_MET_ISSUE_BODY)
    gh.is_draft = is_draft

    exit_code, state = _gate_once(tmp_path, monkeypatch, gh)

    assert (exit_code, state["status"]) == expected
    assert state["acceptance_verification"]["unmet_boxes"] == ["Add `src/missing.py`"]


@pytest.mark.parametrize("is_draft", [True, False], ids=["draft", "open"])
def test_a_failed_clearing_of_an_earlier_section_fails_and_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, is_draft: bool
) -> None:
    gh = CardMoveFakeGh(issue_body=EARLIER_ALL_MET_ISSUE_BODY.split("- [x]")[0] + "Notes only\n")
    gh.is_draft = is_draft
    gh.failing_commands = (("issue", "edit"),)

    exit_code, state = _gate_once(tmp_path, monkeypatch, gh)

    assert (exit_code, state["status"]) == (1, "not_ready")
    assert state["cause"] == "the acceptance verification could not be recorded: the issue body edit failed"


def test_no_issue_and_dry_run_passthrough(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gh = CardMoveFakeGh()
    _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}

    assert apply_terminal_gate(_make_context(tmp_path, work_item=None), 0, result) == 0
    assert "issue view" not in gh.subcommands()
    assert "pr edit" not in gh.subcommands()
    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    assert "acceptance_verification" not in state

    adapter = GitHubAdapter(repo_dir="/repo", run=gh)
    verdict = TerminalVerdict(
        ready=True, pr_number="42", head_sha="abc1234", ci={"failed": 0, "pending": 0, "total": 1}
    )
    dry_context = replace(_make_context(tmp_path), dry_run=True)
    assert verify_and_sync_acceptance(adapter, dry_context, verdict) == {"checked": False, "all_met": True, "boxes": []}


def test_a_comment_line_written_by_hand_during_the_gate_is_kept_beside_the_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = CardMoveFakeGh(issue_body="Context\n")
    gh.issue_comments = [{"id": 555, "body": "Follow-up:\n- [ ] Update `src/feature.py`\n"}]
    gh.comment_body_on_reread["555"] = "Follow-up:\nWritten by hand\n- [ ] Update `src/feature.py`\n"

    exit_code, _state = _gate_once(tmp_path, monkeypatch, gh)

    assert exit_code == 0
    assert gh.issue_comments[0]["body"] == "Follow-up:\nWritten by hand\n- [x] Update `src/feature.py`\n"


def test_a_line_written_by_hand_during_the_gate_is_kept_beside_the_section_and_the_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = CardMoveFakeGh(issue_body=PARTLY_MET_ISSUE_BODY)
    gh.issue_body_on_reread = f"Context written by hand\n\n{PARTLY_MET_ISSUE_BODY}"

    exit_code, state = _gate_once(tmp_path, monkeypatch, gh)

    assert exit_code == 0 and state["card_move"]["moved"] is True
    assert gh.issue_body.startswith("## Pull request\n")
    assert gh.issue_body.endswith(
        "Context written by hand\n\n- [x] Update `src/feature.py`\n- [ ] Add `src/missing.py`\n"
    )
    issue_views = [call for call in gh.calls if call[1:3] == ["issue", "view"]]
    assert gh.calls.index(issue_views[-1]) < gh.calls.index(next(c for c in gh.calls if c[1:3] == ["issue", "edit"]))


def test_a_criterion_reworded_during_the_gate_holds_the_card(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gh = CardMoveFakeGh(issue_body=PARTLY_MET_ISSUE_BODY)
    gh.issue_body_on_reread = PARTLY_MET_ISSUE_BODY.replace("Update `src/feature.py`", "Update `src/feature.py` now")

    exit_code, state = _gate_once(tmp_path, monkeypatch, gh)

    assert exit_code == 1 and gh.mutations == [] and "card_move" not in state
    assert "the issue body changed during the gate" in state["cause"]
    assert "issue edit" not in gh.subcommands()


def test_a_failed_issue_body_reread_holds_the_card(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gh = CardMoveFakeGh(issue_body=PARTLY_MET_ISSUE_BODY)
    gh.failing_commands = (("issue", "view", "1843", "--json", "body", END_OF_COMMAND),)

    exit_code, state = _gate_once(tmp_path, monkeypatch, gh)

    assert exit_code == 1 and gh.mutations == [] and "card_move" not in state
    assert "the issue body re-read failed" in state["cause"]


def test_an_unverified_verdict_replaces_an_earlier_all_met_section_and_ready_comment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(acceptance_mod, "recorded_verdicts", recorded_verdicts)
    gh = CardMoveFakeGh(issue_body=EARLIER_ALL_MET_ISSUE_BODY.format(second="Rollout agreed with the maintainer"))
    gh.pr_comments = [dict(EARLIER_READY_COMMENT)]

    exit_code, state = _gate_once(tmp_path, monkeypatch, gh)

    assert exit_code == 1 and gh.mutations == [] and "card_move" not in state
    assert state["acceptance_verification"]["error"] == "acceptance_check_record_missing"
    assert "All 2 acceptance criteria met" not in gh.issue_body
    assert "Unverified: 2 of 2 acceptance criteria could not be judged at this head" in gh.issue_body
    assert gh.pr_comments[0]["body"].startswith("**Superseded** — the terminal gate now reports: not ready: ")
    assert "<!-- holon-pr-ready:" not in gh.pr_comments[0]["body"]
    assert "pr comment" not in gh.subcommands()


def test_a_partial_verdict_replaces_an_earlier_all_met_section_and_ready_comment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = CardMoveFakeGh(issue_body=EARLIER_ALL_MET_ISSUE_BODY.format(second="Add `src/missing.py`"))
    gh.pr_comments = [dict(EARLIER_READY_COMMENT)]

    exit_code, state = _gate_once(tmp_path, monkeypatch, gh)

    assert exit_code == 0 and state["card_move"]["moved"] is True
    assert "All 2 acceptance criteria met" not in gh.issue_body
    assert "Partial: 1 of 2 acceptance criteria met" in gh.issue_body
    assert "<!-- holon-pr-ready-superseded:0ld0000 -->" in gh.pr_comments[0]["body"]
    assert "Partial: 1 of 2 acceptance criteria met" in gh.pr_comments[0]["body"]
    assert "pr comment" in gh.subcommands()
    assert gh.pr_body == "Refs #1843 <!-- holon-closes:1843 -->\n"


def test_a_partial_verdict_at_the_same_head_replaces_the_all_met_ready_comment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = CardMoveFakeGh(issue_body=PARTLY_MET_ISSUE_BODY)
    all_met_body = ready_comment_body("abc1234", "All 2 acceptance criteria met")
    gh.pr_comments = [{"id": 902, "body": all_met_body}]

    exit_code, state = _gate_once(tmp_path, monkeypatch, gh)

    assert exit_code == 0 and "comment_error" not in state
    assert "All 2 acceptance criteria met" not in gh.pr_comments[0]["body"]
    assert "Acceptance: Partial: 1 of 2 acceptance criteria met" in gh.pr_comments[0]["body"]
    assert "<!-- holon-pr-ready:abc1234 -->" in gh.pr_comments[0]["body"]
    assert "pr comment" not in gh.subcommands()


def test_an_unchanged_ready_comment_at_the_same_head_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = CardMoveFakeGh(issue_body=PARTLY_MET_ISSUE_BODY)
    partial_body = ready_comment_body("abc1234", "Partial: 1 of 2 acceptance criteria met")
    gh.pr_comments = [{"id": 903, "body": partial_body}]

    exit_code, _state = _gate_once(tmp_path, monkeypatch, gh)

    assert exit_code == 0 and gh.pr_comments[0]["body"] == partial_body
    assert "pr comment" not in gh.subcommands()
    assert not any(call[1:4] == ["api", "-X", "PATCH"] and call[4].endswith("/903") for call in gh.calls)


HELD_PR_BODY = "Refs #1843 <!-- holon-closes:1843 -->\n"
CLOSING_KEYWORD_FORMS = [
    "Closes #1843",
    "closes: #1843",
    "FIXED #1843",
    "Resolve:#1843",
    "fixes GH-1843",
    "Resolves owner/repo#1843",
    "closed https://github.com/owner/repo/issues/1843",
]


def _with_review_pr_number(context: FlowContext, status: StageStatus, **payload: Any) -> FlowContext:
    review_payload = {"consensus": {"pr_number": 42}, **payload}
    context.stage_results["review"] = StageResult(stage=FlowStage.REVIEW, status=status, payload=review_payload)
    return context


@pytest.mark.parametrize("closing_form", CLOSING_KEYWORD_FORMS)
def test_every_closing_form_is_held_as_refs_and_restored_verbatim(closing_form: str) -> None:
    gh = CardMoveFakeGh()
    gh.pr_body = f"{closing_form}\n"
    adapter = GitHubAdapter(repo_dir="/repo", run=gh)

    assert hold_closing_keyword(adapter, "42", 1843) is None
    held_body = gh.pr_body
    assert held_body.startswith("Refs ") and "<!-- holon-closes:1843" in held_body
    assert held_body == HELD_PR_BODY or closing_form not in held_body
    assert hold_closing_keyword(adapter, "42", 1843) is None and gh.pr_body == held_body
    assert restore_closing_keyword(adapter, "42", 1843) is None
    assert gh.pr_body == f"{closing_form}\n"


def test_a_cross_repository_closing_reference_keeps_its_repository_while_held() -> None:
    gh = CardMoveFakeGh()
    gh.pr_body = "Fixes other-org/other-repo#1843\n"
    adapter = GitHubAdapter(repo_dir="/repo", run=gh)

    assert hold_closing_keyword(adapter, "42", 1843) is None
    assert gh.pr_body.startswith("Refs other-org/other-repo#1843 <!-- holon-closes:1843 ")
    assert restore_closing_keyword(adapter, "42", 1843) is None
    assert gh.pr_body == "Fixes other-org/other-repo#1843\n"


@pytest.mark.parametrize("pr_body", ["Closes #18430\n", "Refs #1843\n", HELD_PR_BODY])
def test_a_body_without_a_closing_reference_to_the_issue_is_left_alone(pr_body: str) -> None:
    gh = CardMoveFakeGh()
    gh.pr_body = pr_body

    assert hold_closing_keyword(GitHubAdapter(repo_dir="/repo", run=gh), "42", 1843) is None
    assert gh.pr_body == pr_body and "pr edit" not in gh.subcommands()


@pytest.mark.parametrize(
    ("failing_command", "fake_options"),
    [
        (("issue", "view", "1843", "--json", "body,comments"), {}),
        (("pr", "diff", "42", "--name-only"), {}),
        (("pr", "checks", "42"), {"mergeable": "MERGEABLE"}),
    ],
    ids=["unfetched_issue", "unread_changed_paths", "not_ready_verdict"],
)
def test_the_body_says_refs_before_any_step_that_can_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing_command: tuple[str, ...], fake_options: dict[str, str]
) -> None:
    gh = CardMoveFakeGh(**fake_options)
    gh.failing_commands = (failing_command,)
    _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}

    exit_code = apply_terminal_gate(_with_review_pr_number(_make_context(tmp_path), StageStatus.SUCCESS), 0, result)

    assert exit_code == 1 and gh.mutations == []
    first_failing_call = next(
        i for i, call in enumerate(gh.calls) if tuple(call[1:])[: len(failing_command)] == failing_command
    )
    assert gh.subcommands().index("pr edit") < first_failing_call
    assert gh.pr_body == HELD_PR_BODY
    assert "card_move" not in json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))


def test_a_halted_flow_with_a_known_pull_request_says_refs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gh = CardMoveFakeGh()
    _wire_gate(monkeypatch, gh)
    parked_marker = {"status": BEYOND_WINDOW, "resume_after": "2025-01-01T00:00:00+00:00", "max_wait_seconds": 3600}
    context = _with_review_pr_number(_make_context(tmp_path), StageStatus.FAILED, **{LIMIT_WAIT_KEY: parked_marker})
    result: dict[str, Any] = {}

    assert apply_terminal_gate(context, 1, result) != 0
    assert gh.pr_body == HELD_PR_BODY
    assert "closing_rewrite_error" not in json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))


def test_a_failed_refs_rewrite_holds_the_card(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gh = CardMoveFakeGh()
    gh.failing_commands = (("pr", "edit", "42"),)

    exit_code, state = _gate_once(tmp_path, monkeypatch, gh)

    assert exit_code == 1 and gh.mutations == [] and "card_move" not in state
    assert state["status"] == "not_ready"
    assert state["cause"].startswith("the pull request body could not be rewritten to Refs #1843: ")
    assert not {"issue edit", "issue comment"} & set(gh.subcommands())


def test_the_closing_keyword_returns_only_after_every_criterion_is_met_and_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = CardMoveFakeGh()

    exit_code, state = _gate_once(tmp_path, monkeypatch, gh)

    assert exit_code == 0 and state["card_move"]["moved"] is True
    assert gh.pr_body == "Closes #1843\n"
    assert gh.subcommands().count("pr edit") == 2


def test_a_failed_ready_comment_keeps_the_body_at_refs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gh = CardMoveFakeGh(pr_comment_fail=True)

    exit_code, state = _gate_once(tmp_path, monkeypatch, gh)

    assert exit_code == 0 and "comment_error" in state
    assert gh.pr_body == HELD_PR_BODY


def test_a_body_that_only_said_refs_stays_refs_after_an_all_met_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = CardMoveFakeGh()
    gh.pr_body = "Refs #1843\n"

    exit_code, _state = _gate_once(tmp_path, monkeypatch, gh)

    assert exit_code == 0
    assert gh.pr_body == "Refs #1843\n" and "pr edit" not in gh.subcommands()


def test_a_failed_restore_holds_the_card(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gh = CardMoveFakeGh()
    gh.pr_body = HELD_PR_BODY
    gh.failing_commands = (("pr", "edit", "42"),)

    exit_code, state = _gate_once(tmp_path, monkeypatch, gh)

    assert exit_code == 1 and gh.mutations == [] and "card_move" not in state
    assert state["status"] == "not_ready"
    assert state["cause"].startswith("the closing keyword could not be restored: ")


def test_a_failed_restore_withdraws_the_ready_comment_it_posted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = CardMoveFakeGh()
    gh.pr_body = HELD_PR_BODY
    gh.failing_commands = (("pr", "edit", "42"),)

    exit_code, state = _gate_once(tmp_path, monkeypatch, gh)

    assert exit_code == 1 and state["status"] == "not_ready"
    assert gh.pr_comments and all("<!-- holon-pr-ready:" not in comment["body"] for comment in gh.pr_comments)
    assert "<!-- holon-pr-ready-superseded:abc1234 -->" in gh.pr_comments[0]["body"]
    assert "ready_withdrawal_error" not in state
