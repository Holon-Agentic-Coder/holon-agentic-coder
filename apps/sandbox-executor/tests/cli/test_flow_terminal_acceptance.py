from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.cli.commands import _flow_terminal as terminal_mod
from sandbox_executor.cli.commands import _flow_terminal_acceptance as acceptance_mod
from sandbox_executor.cli.commands._flow_terminal import apply_terminal_gate
from sandbox_executor.cli.commands._flow_terminal_acceptance import verify_and_sync_acceptance
from sandbox_executor.cli.commands._flow_terminal_gate import TerminalVerdict
from sandbox_executor.cli.commands._flow_terminal_record import recorded_verdicts
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.pr_body_limit import FILES_IN_SCOPE_HEADING, GITHUB_PR_BODY_LIMIT

pytestmark = pytest.mark.usefixtures("asked_criteria_recorded_met")

EXECUTION_BRANCH = "I-1797779931-hac-terminal-acceptance-tick/P-1/E-1/_"
CALIBRATION_PATH = "plans/I-1797779931-hac-terminal-acceptance-tick/P-1/P-1_calibration.md"
DIFF_TOO_LARGE = SimpleNamespace(
    returncode=1,
    stdout="",
    stderr="HTTP 406: Sorry, the diff exceeded the maximum number of files (300).\nPullRequest.diff too_large\n",
)
PASSING_CHECKS = json.dumps([{"name": "tests", "bucket": "pass", "state": "SUCCESS"}])
PR_URL = "https://github.com/holon-org/holon-repo/pull/42"


class RecordingGh:
    def __init__(
        self,
        *,
        head_sha: str = "1111aaaa",
        pr_body: str = "Summary\n\nCloses #1502\n",
        diff_paths: list[str] | None = None,
        issue_body: str = "",
        issue_comments: list[dict[str, Any]] | None = None,
    ) -> None:
        self.calls: list[list[str]] = []
        self.head_sha = head_sha
        self.pr_body = pr_body
        self.diff_paths = list(diff_paths) if diff_paths is not None else [CALIBRATION_PATH, "src/feature.py"]
        self.names_only_answers: list[SimpleNamespace] = []
        self.files_listing: SimpleNamespace | None = None
        self.issue_body = issue_body
        self.issue_comments = list(issue_comments or [])
        self.issue_view_fail = False
        self.slice_cards: dict[str, dict[str, Any]] = {}
        self.pr_comments: list[str] = []
        self._next_comment_id = 500

    def __call__(self, cmd: list[str], **_kwargs: Any) -> SimpleNamespace:
        self.calls.append(list(cmd))
        args = cmd[1:]
        key = " ".join(args[:2])
        handlers = {
            "pr view": self._handle_pr_view,
            "pr diff": self._handle_pr_diff,
            "pr checks": lambda _a: SimpleNamespace(returncode=0, stdout=PASSING_CHECKS, stderr=""),
            "pr comment": self._handle_pr_comment,
            "pr edit": self._handle_pr_edit,
            "issue view": self._handle_issue_view,
            "issue edit": self._handle_issue_edit,
            "issue comment": self._handle_issue_comment,
        }
        if key in handlers:
            return handlers[key](args)
        if args[0] == "api" and "-X" in args and args[args.index("-X") + 1] == "PATCH":
            return self._handle_patch_comment(args)
        if args[0] == "api" and len(args) == 2 and "issues/comments/" in args[1]:
            return self._handle_get_comment(args)
        if key == "api --paginate" and self.files_listing is not None:
            return self.files_listing
        raise AssertionError(f"unexpected gh argv {cmd}")

    def _handle_pr_diff(self, args: list[str]) -> SimpleNamespace:
        if "--name-only" in args:
            if self.names_only_answers:
                return self.names_only_answers.pop(0)
            return SimpleNamespace(returncode=0, stdout="\n".join(self.diff_paths) + "\n", stderr="")
        raise AssertionError(f"the gate reads no patch: {args}")

    def _handle_pr_comment(self, args: list[str]) -> SimpleNamespace:
        self.pr_comments.append(args[args.index("--body") + 1])
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def _handle_pr_edit(self, args: list[str]) -> SimpleNamespace:
        self.pr_body = args[args.index("--body") + 1]
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def _handle_issue_view(self, args: list[str]) -> SimpleNamespace:
        if self.issue_view_fail:
            return SimpleNamespace(returncode=1, stdout="", stderr="issue view error")
        if args[2] in self.slice_cards:
            return SimpleNamespace(returncode=0, stdout=json.dumps(self.slice_cards[args[2]]), stderr="")
        payload = {"body": self.issue_body, "comments": self.issue_comments}
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    def _handle_issue_edit(self, args: list[str]) -> SimpleNamespace:
        self.issue_body = args[args.index("--body") + 1]
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def _handle_issue_comment(self, args: list[str]) -> SimpleNamespace:
        self._next_comment_id += 1
        self.issue_comments.append({"id": self._next_comment_id, "body": args[args.index("--body") + 1]})
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def _handle_pr_view(self, args: list[str]) -> SimpleNamespace:
        fields = args[args.index("--json") + 1] if "--json" in args else ""
        if fields == "body":
            return SimpleNamespace(returncode=0, stdout=json.dumps({"body": self.pr_body}), stderr="")
        payload = {
            "number": 42,
            "state": "OPEN",
            "isDraft": False,
            "headRefOid": self.head_sha,
            "baseRefName": "main",
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "comments": [],
            "url": PR_URL,
        }
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    def _handle_get_comment(self, args: list[str]) -> SimpleNamespace:
        cid = int(args[1].rsplit("/", 1)[-1])
        bodies = [c["body"] for c in self.issue_comments if cid in (c.get("id"), c.get("databaseId"))]
        return SimpleNamespace(
            returncode=0 if bodies else 1, stdout=json.dumps({"body": next(iter(bodies), "")}), stderr=""
        )

    def _handle_patch_comment(self, args: list[str]) -> SimpleNamespace:
        endpoint = next(arg for arg in args if "issues/comments/" in arg)
        cid = int(endpoint.rsplit("/", 1)[-1])
        body_arg = args[args.index("-f") + 1]
        new_body = body_arg.removeprefix("body=")
        for comment in self.issue_comments:
            if comment.get("id") == cid or comment.get("databaseId") == cid:
                comment["body"] = new_body
                return SimpleNamespace(returncode=0, stdout="{}", stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="not found")

    def subcommands(self) -> list[str]:
        return [" ".join(call[1:3]) for call in self.calls]


