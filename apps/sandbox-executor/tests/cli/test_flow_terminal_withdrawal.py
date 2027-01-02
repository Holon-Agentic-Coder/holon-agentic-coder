from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.cli.commands import _flow_terminal as terminal_mod
from sandbox_executor.cli.commands._flow_terminal import apply_terminal_gate
from sandbox_executor.cli.commands._flow_terminal_closing import ready_comment_body
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.limit_wait import BEYOND_WINDOW, LIMIT_WAIT_KEY
from sandbox_executor.flow_limits import LIMIT_PARKED_EXIT_CODE

from tests.cli.test_flow_terminal_card_move import CardMoveFakeGh, _make_context, _wire_gate

pytestmark = pytest.mark.usefixtures("asked_criteria_recorded_met")

_CURRENT_HEAD = "abc1234"
_EARLIER_HEAD = "0ld0000"
_PR_URL = "https://github.com/holon-org/holon-repo/pull/42"
_EARLIER_ALL_MET_SECTION = (
    "## Pull request\n\n"
    f"{_PR_URL} at head `{_EARLIER_HEAD}`\n\n"
    "All 1 acceptance criteria met\n\n"
    "<!-- holon-pull-request-section:end -->\n\n"
)
_OUTSIDE_INTRO = "Summary line outside the section.\n\n"
_OUTSIDE_BODY = "## Acceptance Criteria\n- [x] Update `src/feature.py`\n\nTrailing note outside the section.\n"
_ISSUE_WITH_EARLIER_SECTION = f"{_OUTSIDE_INTRO}{_EARLIER_ALL_MET_SECTION}{_OUTSIDE_BODY}"
_ISSUE_WITH_UNMET_CRITERION = (
    f"{_OUTSIDE_INTRO}{_EARLIER_ALL_MET_SECTION}"
    "## Acceptance Criteria\n- [x] Update `src/feature.py`\n- [ ] Add `src/missing.py`\n"
)
_WRITE_SUBCOMMANDS = frozenset({"pr comment", "pr edit", "issue edit", "issue comment", "api -X"})


class _WithdrawalFakeGh(CardMoveFakeGh):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.pr_state = "OPEN"
        self.pr_body = "Refs #1843\n"

    def _handle_pr_view(self, args: list[str]) -> SimpleNamespace:
        if "--json" in args and args[args.index("--json") + 1] == "body":
            return SimpleNamespace(returncode=0, stdout=json.dumps({"body": self.pr_body}), stderr="")
        payload = {
            "number": 42,
            "state": self.pr_state,
            "isDraft": self.is_draft,
            "headRefOid": _CURRENT_HEAD,
            "baseRefName": "main",
            "mergeable": self.mergeable,
            "mergeStateStatus": self.merge_state,
            "comments": self.pr_comments,
            "url": _PR_URL,
        }
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")


def _older_engine_ready_comment(head: str) -> str:
    return f"**Ready to merge** — head `{head}`\n\n<!-- holon-pr-ready:{head} -->"


def _quoted_comment_variants(head: str) -> list[tuple[str, str]]:
    marker = f"<!-- holon-pr-ready:{head} -->"
    return [
        ("sentence", f"I noticed {marker} in the terminal gate output."),
        ("code-span", f"Check `{marker}` before merging."),
        ("blockquote", f"> **Flow finished** — head `{head}` passed\n>\n> {marker}"),
        ("text-above", f"Reviewer note above:\n{ready_comment_body(head)}"),
        ("text-below", f"{ready_comment_body(head)}\n\nReviewer note below."),
    ]


def _halted_context(
    tmp_path: Path, *, pr_number: int | None = 42, dry_run: bool = False, parked: bool = False
) -> FlowContext:
    context = _make_context(tmp_path)
    context.dry_run = dry_run
    if pr_number is not None:
        payload: dict[str, Any] = {"consensus": {"pr_number": pr_number}}
        if parked:
            payload[LIMIT_WAIT_KEY] = {
                "status": BEYOND_WINDOW,
                "resume_after": "2026-01-01T00:00:00+00:00",
                "max_wait_seconds": 3600,
            }
        context.stage_results["review"] = StageResult(
            stage=FlowStage.REVIEW,
            status=StageStatus.FAILED,
            payload=payload,
            error="out of quota" if parked else "review halted",
        )
    else:
        context.stage_results["execute"] = StageResult(
            stage=FlowStage.EXECUTE, status=StageStatus.FAILED, payload={}, error="executor halted"
        )
    return context


