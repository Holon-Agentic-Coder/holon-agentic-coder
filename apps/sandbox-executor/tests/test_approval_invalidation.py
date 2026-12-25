from __future__ import annotations

import argparse
import json
import subprocess
from typing import Any

import pytest
from sandbox_executor.approval_stamp import approval_stamp, ci_result_at_commit
from sandbox_executor.cli.commands._flow_resume_guard import judge_review_done_children
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow.checkpoint import load_checkpoint
from sandbox_executor.flow.child_progress import FAILED, MERGED, PROGRESS_KEY, REVIEW_DONE, next_child_action
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.github.approval_invalidation import (
    UPDATE_COMMENT_MUTATION,
    CommentRecord,
    gh_comment_editor,
    gh_comment_records,
    invalidate_approval,
    invalidation_marker,
    render_invalidation,
)
from sandbox_executor.flow.github.ci_reverify import approved_head_of, reverify_final_head
from sandbox_executor.flow.stages.split_resume_stage import _amended_split_resume_stage

from tests.cli.test_flow_amend_in_place import _EXECUTION_BRANCH, InPlaceRepos, repos
from tests.flow.test_amended_split_resume import HALTED_CHILD, _amend, _default_checkpoint, _written, split
from tests.process_helpers import checked_git

__all__ = ["repos", "split"]

APPROVED = "a" * 40
FAILING = "b" * 40
RECORD = {
    "state": "failed",
    "failed_checks": ["macos-unit", "lint"],
    "failed_details": [
        {
            "name": "macos-unit",
            "failed_steps": ["CI Timing Gate (Check <= 5 min)"],
            "duration_seconds": 360.0,
            "timing_gate": True,
        },
        {"name": "lint", "failed_steps": ["ruff"], "duration_seconds": 30.0, "timing_gate": False},
    ],
}
FAILING_VERDICT = reverify_final_head(RECORD, APPROVED, FAILING)


class Fakes:
    def __init__(self, comments: list[str] | None = None) -> None:
        self.comments = comments
        self.posted: list[tuple[str, str]] = []

    def lister(self, pr: str) -> list[str] | None:
        return None if self.comments is None else list(self.comments)

    def poster(self, pr: str, body: str) -> bool:
        self.posted.append((pr, body))
        assert self.comments is not None
        self.comments.append(body)
        return True


def _context(approved: bool = True, posted: bool = True, **flags: bool) -> FlowContext:
    context = FlowContext(repo_dir="/tmp", execution_branch="I-1-x/P-2-y/E-3-z/_", agent="a", model="m", **flags)
    context.stage_results["review"] = StageResult(
        stage=FlowStage.REVIEW,
        status=StageStatus.HALTED_FOR_HUMAN,
        payload={
            "consensus": {"approved": approved, "target_commit": APPROVED, "pr_number": 7},
            "posting": {"dual_posted": posted},
        },
    )
    return context


def test_comment_is_posted_once_per_failing_head() -> None:
    fakes, context = Fakes([]), _context()
    first = invalidate_approval(context, FAILING_VERDICT, fakes.lister, fakes.poster)
    second = invalidate_approval(context, FAILING_VERDICT, fakes.lister, fakes.poster)
    assert first["posted"] is True
    assert second == {"posted": False, "reason": "already posted for this head"}
    assert len(fakes.posted) == 1
    other = invalidate_approval(context, reverify_final_head(RECORD, APPROVED, "c" * 40), fakes.lister, fakes.poster)
    assert other["posted"] is True
    assert len(fakes.posted) == 2


def test_comment_names_both_heads_and_each_failing_check() -> None:
    fakes = Fakes([])
    invalidate_approval(_context(), FAILING_VERDICT, fakes.lister, fakes.poster)
    pr, body = fakes.posted[0]
    assert pr == "7"
    assert "no longer stands" in body
    assert APPROVED[:7] in body
    assert FAILING[:7] in body
    assert "macos-unit (CI Timing Gate, 6.0 min)" in body
    assert "CI Timing Gate (Check <= 5 min)" in body
    assert "lint" in body
    assert invalidation_marker(FAILING) in body
    assert "a human decides" in body


def test_no_comment_without_a_posted_approval() -> None:
    for context in (
        _context(approved=False),
        _context(posted=False),
        FlowContext(repo_dir="/tmp", agent="a", model="m"),
    ):
        fakes = Fakes([])
        assert invalidate_approval(context, FAILING_VERDICT, fakes.lister, fakes.poster)["posted"] is False
        assert fakes.posted == []