def _make_context(tmp_path: Path, *, work_item: int | None = 1502, closing_issue: str | None = None) -> FlowContext:
    intent: dict[str, Any] = {"slug": "demo-acceptance"}
    if work_item is not None:
        intent["work_item"] = work_item
    return FlowContext(
        target_worktree=str(tmp_path),
        intent_data=intent,
        execution_branch=EXECUTION_BRANCH,
        closing_issue=closing_issue,
        token_reduce=False,
    )


def _wire_gate(monkeypatch: pytest.MonkeyPatch, gh: RecordingGh) -> list[tuple[str, int]]:
    notices: list[tuple[str, int]] = []
    adapter = GitHubAdapter(repo_dir="/repo", run=gh)
    monkeypatch.setattr(terminal_mod, "GitHubAdapter", lambda _repo, _proxy: adapter)
    monkeypatch.setattr(terminal_mod, "send_completion_notice", lambda slug, pr: notices.append((slug, pr)))
    monkeypatch.setattr(
        terminal_mod,
        "move_card_to_in_review",
        lambda _adapter, _ctx: {"moved": False, "reason": "no_linked_issue"},
    )
    return notices


def test_all_met_boxes_tick_issue_post_resolution_comment_and_mark_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue_body = (
        "## Acceptance Criteria\n"
        "- [ ] Update `src/feature.py` with new handler\n"
        "- [ ] Tests via uv run pytest pass\n"
        "- [ ] Wire `feature_handler` into the gate\n"
    )
    diff_paths = [CALIBRATION_PATH, "src/feature.py", "tests/test_feature.py"]
    gh = RecordingGh(head_sha="abc1234", diff_paths=diff_paths, issue_body=issue_body)
    notices = _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}

    exit_code = apply_terminal_gate(_make_context(tmp_path), 0, result)

    assert exit_code == 0
    assert "- [x] Update `src/feature.py` with new handler" in gh.issue_body
    assert "- [x] Tests via uv run pytest pass" in gh.issue_body
    assert "- [x] Wire `feature_handler` into the gate" in gh.issue_body
    assert gh.issue_body.startswith(f"## Pull request\n\n{PR_URL} at head `abc1234`\n\nAll 3 acceptance criteria met\n")
    assert len(gh.issue_comments) == 1
    comment_body = gh.issue_comments[0]["body"]
    assert "PR #42" in comment_body
    assert "`abc1234`" in comment_body
    assert "<!-- holon-acceptance-sync:pr-42 -->" in comment_body
    assert len(gh.pr_comments) == 1
    assert "Flow finished" in gh.pr_comments[0]
    assert notices == [("demo-acceptance", 42)]
    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    assert state["status"] == "ready"
    assert state["acceptance_verification"]["all_met"] is True
    assert state["acceptance_verification"]["head_sha"] == "abc1234"
    assert len(state["acceptance_verification"]["boxes"]) == 3
    assert state["acceptance_verification"]["verified"] is True
    assert state["acceptance_verification"]["summary"] == "All 3 acceptance criteria met"


def test_unmet_box_rewrites_closes_to_refs_names_it_on_the_issue_and_still_reports_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    issue_body = "- [ ] Update `src/feature.py`\n- [ ] Add `src/missing_module.py`\n"
    gh = RecordingGh(head_sha="deadbeef", pr_body="Details\n\nCloses #1502\n", issue_body=issue_body)
    notices = _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}

    exit_code = apply_terminal_gate(_make_context(tmp_path), 0, result)

    assert exit_code == 0
    assert "- [x] Update `src/feature.py`" in gh.issue_body
    assert "- [ ] Add `src/missing_module.py`" in gh.issue_body
    assert gh.issue_body.startswith(
        f"## Pull request\n\n{PR_URL} at head `deadbeef`\n\n"
        "Partial: 1 of 2 acceptance criteria met\n\n"
        "- Add `src/missing_module.py`: this pull request cannot meet it"
        " (named file not in the diff: src/missing_module.py); to be delivered in a follow-up slice of #1502\n"
    )
    assert "Refs #1502" in gh.pr_body
    assert "Closes #1502" not in gh.pr_body
    assert len(gh.pr_comments) == 1 and "Flow finished" in gh.pr_comments[0]
    assert notices == [("demo-acceptance", 42)]
    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    assert state["status"] == "ready"
    assert state["acceptance_verification"]["all_met"] is False
    assert state["acceptance_verification"]["verified"] is True
    assert state["acceptance_verification"]["summary"] == "Partial: 1 of 2 acceptance criteria met"
    assert state["acceptance_verification"]["unmet_boxes"] == ["Add `src/missing_module.py`"]
    stderr = capsys.readouterr().err
    assert "Add `src/missing_module.py`" in stderr


