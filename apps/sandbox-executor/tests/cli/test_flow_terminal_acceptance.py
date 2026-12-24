from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.cli.commands import _flow_terminal as terminal_mod
from sandbox_executor.cli.commands._flow_terminal import apply_terminal_gate
from sandbox_executor.cli.commands._flow_terminal_acceptance import verify_and_sync_acceptance
from sandbox_executor.cli.commands._flow_terminal_gate import TerminalVerdict
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.pr_body_limit import FILES_IN_SCOPE_HEADING, GITHUB_PR_BODY_LIMIT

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
        self.full_diff_answer: SimpleNamespace | None = None
        self.diff_text = ""
        self.diff_fail = False
        self.issue_body = issue_body
        self.issue_comments = list(issue_comments or [])
        self.issue_view_fail = False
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
        if key == "api --paginate" and self.files_listing is not None:
            return self.files_listing
        raise AssertionError(f"unexpected gh argv {cmd}")

    def _handle_pr_diff(self, args: list[str]) -> SimpleNamespace:
        if "--name-only" in args:
            if self.names_only_answers:
                return self.names_only_answers.pop(0)
            return SimpleNamespace(returncode=0, stdout="\n".join(self.diff_paths) + "\n", stderr="")
        if self.full_diff_answer is not None:
            return self.full_diff_answer
        if self.diff_fail:
            return SimpleNamespace(returncode=1, stdout="", stderr="diff error")
        return SimpleNamespace(returncode=0, stdout=self.diff_text, stderr="")

    def _handle_pr_comment(self, args: list[str]) -> SimpleNamespace:
        self.pr_comments.append(args[args.index("--body") + 1])
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def _handle_pr_edit(self, args: list[str]) -> SimpleNamespace:
        self.pr_body = args[args.index("--body") + 1]
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def _handle_issue_view(self, _args: list[str]) -> SimpleNamespace:
        if self.issue_view_fail:
            return SimpleNamespace(returncode=1, stdout="", stderr="issue view error")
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