def test_no_comment_in_dry_run_or_skip_push_or_when_comments_cannot_be_listed() -> None:
    for context in (_context(dry_run=True), _context(skip_push=True)):
        fakes = Fakes([])
        assert invalidate_approval(context, FAILING_VERDICT, fakes.lister, fakes.poster)["posted"] is False
        assert fakes.posted == []
    unlistable = Fakes(None)
    result = invalidate_approval(_context(), FAILING_VERDICT, unlistable.lister, unlistable.poster)
    assert result == {"posted": False, "reason": "comments could not be listed"}


def test_comment_names_the_failed_automatic_rerun_exactly_when_attempted() -> None:
    line = "The failed job was automatically rerun once and failed again."
    plain = render_invalidation(APPROVED, FAILING, RECORD["failed_details"])
    assert line not in plain
    rerun = render_invalidation(APPROVED, FAILING, RECORD["failed_details"], {"attempted": True, "outcome": "failed"})
    assert line in rerun
    assert rerun.replace(f"{line}\n\n", "") == plain
    undispatched = render_invalidation(APPROVED, FAILING, RECORD["failed_details"], {"attempted": False})
    assert undispatched == plain


def test_invalidate_passes_the_timing_rerun_note_into_the_comment() -> None:
    fakes = Fakes([])
    record = {**RECORD, "timing_rerun": {"attempted": True, "run_ids": ["42"], "outcome": "failed"}}
    reverified = reverify_final_head(record, APPROVED, FAILING)
    assert invalidate_approval(_context(), reverified, fakes.lister, fakes.poster)["posted"] is True
    assert "The failed job was automatically rerun once and failed again." in fakes.posted[0][1]


def test_render_degrades_when_the_approved_head_is_unknown() -> None:
    body = render_invalidation(None, FAILING, RECORD["failed_details"])
    assert "an earlier commit" in body
    assert FAILING[:7] in body


def test_approval_stamp_names_the_head_and_the_measured_ci_result() -> None:
    stamp = approval_stamp(APPROVED, {"total": 11, "passed": 11, "failed": 0, "pending": 0})
    assert stamp == f"**Covers head** `{APPROVED[:7]}`; CI at that commit: 11 of 11 checks passed."
    assert "all CI checks" not in stamp
    assert approval_stamp(FAILING, {"total": 3, "passed": 3}).startswith(f"**Covers head** `{FAILING[:7]}`")
    assert ci_result_at_commit({}) == "not measured"
    assert ci_result_at_commit({"total": 4, "failed": 1}) == "1 of 4 checks failing"


def test_official_review_alone_counts_as_a_posted_approval() -> None:
    context = _context(posted=False)
    context.stage_results["review"].payload["posting"] = {"dual_posted": False, "official_review": {"success": True}}
    fakes = Fakes([])
    assert invalidate_approval(context, FAILING_VERDICT, fakes.lister, fakes.poster)["posted"] is True


def fake_gh(monkeypatch: pytest.MonkeyPatch, returncode: int = 0, stdout: str = "") -> list[list[str]]:
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    return calls