def test_new_head_reverification_updates_ticks_and_patches_existing_comment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue_body = "- [ ] Update `src/feature.py`\n- [ ] Add `src/followup.py`\n"
    gh = RecordingGh(head_sha="1111aaaa", issue_body=issue_body)
    notices = _wire_gate(monkeypatch, gh)
    ctx = _make_context(tmp_path)

    assert apply_terminal_gate(ctx, 0, {}) == 0
    assert len(gh.issue_comments) == 1
    assert "`1111aaaa`" in gh.issue_comments[0]["body"]
    assert "- [ ] Add `src/followup.py`" in gh.issue_body
    assert "`1111aaaa`\n\nPartial: 1 of 2 acceptance criteria met" in gh.issue_body

    gh.head_sha = "2222bbbb"
    gh.diff_paths.append("src/followup.py")
    assert apply_terminal_gate(ctx, 0, {}) == 0

    assert "- [x] Add `src/followup.py`" in gh.issue_body
    assert gh.issue_body.count("## Pull request") == 1
    assert "`2222bbbb`\n\nAll 2 acceptance criteria met" in gh.issue_body
    assert "1111aaaa" not in gh.issue_body and "Partial" not in gh.issue_body
    assert len(gh.issue_comments) == 1
    assert "`2222bbbb`" in gh.issue_comments[0]["body"]
    assert "All acceptance criteria met" in gh.issue_comments[0]["body"]
    assert any(call[1:4] == ["api", "-X", "PATCH"] for call in gh.calls)
    assert notices == [("demo-acceptance", 42), ("demo-acceptance", 42)]


@pytest.mark.parametrize(
    "issue_body",
    [
        "- [ ] Update `src/feature.py`\n",
        "- [ ] Update `src/feature.py`\n- [ ] Add `src/missing_module.py`",
        "## Pull request\n\nwritten by hand\n\n## Criteria\n\n- [ ] Update `src/feature.py`\n\n## Notes\n",
    ],
    ids=["all_met", "partly_met_without_final_newline", "hand_written_section_text_kept"],
)
def test_same_head_rerun_is_idempotent_with_no_redundant_mutations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, issue_body: str
) -> None:
    gh = RecordingGh(head_sha="3333cccc", issue_body=issue_body)
    _wire_gate(monkeypatch, gh)
    ctx = _make_context(tmp_path)

    assert apply_terminal_gate(ctx, 0, {}) == 0
    body_after_the_first_run = gh.issue_body
    assert body_after_the_first_run.count("## Pull request") == 1
    assert body_after_the_first_run.endswith(issue_body.partition("- [ ]")[2])
    assert ("written by hand" in body_after_the_first_run) is ("written by hand" in issue_body)
    pr_body_after_the_first_run = gh.pr_body
    gh.calls.clear()

    assert apply_terminal_gate(ctx, 0, {}) == 0
    assert gh.issue_body == body_after_the_first_run
    assert "issue edit" not in gh.subcommands()
    assert "issue comment" not in gh.subcommands()
    assert gh.pr_body == pr_body_after_the_first_run
    assert not any(call[1] == "api" for call in gh.calls)


@pytest.mark.parametrize(
    "heading_before_the_check_list",
    ["", "### Criteria\n\n", "# Criteria\n\n"],
    ids=["check_list", "third_level_heading", "first_level_heading"],
)
def test_a_hand_written_section_without_the_end_marker_keeps_its_text_and_what_follows_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, heading_before_the_check_list: str
) -> None:
    hand_written_section = "## Pull request\n\nwritten by hand\n"
    after_the_section = f"{heading_before_the_check_list}- [ ] Update `src/feature.py`\n- [ ] Add `src/missing.py`\n"
    gh = RecordingGh(head_sha="3333cccc", issue_body=hand_written_section + after_the_section)
    _wire_gate(monkeypatch, gh)
    ctx = _make_context(tmp_path)
    rerun_result: dict[str, Any] = {}

    assert apply_terminal_gate(ctx, 0, {}) == 0
    assert apply_terminal_gate(ctx, 0, rerun_result) == 0

    section, _, following_text = gh.issue_body.partition("<!-- holon-pull-request-section:end -->\n\n")
    assert following_text == "written by hand\n" + after_the_section.replace("- [ ] Update", "- [x] Update")
    assert gh.issue_body.count("## Pull request") == 1
    assert "Partial: 1 of 2 acceptance criteria met" in section
    state = json.loads(Path(rerun_result["state_file"]).read_text(encoding="utf-8"))
    assert len(state["acceptance_verification"]["boxes"]) == 2


def test_fenced_code_blocks_ignored_and_comment_checkboxes_ticked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue_body = "```markdown\n- [ ] Not a real box `src/ignored.py`\n```\n- [ ] Update `src/feature.py`\n"
    comments = [{"id": 777, "body": "Follow-up:\n- [ ] Verify `src/extra.py`"}]
    gh = RecordingGh(
        head_sha="5555eeee",
        diff_paths=[CALIBRATION_PATH, "src/feature.py", "src/extra.py"],
        issue_body=issue_body,
        issue_comments=comments,
    )
    _wire_gate(monkeypatch, gh)

    assert apply_terminal_gate(_make_context(tmp_path), 0, {}) == 0
    assert "- [ ] Not a real box `src/ignored.py`" in gh.issue_body
    assert "- [x] Update `src/feature.py`" in gh.issue_body
    assert "- [x] Verify `src/extra.py`" in gh.issue_comments[0]["body"]
    assert any("issues/comments/777" in " ".join(call) for call in gh.calls)