def _make_context(
    tmp_path: Path, *, work_item: int | None = 1502, closing_issue: str | None = None, dry_run: bool = False
) -> FlowContext:
    intent: dict[str, Any] = {"slug": "demo-acceptance"}
    if work_item is not None:
        intent["work_item"] = work_item
    return FlowContext(
        target_worktree=str(tmp_path),
        intent_data=intent,
        execution_branch=EXECUTION_BRANCH,
        closing_issue=closing_issue,
        dry_run=dry_run,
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
    gh.diff_text = "+def feature_handler():\n+    return True\n"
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
    assert "Ready to merge" in gh.pr_comments[0]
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
    assert len(gh.pr_comments) == 1 and "Ready to merge" in gh.pr_comments[0]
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


def test_no_issue_and_dry_run_passthrough(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gh = RecordingGh(head_sha="4444dddd")
    _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}

    assert apply_terminal_gate(_make_context(tmp_path, work_item=None), 0, result) == 0
    assert "issue view" not in gh.subcommands()
    assert "pr edit" not in gh.subcommands()
    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    assert "acceptance_verification" not in state

    adapter = GitHubAdapter(repo_dir="/repo", run=gh)
    verdict = TerminalVerdict(
        ready=True, pr_number="42", head_sha="4444dddd", ci={"failed": 0, "pending": 0, "total": 1}
    )
    dry_res = verify_and_sync_acceptance(adapter, _make_context(tmp_path, work_item=1502, dry_run=True), verdict)
    assert dry_res == {"checked": False, "all_met": True, "boxes": []}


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


def test_symbol_box_verification_present_missing_and_diff_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    verdict = TerminalVerdict(
        ready=True, pr_number="42", head_sha="7777aaaa", ci={"failed": 0, "pending": 0, "total": 1}
    )
    ctx = _make_context(tmp_path, work_item=None, closing_issue="org/repo#1502")
    body = "- [ ] Wire `present_fn` handler\n- [ ] Wire `missing_fn` handler\n"

    gh = RecordingGh(issue_body=body)
    gh.diff_text = "+def present_fn():\n+    pass\n"
    res = verify_and_sync_acceptance(GitHubAdapter(repo_dir="/repo", run=gh), ctx, verdict)
    assert res["issue_number"] == 1502 and res["all_met"] is False
    assert [b["met"] for b in res["boxes"]] == [True, False]
    assert res["boxes"][1]["reason"] == "missing symbol in diff: missing_fn"

    gh_fail = RecordingGh(issue_body="- [ ] Wire `present_fn` handler\n")
    gh_fail.diff_fail = True
    _wire_gate(monkeypatch, gh_fail)
    result: dict[str, Any] = {}
    assert apply_terminal_gate(ctx, 0, result) == 1
    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    assert state["acceptance_verification"]["boxes"][0]["reason"] == "pr_diff_unavailable"
    assert gh_fail.pr_comments == []
    assert state["acceptance_verification"]["unmet_boxes"] == []
    assert gh_fail.pr_body == "Summary\n\nRefs #1502 <!-- holon-closes:1502 -->\n"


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
        diff_paths=["apps/sandbox-executor/src/sandbox_executor/cli/commands/flow.py"],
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


def test_reused_and_imported_paths_check_pr_diff_without_relaxing_exact_paths(tmp_path: Path) -> None:
    verdict = TerminalVerdict(
        ready=True, pr_number="42", head_sha="9999bbbb", ci={"failed": 0, "pending": 0, "total": 1}
    )
    ctx = _make_context(tmp_path)
    reuse_body = (
        "- [ ] Gate reuses entrypoint/review_markdown_gate.py for validation\n"
        "- [ ] Flow imports `entrypoint/review_markdown_gate.py`\n"
    )

    gh_pass = RecordingGh(diff_paths=["src/feature.py"], issue_body=reuse_body)
    gh_pass.diff_text = "+from entrypoint.review_markdown_gate import validate_markdown\n"
    res_pass = verify_and_sync_acceptance(GitHubAdapter(repo_dir="/repo", run=gh_pass), ctx, verdict)
    assert res_pass["all_met"] is True
    assert [b["met"] for b in res_pass["boxes"]] == [True, True]
    assert ["gh", "pr", "diff", "42"] in gh_pass.calls

    gh_missing = RecordingGh(diff_paths=["src/feature.py"], issue_body=reuse_body)
    gh_missing.diff_text = "+def unrelated_helper():\n+    return True\n"
    res_missing = verify_and_sync_acceptance(GitHubAdapter(repo_dir="/repo", run=gh_missing), ctx, verdict)
    assert res_missing["all_met"] is False
    assert [b["reason"] for b in res_missing["boxes"]] == [
        "named file not in the diff: entrypoint/review_markdown_gate.py",
        "named file not in the diff: entrypoint/review_markdown_gate.py",
    ]

    gh_unavailable = RecordingGh(diff_paths=["src/feature.py"], issue_body=reuse_body)
    gh_unavailable.diff_fail = True
    res_unavailable = verify_and_sync_acceptance(GitHubAdapter(repo_dir="/repo", run=gh_unavailable), ctx, verdict)
    assert res_unavailable["all_met"] is False
    assert [b["reason"] for b in res_unavailable["boxes"]] == ["pr_diff_unavailable", "pr_diff_unavailable"]
    assert res_unavailable["unmet_boxes"] == []
    assert gh_unavailable.pr_body == "Summary\n\nCloses #1502\n"

    gh_strict = RecordingGh(
        diff_paths=["src/feature.py"],
        issue_body="- [ ] Update `entrypoint/review_markdown_gate.py`\n",
    )
    gh_strict.diff_text = "+from entrypoint.review_markdown_gate import validate_markdown\n"
    res_strict = verify_and_sync_acceptance(GitHubAdapter(repo_dir="/repo", run=gh_strict), ctx, verdict)
    assert res_strict["all_met"] is False
    assert res_strict["boxes"][0]["reason"] == "named file not in the diff: entrypoint/review_markdown_gate.py"


CLOSING_PR_BODY = "Summary\n\nCloses #1502\n"
HELD_PR_BODY = "Summary\n\nRefs #1502 <!-- holon-closes:1502 -->\n"
PATCHED_CALIBRATION = {"filename": CALIBRATION_PATH, "patch": "@@ -0,0 +1 @@\n+report"}
FEATURE_WITHOUT_PATCH = {"filename": "src/feature.py", "status": "modified", "changes": 4000}
DIFF_NOT_FOUND = SimpleNamespace(returncode=1, stdout="", stderr="HTTP 404: Not Found")
LISTING_REFUSED = SimpleNamespace(returncode=1, stdout="", stderr="HTTP 403: Forbidden")
LISTING_WITH_A_MISSING_PATCH = SimpleNamespace(
    returncode=0, stdout=json.dumps([[PATCHED_CALIBRATION], [FEATURE_WITHOUT_PATCH]]), stderr=""
)
LISTING_AT_THE_LIMIT = SimpleNamespace(returncode=0, stdout=json.dumps([[PATCHED_CALIBRATION] * 3000]), stderr="")
UNPROVEN_SYMBOL = "Wire `absent_fn` handler"
UNPROVEN_REUSED_PATH = "Gate reuses `entrypoint/absent_gate.py`"


def _gate_too_large_pull_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, second_page_patch: str
) -> tuple[int, RecordingGh, dict[str, Any]]:
    gh = RecordingGh(
        pr_body=CLOSING_PR_BODY,
        issue_body="- [ ] Wire `paged_fn` handler\n- [ ] Gate reuses `entrypoint/paged_gate.py`\n",
    )
    gh.names_only_answers = [DIFF_TOO_LARGE, DIFF_TOO_LARGE]
    gh.full_diff_answer = DIFF_TOO_LARGE
    pages = [[PATCHED_CALIBRATION], [{"filename": "src/on_second_page.py", "patch": second_page_patch}]]
    gh.files_listing = SimpleNamespace(returncode=0, stdout=json.dumps(pages), stderr="")
    _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}
    exit_code = apply_terminal_gate(_make_context(tmp_path), 0, result)
    return exit_code, gh, json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))