def _write_calls(gh: CardMoveFakeGh) -> list[list[str]]:
    return [call for call in gh.calls if " ".join(call[1:3]) in _WRITE_SUBCOMMANDS]


@pytest.mark.parametrize("head", [_CURRENT_HEAD, _EARLIER_HEAD], ids=["current-head", "earlier-head"])
@pytest.mark.parametrize("variant", ["sentence", "code-span", "blockquote", "text-above", "text-below"])
def test_quoted_or_wrapped_ready_marker_comments_are_never_changed_and_do_not_suppress_posting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, head: str, variant: str
) -> None:
    body = dict(_quoted_comment_variants(head))[variant]
    gh = _WithdrawalFakeGh()
    gh.pr_comments = [{"id": 501, "body": body}]
    _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}

    assert apply_terminal_gate(_make_context(tmp_path), 0, result) == 0
    assert gh.pr_comments[0]["body"] == body
    assert not any(call[1:3] == ["api", "-X"] and "501" in call[4] for call in gh.calls)
    posted = [call for call in gh.calls if call[1:3] == ["pr", "comment"]]
    assert len(posted) == 1


@pytest.mark.parametrize("mode", ["ready-newer-head", "not-ready", "halt"])
def test_older_ready_to_merge_engine_comment_is_withdrawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    gh = _WithdrawalFakeGh(issue_body=_ISSUE_WITH_EARLIER_SECTION)
    gh.pr_comments = [{"id": 601, "body": _older_engine_ready_comment(_EARLIER_HEAD)}]
    if mode == "not-ready":
        gh.mergeable = "CONFLICTING"
        gh.merge_state = "DIRTY"
    _wire_gate(monkeypatch, gh)
    monkeypatch.setattr(terminal_mod, "release_flow_work_item", lambda _context: None)
    result: dict[str, Any] = {}

    if mode == "halt":
        assert apply_terminal_gate(_halted_context(tmp_path), 1, result) == 1
    elif mode == "not-ready":
        assert apply_terminal_gate(_make_context(tmp_path), 0, result) == 1
    else:
        assert apply_terminal_gate(_make_context(tmp_path), 0, result) == 0

    assert gh.pr_comments[0]["body"].startswith("**Superseded**")
    assert f"<!-- holon-pr-ready-superseded:{_EARLIER_HEAD} -->" in gh.pr_comments[0]["body"]


def test_not_ready_gate_withdraws_ready_comment_clears_all_met_section_and_records_withdrawal_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = _WithdrawalFakeGh(issue_body=_ISSUE_WITH_UNMET_CRITERION, mergeable="CONFLICTING", merge_state="DIRTY")
    gh.pr_comments = [{"id": 701, "body": ready_comment_body(_EARLIER_HEAD)}]
    _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}

    assert apply_terminal_gate(_make_context(tmp_path), 0, result) == 1
    assert gh.pr_comments[0]["body"].startswith("**Superseded**")
    assert "All 1 acceptance criteria met" not in gh.issue_body
    assert _EARLIER_HEAD not in gh.issue_body

    failing_gh = _WithdrawalFakeGh(issue_body=_ISSUE_WITH_EARLIER_SECTION, mergeable="CONFLICTING", merge_state="DIRTY")
    failing_gh.pr_comments = [{"id": 702, "body": ready_comment_body(_EARLIER_HEAD)}]
    failing_gh.failing_commands = (("api", "-X", "PATCH"),)
    _wire_gate(monkeypatch, failing_gh)
    failed_result: dict[str, Any] = {}

    assert apply_terminal_gate(_make_context(tmp_path), 0, failed_result) == 1
    assert "ready_withdrawal_error" in json.loads(Path(failed_result["state_file"]).read_text(encoding="utf-8"))


def test_halt_with_known_pr_withdraws_ready_comment_and_clears_earlier_section(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = _WithdrawalFakeGh(issue_body=_ISSUE_WITH_UNMET_CRITERION)
    gh.pr_comments = [{"id": 711, "body": ready_comment_body(_EARLIER_HEAD)}]
    _wire_gate(monkeypatch, gh)
    monkeypatch.setattr(terminal_mod, "release_flow_work_item", lambda _context: None)
    result: dict[str, Any] = {}

    assert apply_terminal_gate(_halted_context(tmp_path), 2, result) == 2
    assert gh.pr_comments[0]["body"].startswith("**Superseded**")
    assert "All 1 acceptance criteria met" not in gh.issue_body
    assert _EARLIER_HEAD not in gh.issue_body
    assert "ready_withdrawal_error" not in json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))