def test_urls_and_slash_prose_are_not_misclassified_as_missing_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue_body = (
        "- [ ] Verify test/CI green per https://github.com/org/repo/issues/1502\n"
        "- [ ] Sync body/comments from http://example.com/docs/spec.py and update src/feature.py\n"
    )
    diff_paths = [CALIBRATION_PATH, "src/feature.py", "tests/test_feature.py"]
    gh = RecordingGh(head_sha="6666ffff", diff_paths=diff_paths, issue_body=issue_body)
    _wire_gate(monkeypatch, gh)
    assert apply_terminal_gate(_make_context(tmp_path), 0, {}) == 0
    assert gh.issue_body.count("- [x]") == 2


def test_issue_view_failure_fails_closed_without_mutations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gh = RecordingGh(head_sha="8888bbbb")
    gh.issue_view_fail = True
    notices = _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}

    assert apply_terminal_gate(_make_context(tmp_path), 0, result) == 1
    assert gh.pr_comments == [] and notices == []
    assert "issue edit" not in gh.subcommands() and "Closes #1502" not in gh.pr_body
    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    assert state["status"] == "not_ready"
    assert state["acceptance_verification"]["checked"] is True
    assert state["acceptance_verification"]["all_met"] is False
    assert state["acceptance_verification"] == {
        "checked": True,
        "all_met": False,
        "issue_number": 1502,
        "head_sha": "8888bbbb",
        "boxes": [],
        "unmet_boxes": ["failed to fetch linked issue #1502 for acceptance verification"],
        "error": "issue_fetch_failed",
    }
    assert state["cause"] == "unmet acceptance criteria on linked issue"


def test_a_path_on_a_later_page_of_a_too_large_pull_request_ticks_its_box(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = RecordingGh(issue_body="- [ ] Update `src/feature.py`\n- [ ] Add `src/on_second_page.py`\n")
    gh.names_only_answers = [DIFF_TOO_LARGE, DIFF_TOO_LARGE]
    pages = [
        [{"filename": CALIBRATION_PATH}, {"filename": "src/feature.py"}],
        [{"filename": "src/on_second_page.py"}],
    ]
    gh.files_listing = SimpleNamespace(returncode=0, stdout=json.dumps(pages), stderr="")
    _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}

    assert apply_terminal_gate(_make_context(tmp_path), 0, result) == 0
    assert "- [x] Add `src/on_second_page.py`" in gh.issue_body
    assert gh.subcommands().count("api --paginate") == 2
    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    assert state["status"] == "ready"


def test_unreadable_changed_paths_stop_the_acceptance_check_without_mutations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    issue_body = "- [ ] Update `src/feature.py`\n"
    pr_body = "Summary\n\nCloses #1502\n"
    gh = RecordingGh(issue_body=issue_body, pr_body=pr_body)
    readable_by_the_gate = SimpleNamespace(returncode=0, stdout=f"{CALIBRATION_PATH}\n", stderr="")
    gh.names_only_answers = [readable_by_the_gate, DIFF_TOO_LARGE]
    gh.files_listing = SimpleNamespace(returncode=1, stdout="", stderr="HTTP 403: Forbidden")
    notices = _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}

    assert apply_terminal_gate(_make_context(tmp_path), 0, result) == 1

    assert "issue view" in gh.subcommands()
    assert {"issue edit", "issue comment", "pr comment", "api -X"}.isdisjoint(gh.subcommands())
    assert (gh.issue_body, gh.issue_comments, gh.pr_body) == (issue_body, [], HELD_PR_BODY)
    assert gh.pr_comments == [] and notices == []
    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    assert state["status"] == "not_ready"
    assert "could not be read" in state["cause"] and "HTTP 403: Forbidden" in state["cause"]
    assert state["cause"] in state["next_action"]
    acceptance = state["acceptance_verification"]
    assert acceptance["all_met"] is False
    assert acceptance["error"] == "changed_paths_unreadable"
    assert acceptance["cause"] == state["cause"]
    assert acceptance["boxes"] == [] and acceptance["unmet_boxes"] == []
    stderr = capsys.readouterr().err
    assert f"Acceptance criteria not checked: {state['cause']}" in stderr
    assert "Unmet acceptance criteria" not in stderr


def test_trailing_slash_directory_tokens_match_or_fail_cleanly(tmp_path: Path) -> None:
    verdict = TerminalVerdict(
        ready=True, pr_number="42", head_sha="9999aaaa", ci={"failed": 0, "pending": 0, "total": 1}
    )
    ctx = _make_context(tmp_path)
    issue_body = "- [ ] Add command under `cli/commands/`\n- [ ] Touch package under `apps/sandbox-executor/`\n"

    gh_pass = RecordingGh(
        diff_paths=["apps/sandbox-executor/src/sandbox_executor/cli/commands/flow.py", "src/feature.py"],
        issue_body=issue_body,
    )
    res_pass = verify_and_sync_acceptance(GitHubAdapter(repo_dir="/repo", run=gh_pass), ctx, verdict)
    assert res_pass["all_met"] is True
    assert [b["met"] for b in res_pass["boxes"]] == [True, True]

    gh_fail = RecordingGh(
        diff_paths=["apps/sandbox-executor/src/sandbox_executor/cli/commands_extra/flow.py"],
        issue_body="- [ ] Add command under `cli/commands/`\n",
    )
    res_fail = verify_and_sync_acceptance(GitHubAdapter(repo_dir="/repo", run=gh_fail), ctx, verdict)
    assert res_fail["all_met"] is False
    assert res_fail["boxes"][0]["reason"] == "named file not in the diff: cli/commands/"