def test_symbol_and_reused_path_on_a_later_page_of_a_too_large_pull_request_are_ticked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exit_code, gh, state = _gate_too_large_pull_request(
        tmp_path, monkeypatch, "@@ -0,0 +1,2 @@\n+from entrypoint.paged_gate import gate\n+def paged_fn():"
    )

    assert exit_code == 0
    assert gh.issue_body.count("- [x]") == 2
    assert gh.pr_body == CLOSING_PR_BODY
    assert state["status"] == "ready"
    assert "error" not in state["acceptance_verification"]


def test_symbol_and_reused_path_absent_from_a_too_large_pull_request_are_unmet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exit_code, gh, state = _gate_too_large_pull_request(tmp_path, monkeypatch, "@@ -0,0 +1 @@\n+unrelated = 1")

    assert exit_code == 0
    assert gh.issue_body.count("- [ ]") == 2
    assert "Refs #1502" in gh.pr_body and "Closes" not in gh.pr_body
    acceptance = state["acceptance_verification"]
    assert [box["reason"] for box in acceptance["boxes"]] == [
        "missing symbol in diff: paged_fn",
        "named file not in the diff: entrypoint/paged_gate.py",
    ]
    assert len(acceptance["unmet_boxes"]) == 2
    assert {"error", "cause", "unreadable_boxes"}.isdisjoint(acceptance)


