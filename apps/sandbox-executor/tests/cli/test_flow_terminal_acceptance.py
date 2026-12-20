from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.cli.commands import _flow_terminal as terminal_mod
from sandbox_executor.cli.commands._flow_terminal import apply_terminal_gate
from sandbox_executor.cli.commands._flow_terminal_acceptance import verify_and_sync_acceptance
from sandbox_executor.cli.commands._flow_terminal_gate import GateSeams, TerminalVerdict
from sandbox_executor.flow.calibrate_staleness import HeadMoveCheck
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.adapter import GitHubAdapter

EXECUTION_BRANCH = "I-1797779931-hac-terminal-acceptance-tick/P-1/E-1/_"
CALIBRATION_PATH = "plans/I-1797779931-hac-terminal-acceptance-tick/P-1/P-1_calibration.md"
PASSING_CHECKS = json.dumps([{"name": "tests", "bucket": "pass", "state": "SUCCESS"}])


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
        self.diff_text = ""
        self.issue_body = issue_body
        self.issue_comments = list(issue_comments or [])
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
        raise AssertionError(f"unexpected gh argv {cmd}")

    def _handle_pr_diff(self, args: list[str]) -> SimpleNamespace:
        out = "\n".join(self.diff_paths) + "\n" if "--name-only" in args else self.diff_text
        return SimpleNamespace(returncode=0, stdout=out, stderr="")

    def _handle_pr_comment(self, args: list[str]) -> SimpleNamespace:
        self.pr_comments.append(args[args.index("--body") + 1])
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def _handle_pr_edit(self, args: list[str]) -> SimpleNamespace:
        self.pr_body = args[args.index("--body") + 1]
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def _handle_issue_view(self, _args: list[str]) -> SimpleNamespace:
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


def _make_context(tmp_path: Path, *, work_item: int | None = 1502, dry_run: bool = False) -> FlowContext:
    intent: dict[str, Any] = {"slug": "demo-acceptance"}
    if work_item is not None:
        intent["work_item"] = work_item
    return FlowContext(
        target_worktree=str(tmp_path),
        intent_data=intent,
        execution_branch=EXECUTION_BRANCH,
        dry_run=dry_run,
        token_reduce=False,
    )


def _wire_gate(monkeypatch: pytest.MonkeyPatch, gh: RecordingGh) -> list[tuple[str, int]]:
    notices: list[tuple[str, int]] = []
    seams = GateSeams(
        adapter=GitHubAdapter(repo_dir="/repo", run=gh),
        read_carried_report=lambda _repo, sha, _path: f"- **Evaluated Commit SHA:** {sha}\n",
        head_move_rule=lambda _repo, ev, head, _base: HeadMoveCheck(False, ev, head),
    )
    monkeypatch.setattr(terminal_mod, "_gate_seams", lambda _ctx: seams)
    monkeypatch.setattr(terminal_mod, "send_completion_notice", lambda slug, pr: notices.append((slug, pr)))
    return notices


def test_all_met_boxes_tick_issue_post_resolution_comment_and_mark_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue_body = (
        "## Acceptance Criteria\n"
        "- [ ] Update `src/feature.py` with new handler\n"
        "- [ ] Tests via uv run pytest pass\n"
        "- [ ] General readiness verified\n"
    )
    gh = RecordingGh(head_sha="abc1234", issue_body=issue_body)
    notices = _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}

    exit_code = apply_terminal_gate(_make_context(tmp_path), 0, result)

    assert exit_code == 0
    assert "- [x] Update `src/feature.py` with new handler" in gh.issue_body
    assert "- [x] Tests via uv run pytest pass" in gh.issue_body
    assert "- [x] General readiness verified" in gh.issue_body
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


def test_unmet_box_rewrites_closes_to_refs_skips_ready_and_reports_followup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    issue_body = "- [ ] Update `src/feature.py`\n- [ ] Add `src/missing_module.py`\n"
    gh = RecordingGh(head_sha="deadbeef", pr_body="Details\n\nCloses #1502\n", issue_body=issue_body)
    notices = _wire_gate(monkeypatch, gh)
    result: dict[str, Any] = {}

    exit_code = apply_terminal_gate(_make_context(tmp_path), 0, result)

    assert exit_code == 1
    assert "- [x] Update `src/feature.py`" in gh.issue_body
    assert "- [ ] Add `src/missing_module.py`" in gh.issue_body
    assert "Refs #1502" in gh.pr_body
    assert "Closes #1502" not in gh.pr_body
    assert gh.pr_comments == []
    assert notices == []
    state = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    assert state["status"] == "not_ready"
    assert state["acceptance_verification"]["all_met"] is False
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

    assert apply_terminal_gate(ctx, 0, {}) == 1
    assert len(gh.issue_comments) == 1
    assert "`1111aaaa`" in gh.issue_comments[0]["body"]
    assert "- [ ] Add `src/followup.py`" in gh.issue_body

    gh.head_sha = "2222bbbb"
    gh.diff_paths.append("src/followup.py")
    assert apply_terminal_gate(ctx, 0, {}) == 0

    assert "- [x] Add `src/followup.py`" in gh.issue_body
    assert len(gh.issue_comments) == 1
    assert "`2222bbbb`" in gh.issue_comments[0]["body"]
    assert "All acceptance criteria met" in gh.issue_comments[0]["body"]
    assert any(call[1:4] == ["api", "-X", "PATCH"] for call in gh.calls)
    assert notices == [("demo-acceptance", 42)]


def test_same_head_rerun_is_idempotent_with_no_redundant_mutations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue_body = "- [ ] Update `src/feature.py`\n"
    gh = RecordingGh(head_sha="3333cccc", issue_body=issue_body)
    _wire_gate(monkeypatch, gh)
    ctx = _make_context(tmp_path)

    assert apply_terminal_gate(ctx, 0, {}) == 0
    gh.calls.clear()

    assert apply_terminal_gate(ctx, 0, {}) == 0
    assert "issue edit" not in gh.subcommands()
    assert "issue comment" not in gh.subcommands()
    assert not any(call[1] == "api" for call in gh.calls)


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