def test_a_reused_or_imported_path_keeps_a_met_verdict_only_when_the_diff_changes_it(tmp_path: Path) -> None:
    verdict = TerminalVerdict(
        ready=True, pr_number="42", head_sha="9999bbbb", ci={"failed": 0, "pending": 0, "total": 1}
    )
    ctx = _make_context(tmp_path)
    reuse_body = (
        "- [ ] Gate reuses entrypoint/review_markdown_gate.py for validation\n"
        "- [ ] Flow imports `entrypoint/review_markdown_gate.py`\n"
    )

    gh_missing = RecordingGh(diff_paths=["src/feature.py"], issue_body=reuse_body)
    res_missing = verify_and_sync_acceptance(GitHubAdapter(repo_dir="/repo", run=gh_missing), ctx, verdict)
    assert res_missing["all_met"] is False
    assert [b["reason"] for b in res_missing["boxes"]] == [
        "named file not in the diff: entrypoint/review_markdown_gate.py",
        "named file not in the diff: entrypoint/review_markdown_gate.py",
    ]
    assert ["gh", "pr", "diff", "42"] not in gh_missing.calls

    gh_changed = RecordingGh(diff_paths=["entrypoint/review_markdown_gate.py", "src/feature.py"], issue_body=reuse_body)
    res_changed = verify_and_sync_acceptance(GitHubAdapter(repo_dir="/repo", run=gh_changed), ctx, verdict)
    assert [b["met"] for b in res_changed["boxes"]] == [True, True]


CLOSING_PR_BODY = "Summary\n\nCloses #1502\n"
HELD_PR_BODY = "Summary\n\nRefs #1502 <!-- holon-closes:1502 -->\n"
STORED_PLAN_METADATA_TAIL = (
    "\n## Plan & Validation Metadata\n"
    "- **Plan ID:** `P-1798034161-CLA-CF5.2`\n"
    "- **Expected Value (EV):** `53.36`\n"
    "- **Agent:** `claude-agent`\n"
    "- **Model:** `claude-fable-5-2`\n"
)


def test_a_closing_rewrite_of_a_stored_body_at_the_limit_shortens_only_the_file_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bullets = [f"- `src/module_{index:04d}.py`" for index in range(2000)]
    file_list = "\n".join([FILES_IN_SCOPE_HEADING, *bullets])
    after_the_summary = f"\n\n## Linked Issue\n\nFix #1502\n\n{file_list}\n{STORED_PLAN_METADATA_TAIL}"
    summary = "## Summary\n" + "x" * (GITHUB_PR_BODY_LIMIT - len("## Summary\n") - len(after_the_summary))
    stored_body = summary + after_the_summary
    assert len(stored_body.encode()) == GITHUB_PR_BODY_LIMIT
    gh = RecordingGh(pr_body=stored_body, issue_body="- [ ] Add `src/missing_module.py`\n")
    _wire_gate(monkeypatch, gh)

    assert apply_terminal_gate(_make_context(tmp_path), 0, {}) == 0

    assert len(gh.pr_body.encode()) <= GITHUB_PR_BODY_LIMIT
    assert "Fix #1502" not in gh.pr_body
    text_before_the_list, _, from_first_bullet = gh.pr_body.partition(f"{FILES_IN_SCOPE_HEADING}\n")
    held_reference = "Refs #1502 <!-- holon-closes:1502 Fix%20%231502 -->"
    assert text_before_the_list == f"{summary}\n\n## Linked Issue\n\n{held_reference}\n\n"
    assert from_first_bullet.endswith("\n" + STORED_PLAN_METADATA_TAIL)
    *listed, not_listed_line = from_first_bullet.removesuffix("\n" + STORED_PLAN_METADATA_TAIL).split("\n")
    assert 0 < len(listed) < len(bullets)
    assert listed == bullets[: len(listed)]
    assert not_listed_line == (
        f"- Not listed: {len(bullets) - len(listed)} more files"
        " (the full list exceeds GitHub's pull request body limit)"
    )


def test_the_issue_section_names_where_each_unmet_criterion_is_delivered_and_skips_a_superseded_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue_body = (
        "- [ ] Add `src/later.py` (slice: #11)\n"
        "- [ ] Add `src/missing_module.py`.\n"
        "- [ ] ~~Add `src/dropped.py`~~ superseded by #9\n"
        "- [ ] ~~Add~~ Rework `src/reworded.py`\n"
    )
    gh = RecordingGh(issue_body=issue_body)
    _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}

    assert apply_terminal_gate(_make_context(tmp_path), 0, result) == 0

    section, _, criteria = gh.issue_body.partition("<!-- holon-pull-request-section:end -->\n\n")
    assert criteria == issue_body
    assert "Partial: 0 of 3 acceptance criteria met" in section
    assert "- Add `src/later.py`: this pull request cannot meet it" in section
    assert "to be delivered in #11 (as named by the criterion; that card is not checked to exist)\n" in section
    assert (
        "- Add `src/missing_module.py`: this pull request cannot meet it"
        " (named file not in the diff: src/missing_module.py); to be delivered in a follow-up slice of #1502\n"
    ) in section
    assert "- ~~Add~~ Rework `src/reworded.py`: this pull request cannot meet it" in section
    assert "(named file not in the diff: src/reworded.py); to be delivered in a follow-up slice of #1502\n" in section
    assert "dropped" not in section and "- [" not in section
    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    assert [box["text"] for box in state["acceptance_verification"]["boxes"]] == [
        "Add `src/later.py` (slice: #11)",
        "Add `src/missing_module.py`.",
        "~~Add~~ Rework `src/reworded.py`",
    ]