@pytest.mark.parametrize(
    ("diff_and_listing_answers", "failure_text"),
    [
        ((DIFF_NOT_FOUND, None), "HTTP 404: Not Found"),
        ((DIFF_TOO_LARGE, LISTING_REFUSED), "HTTP 403: Forbidden"),
        ((DIFF_TOO_LARGE, LISTING_WITH_A_MISSING_PATCH), "first: src/feature.py"),
        ((DIFF_TOO_LARGE, LISTING_AT_THE_LIMIT), "limit of 3000 files"),
    ],
    ids=["failed_diff", "refused_listing", "entry_without_patch", "listing_limit"],
)
def test_an_unreadable_patch_leaves_unproven_criteria_unchecked_without_a_rewrite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    diff_and_listing_answers: tuple[SimpleNamespace, SimpleNamespace | None],
    failure_text: str,
) -> None:
    issue_body = f"- [ ] {UNPROVEN_SYMBOL}\n- [ ] {UNPROVEN_REUSED_PATH}\n"
    gh = RecordingGh(pr_body=CLOSING_PR_BODY, issue_body=issue_body)
    gh.full_diff_answer, gh.files_listing = diff_and_listing_answers
    notices = _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}

    assert apply_terminal_gate(_make_context(tmp_path), 0, result) == 1

    assert notices == [] and gh.pr_comments == []
    assert "Unverified: 2 of 2 acceptance criteria could not be judged at this head" in gh.issue_body
    assert (gh.issue_body.endswith(f"-->\n\n{issue_body}"), gh.pr_body) == (True, HELD_PR_BODY)
    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    acceptance = state["acceptance_verification"]
    assert acceptance["all_met"] is False
    assert acceptance["unmet_boxes"] == []
    assert acceptance["unreadable_boxes"] == [UNPROVEN_SYMBOL, UNPROVEN_REUSED_PATH]
    assert acceptance["error"] == "pr_patch_unreadable"
    assert "could not be read completely" in acceptance["cause"] and failure_text in acceptance["cause"]
    comment_body = gh.issue_comments[0]["body"]
    assert comment_body.count("- not checked: ") == 2
    assert "- unmet: " not in comment_body
    assert "Acceptance criteria partially met" in comment_body
    assert state["status"] == "not_ready"
    assert state["cause"] == acceptance["cause"]
    assert state["next_action"] == f"clear the cause and rerun holon flow: {state['cause']}"
    stderr = capsys.readouterr().err
    assert f"Acceptance criteria not checked: {state['cause']}" in stderr
    assert "Unmet acceptance criteria" not in stderr


def test_a_partly_read_patch_ticks_only_the_symbol_it_proves(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gh = RecordingGh(pr_body=CLOSING_PR_BODY, issue_body=f"- [ ] Wire `read_fn` handler\n- [ ] {UNPROVEN_SYMBOL}\n")
    gh.full_diff_answer = DIFF_TOO_LARGE
    pages = [[{"filename": "src/read.py", "patch": "@@ -0,0 +1 @@\n+def read_fn():"}, FEATURE_WITHOUT_PATCH]]
    gh.files_listing = SimpleNamespace(returncode=0, stdout=json.dumps(pages), stderr="")
    _wire_gate(monkeypatch, gh)

    assert apply_terminal_gate(_make_context(tmp_path), 0, {}) == 1
    assert gh.issue_body.endswith(f"-->\n\n- [x] Wire `read_fn` handler\n- [ ] {UNPROVEN_SYMBOL}\n")
    assert gh.pr_body == HELD_PR_BODY


@pytest.mark.parametrize(
    ("full_diff_answer", "issue_body"),
    [
        (DIFF_TOO_LARGE, "- [ ] Wire `read_fn` handler\n- [ ] Gate reuses `entrypoint/read_gate.py`\n"),
        (DIFF_NOT_FOUND, "- [ ] Wire `feature` handler\n"),
    ],
    ids=["proven_by_the_part_that_was_read", "proven_by_a_changed_path"],
)
def test_an_unreadable_patch_does_not_block_criteria_that_are_already_proven(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, full_diff_answer: SimpleNamespace, issue_body: str
) -> None:
    gh = RecordingGh(issue_body=issue_body)
    gh.full_diff_answer = full_diff_answer
    read_patch = "@@ -0,0 +1,2 @@\n+from entrypoint.read_gate import gate\n+def read_fn():"
    pages = [[{"filename": "src/read.py", "patch": read_patch}, FEATURE_WITHOUT_PATCH]]
    gh.files_listing = SimpleNamespace(returncode=0, stdout=json.dumps(pages), stderr="")
    _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}

    assert apply_terminal_gate(_make_context(tmp_path), 0, result) == 0
    assert "- [ ]" not in gh.issue_body
    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    assert state["status"] == "ready"
    assert "error" not in state["acceptance_verification"]


def test_a_missing_path_beside_an_unreadable_symbol_still_rewrites_the_closing_keyword(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = RecordingGh(pr_body=CLOSING_PR_BODY, issue_body=f"- [ ] Add `src/absent.py`\n- [ ] {UNPROVEN_SYMBOL}\n")
    gh.full_diff_answer = DIFF_NOT_FOUND
    _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}

    assert apply_terminal_gate(_make_context(tmp_path), 0, result) == 1

    assert "Refs #1502" in gh.pr_body and "Closes" not in gh.pr_body
    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    assert state["acceptance_verification"]["unmet_boxes"] == ["Add `src/absent.py`"]
    assert state["acceptance_verification"]["unreadable_boxes"] == [UNPROVEN_SYMBOL]
    assert "HTTP 404: Not Found" in state["cause"]
    assert state["cause"] in state["next_action"] and "follow-up slice" in state["next_action"]
    stderr = capsys.readouterr().err
    assert f"Acceptance criteria not checked: {state['cause']}" in stderr
    unmet_list = stderr.partition("Unmet acceptance criteria (follow-up slice required):\n")[2]
    assert unmet_list.splitlines() == ["  - Add `src/absent.py`"]