def test_halt_records_ready_withdrawal_error_without_changing_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = _WithdrawalFakeGh(issue_body=_ISSUE_WITH_EARLIER_SECTION)
    gh.pr_comments = [{"id": 712, "body": ready_comment_body(_EARLIER_HEAD)}]
    gh.failing_commands = (("api", "-X", "PATCH"),)
    _wire_gate(monkeypatch, gh)
    monkeypatch.setattr(terminal_mod, "release_flow_work_item", lambda _context: None)
    result: dict[str, Any] = {}

    assert apply_terminal_gate(_halted_context(tmp_path), 2, result) == 2
    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    assert "ready_withdrawal_error" in state
    assert _EARLIER_HEAD in state["ready_withdrawal_error"]


@pytest.mark.parametrize("mode", ["gate", "halt"])
def test_merged_pr_keeps_ready_comment_and_issue_section(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    original_comment = ready_comment_body(_EARLIER_HEAD)
    gh = _WithdrawalFakeGh(issue_body=_ISSUE_WITH_EARLIER_SECTION)
    gh.pr_state = "MERGED"
    gh.pr_comments = [{"id": 721, "body": original_comment}]
    _wire_gate(monkeypatch, gh)
    monkeypatch.setattr(terminal_mod, "release_flow_work_item", lambda _context: None)
    result: dict[str, Any] = {}

    if mode == "halt":
        assert apply_terminal_gate(_halted_context(tmp_path), 1, result) == 1
    else:
        assert apply_terminal_gate(_make_context(tmp_path), 0, result) == 1

    assert gh.pr_comments[0]["body"] == original_comment
    assert gh.issue_body == _ISSUE_WITH_EARLIER_SECTION
    assert _write_calls(gh) == []


@pytest.mark.parametrize("mode", ["gate", "halt"])
def test_dry_run_keeps_ready_comment_and_issue_section_without_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    original_comment = ready_comment_body(_EARLIER_HEAD)
    gh = _WithdrawalFakeGh(issue_body=_ISSUE_WITH_EARLIER_SECTION, mergeable="CONFLICTING", merge_state="DIRTY")
    gh.pr_comments = [{"id": 731, "body": original_comment}]
    _wire_gate(monkeypatch, gh)
    monkeypatch.setattr(terminal_mod, "release_flow_work_item", lambda _context: None)
    result: dict[str, Any] = {}

    if mode == "halt":
        context = _halted_context(tmp_path, dry_run=True)
        assert apply_terminal_gate(context, 1, result) == 1
    else:
        context = _make_context(tmp_path)
        context.dry_run = True
        assert apply_terminal_gate(context, 0, result) == 1

    assert gh.pr_comments[0]["body"] == original_comment
    assert gh.issue_body == _ISSUE_WITH_EARLIER_SECTION
    assert _write_calls(gh) == []


def test_quota_parked_flow_keeps_ready_comment_and_issue_section(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_comment = ready_comment_body(_EARLIER_HEAD)
    gh = _WithdrawalFakeGh(issue_body=_ISSUE_WITH_EARLIER_SECTION)
    gh.pr_comments = [{"id": 741, "body": original_comment}]
    _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}

    exit_code = apply_terminal_gate(_halted_context(tmp_path, parked=True), LIMIT_PARKED_EXIT_CODE, result)

    assert exit_code == LIMIT_PARKED_EXIT_CODE
    assert gh.pr_comments[0]["body"] == original_comment
    assert gh.issue_body == _ISSUE_WITH_EARLIER_SECTION
    assert _write_calls(gh) == []


def test_halt_without_known_pr_makes_no_github_calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gh = _WithdrawalFakeGh(issue_body=_ISSUE_WITH_EARLIER_SECTION)
    _wire_gate(monkeypatch, gh)
    monkeypatch.setattr(terminal_mod, "release_flow_work_item", lambda _context: None)
    result: dict[str, Any] = {}

    assert apply_terminal_gate(_halted_context(tmp_path, pr_number=None), 1, result) == 1
    assert gh.calls == []


@pytest.mark.parametrize("mode", ["gate", "halt"])
def test_failed_changed_paths_read_removes_section_keeps_outside_lines_and_reports_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    gh = _WithdrawalFakeGh(issue_body=_ISSUE_WITH_EARLIER_SECTION)
    gh.failing_commands = (("pr", "diff"),)
    _wire_gate(monkeypatch, gh)
    monkeypatch.setattr(terminal_mod, "release_flow_work_item", lambda _context: None)
    result: dict[str, Any] = {}

    if mode == "halt":
        assert apply_terminal_gate(_halted_context(tmp_path), 1, result) == 1
        state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
        assert "changed paths" in state["stale_tick_error"]
    else:
        assert apply_terminal_gate(_make_context(tmp_path), 0, result) == 1
        state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
        assert state["status"] == "not_ready"
        assert "changed paths" in state["cause"]
        assert "changed paths" in state["stale_tick_error"]

    assert "## Pull request" not in gh.issue_body
    assert "All 1 acceptance criteria met" not in gh.issue_body
    assert _OUTSIDE_INTRO.strip() in gh.issue_body
    assert "- [x] Update `src/feature.py`" in gh.issue_body
    assert "Trailing note outside the section." in gh.issue_body


@pytest.mark.parametrize("mode", ["gate", "halt"])
def test_failed_pr_url_read_removes_section_keeps_outside_lines_and_reports_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    gh = _WithdrawalFakeGh(issue_body=_ISSUE_WITH_EARLIER_SECTION)
    gh.failing_commands = (("pr", "view", "42", "--json", "url"),)
    _wire_gate(monkeypatch, gh)
    monkeypatch.setattr(terminal_mod, "release_flow_work_item", lambda _context: None)
    result: dict[str, Any] = {}

    if mode == "halt":
        assert apply_terminal_gate(_halted_context(tmp_path), 1, result) == 1
        state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
        assert "pull request URL read failed" in state["stale_tick_error"]
    else:
        assert apply_terminal_gate(_make_context(tmp_path), 0, result) == 1
        state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
        assert state["status"] == "not_ready"
        assert "pull request URL read failed" in state["cause"]

    assert "## Pull request" not in gh.issue_body
    assert "All 1 acceptance criteria met" not in gh.issue_body
    assert _OUTSIDE_INTRO.strip() in gh.issue_body
    assert "- [x] Update `src/feature.py`" in gh.issue_body
    assert "Trailing note outside the section." in gh.issue_body


@pytest.mark.parametrize("mode", ["gate", "halt"])
def test_unreadable_pr_writes_nothing_and_records_stale_tick_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    gh = _WithdrawalFakeGh(issue_body=_ISSUE_WITH_EARLIER_SECTION)
    gh.failing_commands = (("pr", "view"),)
    _wire_gate(monkeypatch, gh)
    monkeypatch.setattr(terminal_mod, "release_flow_work_item", lambda _context: None)
    result: dict[str, Any] = {}

    if mode == "halt":
        assert apply_terminal_gate(_halted_context(tmp_path), 1, result) == 1
    else:
        assert apply_terminal_gate(_make_context(tmp_path), 0, result) == 1

    assert _write_calls(gh) == []
    assert gh.issue_body == _ISSUE_WITH_EARLIER_SECTION
    assert (
        "pull request could not be read"
        in json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))["stale_tick_error"]
    )


@pytest.mark.parametrize("mode", ["gate", "halt"])
def test_unreadable_issue_writes_nothing_and_records_stale_tick_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    gh = _WithdrawalFakeGh(issue_body=_ISSUE_WITH_EARLIER_SECTION)
    gh.failing_commands = (("issue", "view"),)
    _wire_gate(monkeypatch, gh)
    monkeypatch.setattr(terminal_mod, "release_flow_work_item", lambda _context: None)
    result: dict[str, Any] = {}

    if mode == "halt":
        assert apply_terminal_gate(_halted_context(tmp_path), 1, result) == 1
    else:
        assert apply_terminal_gate(_make_context(tmp_path), 0, result) == 1

    assert _write_calls(gh) == []
    assert gh.issue_body == _ISSUE_WITH_EARLIER_SECTION
    assert "1843" in json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))["stale_tick_error"]