def test_superseding_the_last_unmet_criterion_replaces_the_section_and_comment_of_the_earlier_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = RecordingGh(head_sha="1111aaaa", issue_body="- [ ] Add `src/dropped.py`\n")
    _wire_gate(monkeypatch, gh)
    ctx = _make_context(tmp_path)
    rerun_result: dict[str, Any] = {}

    assert apply_terminal_gate(ctx, 0, {}) == 0
    assert "`1111aaaa`\n\nPartial: 0 of 1 acceptance criteria met" in gh.issue_body
    superseded = "- [ ] ~~Add `src/dropped.py`~~ _superseded by #9_\n"
    gh.issue_body = gh.issue_body.replace("- [ ] Add `src/dropped.py`\n", superseded)
    gh.head_sha = "2222bbbb"
    assert apply_terminal_gate(ctx, 0, rerun_result) == 4

    section, _, criteria = gh.issue_body.partition("<!-- holon-pull-request-section:end -->\n\n")
    assert criteria == superseded
    assert section == f"## Pull request\n\n{PR_URL} at head `2222bbbb`\n\nNo acceptance criteria counted\n\n"
    assert [comment["body"] for comment in gh.issue_comments] == [
        "**No acceptance criteria counted** — verified against PR #42 at head `2222bbbb`."
        "\n\n\n<!-- holon-acceptance-sync:pr-42 -->"
    ]
    acceptance = json.loads(Path(rerun_result["state_file"]).read_text(encoding="utf-8"))["acceptance_verification"]
    assert "verified" not in acceptance and acceptance["boxes"] == []
    assert acceptance["error"] == "acceptance_criteria_not_parsed"


def test_an_issue_without_a_counted_criterion_or_an_earlier_section_is_refused_without_a_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = RecordingGh(issue_body="Notes only\n\n- [ ] ~~Add `src/dropped.py`~~ superseded by #9\n")
    _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}

    assert apply_terminal_gate(_make_context(tmp_path), 0, result) == 4

    assert not {"issue edit", "issue comment", "pr comment"} & set(gh.subcommands())
    assert gh.issue_body.startswith("Notes only\n") and gh.issue_comments == []
    acceptance = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))["acceptance_verification"]
    assert "verified" not in acceptance and acceptance["boxes"] == [] and "summary" not in acceptance
    assert acceptance["error"] == "acceptance_criteria_not_parsed"


def test_a_criterion_the_engine_cannot_check_from_the_diff_exits_with_the_waiting_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from sandbox_executor.cli.commands._flow_terminal_record import RecordedVerdicts

    monkeypatch.setattr(acceptance_mod, "recorded_verdicts", lambda *_args: RecordedVerdicts())
    gh = RecordingGh(issue_body="- [ ] No docstrings anywhere\n")
    _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}

    assert apply_terminal_gate(_make_context(tmp_path), 0, result) == 4

    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    assert state["status"] == "awaiting_independent_check"
    assert state["acceptance_verification"]["error"] == "acceptance_unverified"
    assert "finished, waits for the independent check: " in capsys.readouterr().err
    assert gh.pr_comments == []


def test_a_criterion_absent_from_the_intent_criteria_is_unmet_and_never_ticked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue_body = "- [ ] Update `src/feature.py` (slice: #11)\n- [ ] Refresh `plans/` for another intent\n"
    gh = RecordingGh(diff_paths=[CALIBRATION_PATH, "src/feature.py"], issue_body=issue_body)
    _wire_gate(monkeypatch, gh)
    ctx = _make_context(tmp_path)
    ctx.intent_data["acceptance_criteria"] = ["Update src/feature.py."]
    result: dict[str, Any] = {}

    assert apply_terminal_gate(ctx, 0, result) == 0

    assert "- [ ] Update `src/feature.py` (slice: #11)\n" in gh.issue_body
    assert "- [ ] Refresh `plans/` for another intent\n" in gh.issue_body
    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    assert [(box["met"], box["reason"]) for box in state["acceptance_verification"]["boxes"]] == [
        (False, "delivered by its slice card: #11"),
        (False, "not among the acceptance criteria of this intent"),
    ]


def test_a_ticked_criterion_without_a_recorded_acceptance_check_keeps_its_tick_and_blocks_the_card_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(acceptance_mod, "recorded_verdicts", recorded_verdicts)
    issue_body = "- [x] General readiness verified\n- [x] Rollout agreed with the maintainer\n"
    attesting_comment = {"id": 778, "body": "Met: Rollout agreed with the maintainer (PR #40 at head 0a1b2c3d)"}
    gh = RecordingGh(pr_body=CLOSING_PR_BODY, issue_body=issue_body, issue_comments=[attesting_comment])
    _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}

    assert apply_terminal_gate(_make_context(tmp_path), 0, result) == 1

    assert gh.issue_body == issue_body
    assert gh.pr_body == HELD_PR_BODY and "pr comment" not in gh.subcommands()
    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    assert state["status"] == "not_ready"
    assert state["acceptance_verification"]["error"] == "acceptance_check_record_missing"
    assert "the review loop recorded no acceptance check" in state["cause"]