def test_a_missing_plain_path_decides_a_criterion_that_also_names_an_unreadable_reused_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = RecordingGh(issue_body=f"- [ ] {UNPROVEN_REUSED_PATH} and updates `src/absent.py`\n")
    gh.full_diff_answer = DIFF_NOT_FOUND
    _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}

    assert apply_terminal_gate(_make_context(tmp_path), 0, result) == 0

    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    acceptance = state["acceptance_verification"]
    assert acceptance["boxes"][0]["reason"] == "named file not in the diff: src/absent.py"
    assert len(acceptance["unmet_boxes"]) == 1
    assert "error" not in acceptance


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
    assert text_before_the_list == f"{summary}\n\n## Linked Issue\n\nRefs #1502 <!-- holon-closes:1502 -->\n\n"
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
    assert apply_terminal_gate(ctx, 0, rerun_result) == 0

    section, _, criteria = gh.issue_body.partition("<!-- holon-pull-request-section:end -->\n\n")
    assert criteria == superseded
    assert section == f"## Pull request\n\n{PR_URL} at head `2222bbbb`\n\nNo acceptance criteria counted\n\n"
    assert [comment["body"] for comment in gh.issue_comments] == [
        "**No acceptance criteria counted** — verified against PR #42 at head `2222bbbb`."
        "\n\n\n<!-- holon-acceptance-sync:pr-42 -->"
    ]
    acceptance = json.loads(Path(rerun_result["state_file"]).read_text(encoding="utf-8"))["acceptance_verification"]
    assert acceptance["verified"] is True and acceptance["boxes"] == []
    assert acceptance["summary"] == "No acceptance criteria counted"


def test_an_issue_without_a_counted_criterion_or_an_earlier_section_is_verified_without_a_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = RecordingGh(issue_body="Notes only\n\n- [ ] ~~Add `src/dropped.py`~~ superseded by #9\n")
    _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}

    assert apply_terminal_gate(_make_context(tmp_path), 0, result) == 0

    assert not {"issue edit", "issue comment"} & set(gh.subcommands()) and gh.pr_body == CLOSING_PR_BODY
    assert gh.issue_body.startswith("Notes only\n") and gh.issue_comments == []
    acceptance = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))["acceptance_verification"]
    assert acceptance["verified"] is True and acceptance["boxes"] == [] and "summary" not in acceptance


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

    assert "- [x] Update `src/feature.py` (slice: #11)\n" in gh.issue_body
    assert "- [ ] Refresh `plans/` for another intent\n" in gh.issue_body
    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    assert [(box["met"], box["reason"]) for box in state["acceptance_verification"]["boxes"]] == [
        (True, "changed_path_matched"),
        (False, "not among the acceptance criteria of this intent"),
    ]


def test_a_ticked_criterion_without_evidence_or_attestation_is_unverified_and_keeps_its_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue_body = "- [x] General readiness verified\n- [x] Rollout agreed with the maintainer\n"
    attesting_comment = {"id": 778, "body": "Met: Rollout agreed with the maintainer (PR #40 at head 0a1b2c3d)"}
    gh = RecordingGh(pr_body=CLOSING_PR_BODY, issue_body=issue_body, issue_comments=[attesting_comment])
    _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}

    assert apply_terminal_gate(_make_context(tmp_path), 0, result) == 1

    assert gh.issue_body.endswith(f"-->\n\n{issue_body}") and "Unverified: 1 of 2" in gh.issue_body
    assert gh.pr_body == HELD_PR_BODY and "pr comment" not in gh.subcommands()
    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    assert "General readiness verified" in state["cause"]
    assert [(box["met"], box["reason"]) for box in state["acceptance_verification"]["boxes"]] == [
        (False, "the diff holds no checkable evidence"),
        (True, "attested_by_comment"),
    ]