def test_gh_comment_editor_sends_the_graphql_mutation(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = fake_gh(monkeypatch)
    assert gh_comment_editor("/repo")("IC_kw1", "new body") is True
    assert calls == [
        ["gh", "api", "graphql", "-f", f"query={UPDATE_COMMENT_MUTATION}", "-f", "id=IC_kw1", "-f", "body=new body"]
    ]


def test_gh_comment_editor_refuses_an_empty_id_and_reports_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = fake_gh(monkeypatch, returncode=1)
    assert gh_comment_editor("/repo")("", "body") is False
    assert calls == []
    assert gh_comment_editor("/repo")("IC_1", "body") is False


def test_gh_comment_editor_redacts_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = fake_gh(monkeypatch)
    secret = "ghp_" + "A" * 36
    gh_comment_editor("/repo")("IC_1", f"token {secret}")
    assert secret not in " ".join(calls[0])


def test_gh_comment_records_parses_ids_and_bodies(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {"comments": [{"id": "IC_1", "body": "one"}, {"body": "no id"}]}
    calls = fake_gh(monkeypatch, stdout=json.dumps(payload))
    assert gh_comment_records("/repo")("7") == [CommentRecord("IC_1", "one"), CommentRecord("", "no id")]
    assert calls == [["gh", "pr", "view", "7", "--json", "comments"]]


@pytest.mark.parametrize(("returncode", "stdout"), [(1, ""), (0, "not json")])
def test_gh_comment_records_is_none_when_unreadable(
    monkeypatch: pytest.MonkeyPatch, returncode: int, stdout: str
) -> None:
    fake_gh(monkeypatch, returncode=returncode, stdout=stdout)
    assert gh_comment_records("/repo")("7") is None


def _approved_then(flow: InPlaceRepos, row: dict[str, Any]) -> tuple[FlowContext, str, str]:
    approved = checked_git(flow.host, "rev-parse", "HEAD")
    context = flow.checkpoint_context()
    consensus = {"consensus": {"approved": True, "target_commit": approved}}
    context.stage_results["review"] = StageResult(FlowStage.REVIEW, StageStatus.APPROVED, payload=consensus)
    ledger = flow.host / "holon-knowledge" / "ledger" / "intents.jsonl"
    ledger.write_text(ledger.read_text(encoding="utf-8") + json.dumps(row) + "\n", encoding="utf-8")
    checked_git(flow.host, "commit", "-qam", f"record a {row['status']} row")
    return context, approved, checked_git(flow.host, "rev-parse", "HEAD")


APPROVED_CHILDREN = [
    ("review", True, REVIEW_DONE, StageStatus.APPROVED, "merge"),
    ("amended", True, REVIEW_DONE, StageStatus.APPROVED, "resume"),
    ("review", False, REVIEW_DONE, StageStatus.APPROVED, "merge"),
    ("amended", False, REVIEW_DONE, StageStatus.APPROVED, None),
    ("review", True, FAILED, StageStatus.APPROVED, "resume"),
    ("amended", True, FAILED, StageStatus.APPROVED, "resume"),
    ("amended", True, FAILED, StageStatus.HALTED_FOR_HUMAN, "resume"),
]


@pytest.mark.parametrize("case", APPROVED_CHILDREN, ids=lambda case: "-".join(map(str, case)))
def test_an_approved_child_of_a_loaded_split_merges_only_on_an_approval_that_still_counts(
    split: InPlaceRepos, case: tuple[str, bool, str, StageStatus, str | None]
) -> None:
    row, saved, status, reviewed, action = case
    child, _approved, head = _approved_then(split, {"status": row})
    child.intent_branch = child.execution_branch = HALTED_CHILD
    child.stage_results["review"].status = reviewed
    del child.stage_results[FlowStage.EXECUTE.value]
    checked_git(split.host, "update-ref", f"refs/remotes/origin/{HALTED_CHILD}", head)
    saved_text = json.dumps({"context": child.to_dict(), "current_stage": "completed"})
    path = _default_checkpoint(split, saved_text if saved else None)
    context = split.checkpoint_context()
    entry = context.stage_results[FlowStage.EXECUTE.value].payload[PROGRESS_KEY][1]
    entry.update(status=status, pr_number=9, execution_branch=HALTED_CHILD)
    written_before = _written(split)
    if action is None:
        with pytest.raises(CliRefusal, match="'halted-child' finished its review, but its intent was amended"):
            judge_review_done_children(argparse.Namespace(dry_run=False), context)
        assert (_written(split), path.exists(), entry["status"]) == (written_before, False, REVIEW_DONE)
        return
    judge_review_done_children(argparse.Namespace(dry_run=False), context)
    assert next_child_action(entry, checkpoint_exists=saved) == action
    if saved:
        resumed, counts = load_checkpoint(str(path)), row == "review"
        assert bool(approved_head_of(resumed.context)) is counts
        assert resumed.current_stage == (FlowStage.COMPLETED if counts else FlowStage.REVIEW)
        judge_review_done_children(argparse.Namespace(dry_run=False), context)
        assert load_checkpoint(str(path)).context.logs == resumed.context.logs


@pytest.mark.parametrize(("row", "stage"), [({"status": "review"}, "calibrate"), ({"status": "amended"}, "review")])
def test_a_completed_amended_split_parent_reviews_again_only_for_an_unreviewed_amendment(
    split: InPlaceRepos, row: dict[str, Any], stage: str
) -> None:
    _amend(split)
    context, _approved, head = _approved_then(split, row)
    payload = context.stage_results[FlowStage.EXECUTE.value].payload
    for entry in payload[PROGRESS_KEY]:
        entry["status"] = MERGED
    integrated = StageResult(FlowStage.EXECUTE, StageStatus.SUCCESS, payload=payload)
    context.stage_results[FlowStage.EXECUTE.value] = integrated
    checked_git(split.host, "update-ref", f"refs/remotes/origin/{_EXECUTION_BRANCH}", head)

    assert _amended_split_resume_stage(context, FlowStage.COMPLETED.value, None) == stage