def test_a_criterion_unticked_after_its_met_report_stays_unticked_on_every_rerun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = RecordingGh(issue_body="- [ ] Update `src/feature.py`\n")
    _wire_gate(monkeypatch, gh)
    ctx = _make_context(tmp_path)
    assert apply_terminal_gate(ctx, 0, {}) == 0
    assert "- [x] Update `src/feature.py`" in gh.issue_body
    gh.issue_body = gh.issue_body.replace("- [x] Update", "- [ ] Update")

    for _rerun in range(2):
        assert apply_terminal_gate(ctx, 0, {}) == 0
        assert "- [ ] Update `src/feature.py`" in gh.issue_body
        assert "- unmet: Update `src/feature.py` (unticked after an earlier met report" in gh.issue_comments[0]["body"]


def test_an_unverified_run_whose_comment_tick_fails_writes_no_met_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(acceptance_mod, "pull_request_is_merged", lambda _adapter, _number: None)
    earlier = {"id": 779, "body": "- met: Rollout agreed\n\n<!-- holon-acceptance-sync:pr-40 -->"}
    follow_up = {"id": 780, "body": "Follow-up:\n- [ ] Verify `src/extra.py`"}
    gh = RecordingGh(
        diff_paths=[CALIBRATION_PATH, "src/extra.py", "src/feature.py"],
        issue_body="- [x] Rollout agreed\n",
        issue_comments=[earlier, follow_up],
    )
    monkeypatch.setattr(gh, "_handle_patch_comment", lambda _args: SimpleNamespace(returncode=1, stdout="", stderr=""))
    _wire_gate(monkeypatch, gh)

    apply_terminal_gate(_make_context(tmp_path), 0, {})

    assert "- [ ] Verify `src/extra.py`" in gh.issue_comments[1]["body"]
    assert "issue comment" not in gh.subcommands()
    assert not any("pr-42" in comment["body"] for comment in gh.issue_comments)


def test_a_ticked_box_an_earlier_merged_pull_request_attests_is_not_asked_of_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked_of_record: list[list[str]] = []
    judge = acceptance_mod.recorded_verdicts

    def recording(context: FlowContext, repo_dir: str, head_sha: str, asked: Any) -> Any:
        asked_of_record.append(list(asked))
        return judge(context, repo_dir, head_sha, asked)

    monkeypatch.setattr(acceptance_mod, "recorded_verdicts", recording)
    monkeypatch.setattr(acceptance_mod, "pull_request_is_merged", lambda _adapter, number: number == "40")
    earlier = {"id": 779, "body": "- met: Rollout agreed\n\n<!-- holon-acceptance-sync:pr-40 -->"}
    gh = RecordingGh(
        diff_paths=[CALIBRATION_PATH, "src/feature.py"],
        issue_body="- [x] Rollout agreed\n- [ ] Update `src/feature.py`\n",
        issue_comments=[earlier],
    )
    _wire_gate(monkeypatch, gh)

    assert apply_terminal_gate(_make_context(tmp_path), 0, {}) == 0

    assert asked_of_record == [["Update `src/feature.py`"]]
    assert "- [x] Update `src/feature.py`" in gh.issue_body
    assert "- attested: Rollout agreed" in gh.issue_comments[-1]["body"]


def test_evidence_with_commas_round_trips_as_a_list_and_holds_unticked_box(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sandbox_executor.acceptance_contract import MET, CriterionVerdict
    from sandbox_executor.cli.commands._flow_terminal_record import RecordedVerdicts
    from sandbox_executor.flow.issue_criteria import normalised_criterion

    criterion = "Update `src/feature.py`"
    verdict = CriterionVerdict(
        criterion, MET, "verified", evidence=("src/feature.py", "tests/test_feature.py::test_cases[a, b]")
    )
    recorded = RecordedVerdicts(by_criterion={normalised_criterion(criterion): verdict})
    monkeypatch.setattr(acceptance_mod, "recorded_verdicts", lambda *_a, **_k: recorded)
    monkeypatch.setattr(
        acceptance_mod,
        "cited_test_exists",
        lambda _repo, _base, _head, item: item == "tests/test_feature.py::test_cases[a, b]",
    )
    gh = RecordingGh(diff_paths=[CALIBRATION_PATH, "src/feature.py"], issue_body=f"- [ ] {criterion}\n")
    _wire_gate(monkeypatch, gh)
    ctx = _make_context(tmp_path)

    assert apply_terminal_gate(ctx, 0, {}) == 0
    assert f"- [x] {criterion}" in gh.issue_body
    gh.issue_body = gh.issue_body.replace(f"- [x] {criterion}", f"- [ ] {criterion}")

    assert apply_terminal_gate(ctx, 0, {}) == 0
    assert f"- [ ] {criterion}" in gh.issue_body
    assert f"- unmet: {criterion} (unticked after an earlier met report" in gh.issue_comments[0]["body"]


@pytest.mark.parametrize(
    ("next_evidence", "expected_ticked"),
    [
        (("src/feature.py", "the same sentence reworded cleanly"), False),
        (("src/feature.py", "test_does_not_exist_anywhere"), False),
        (("src/feature.py", "src/extra.py"), True),
        (("src/feature.py", "tests/test_feature.py::test_new_case"), True),
    ],
    ids=[
        "reworded_prose_stays_unticked",
        "invented_test_stays_unticked",
        "new_head_file_reticks",
        "new_test_name_reticks",
    ],
)
def test_unticked_criterion_requires_new_head_file_or_test_not_reworded_prose(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    next_evidence: tuple[str, ...],
    expected_ticked: bool,
) -> None:
    from sandbox_executor.acceptance_contract import MET, CriterionVerdict
    from sandbox_executor.cli.commands._flow_terminal_record import RecordedVerdicts
    from sandbox_executor.flow.issue_criteria import normalised_criterion

    criterion = "Update `src/feature.py`"
    current = [CriterionVerdict(criterion, MET, "verified", evidence=("src/feature.py",))]
    monkeypatch.setattr(
        acceptance_mod,
        "recorded_verdicts",
        lambda *_a, **_k: RecordedVerdicts(by_criterion={normalised_criterion(criterion): current[0]}),
    )
    monkeypatch.setattr(
        acceptance_mod,
        "cited_test_exists",
        lambda _repo, _base, _head, item: item == "tests/test_feature.py::test_new_case",
    )
    monkeypatch.setattr(
        acceptance_mod,
        "test_exists_at_head",
        lambda _repo, _head, item: item == "tests/test_feature.py::test_new_case",
    )
    monkeypatch.setattr(acceptance_mod, "file_exists_at_head", lambda _repo, _head, path: path == "src/extra.py")
    gh = RecordingGh(diff_paths=[CALIBRATION_PATH, "src/feature.py", "src/extra.py"], issue_body=f"- [ ] {criterion}\n")
    _wire_gate(monkeypatch, gh)
    ctx = _make_context(tmp_path)

    assert apply_terminal_gate(ctx, 0, {}) == 0
    gh.issue_body = gh.issue_body.replace(f"- [x] {criterion}", f"- [ ] {criterion}")
    current[0] = CriterionVerdict(criterion, MET, "verified again", evidence=next_evidence)

    assert apply_terminal_gate(ctx, 0, {}) == 0
    assert (f"- [x] {criterion}" in gh.issue_body) is expected_ticked


def test_legacy_resolution_comment_without_structured_marker_still_holds_unticked_box(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sandbox_executor.acceptance_contract import MET, CriterionVerdict
    from sandbox_executor.cli.commands._flow_terminal_record import RecordedVerdicts
    from sandbox_executor.flow.issue_criteria import normalised_criterion

    criterion = "Update `src/feature.py`"
    verdict = CriterionVerdict(criterion, MET, "verified", evidence=("src/feature.py",))
    recorded = RecordedVerdicts(by_criterion={normalised_criterion(criterion): verdict})
    monkeypatch.setattr(acceptance_mod, "recorded_verdicts", lambda *_a, **_k: recorded)
    legacy = {
        "id": 701,
        "body": (
            "**All acceptance criteria met** — verified against PR #42 at head `1111aaaa`.\n\n"
            f"- met: {criterion} (evidence: src/feature.py)\n\n"
            "<!-- holon-acceptance-sync:pr-42 -->"
        ),
    }
    gh = RecordingGh(
        diff_paths=[CALIBRATION_PATH, "src/feature.py"],
        issue_body=f"- [ ] {criterion}\n",
        issue_comments=[legacy],
    )
    _wire_gate(monkeypatch, gh)

    assert apply_terminal_gate(ctx := _make_context(tmp_path), 0, {}) == 0
    assert f"- [ ] {criterion}" in gh.issue_body
    assert "- unmet: Update `src/feature.py` (unticked after an earlier met report" in gh.issue_comments[0]["body"]
    assert apply_terminal_gate(ctx, 0, {}) == 0
    assert f"- [ ] {criterion}" in gh.issue_body


def test_unticked_criterion_with_empty_earlier_evidence_stays_held_beside_another_met_criterion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sandbox_executor.acceptance_contract import MET, NOT_SHOWN_BY_DIFF, CriterionVerdict
    from sandbox_executor.cli.commands._flow_terminal_record import RecordedVerdicts
    from sandbox_executor.flow.issue_criteria import normalised_criterion

    held_criterion = "`uv run pytest` passes"
    met_criterion = "Update `src/feature.py`"
    recorded = RecordedVerdicts(
        by_criterion={
            normalised_criterion(held_criterion): CriterionVerdict(
                held_criterion, NOT_SHOWN_BY_DIFF, "runs in CI", evidence=()
            ),
            normalised_criterion(met_criterion): CriterionVerdict(
                met_criterion, MET, "verified", evidence=("src/feature.py",)
            ),
        }
    )
    monkeypatch.setattr(acceptance_mod, "recorded_verdicts", lambda *_a, **_k: recorded)
    gh = RecordingGh(
        diff_paths=[CALIBRATION_PATH, "src/feature.py"],
        issue_body=f"- [ ] {held_criterion}\n- [ ] {met_criterion}\n",
    )
    _wire_gate(monkeypatch, gh)
    ctx = _make_context(tmp_path)

    assert apply_terminal_gate(ctx, 0, {}) == 0
    assert f"- [x] {held_criterion}" in gh.issue_body
    gh.issue_body = gh.issue_body.replace(f"- [x] {held_criterion}", f"- [ ] {held_criterion}")

    for _rerun in range(2):
        assert apply_terminal_gate(ctx, 0, {}) == 0
        assert f"- [ ] {held_criterion}" in gh.issue_body
        assert f"- [x] {met_criterion}" in gh.issue_body
