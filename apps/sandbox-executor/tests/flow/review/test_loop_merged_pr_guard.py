from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.review import loop as review_loop
from sandbox_executor.flow.review import loop_iteration, sync_points
from sandbox_executor.flow.stages import review as review_stage
from sandbox_executor.flow.stages.review_outcome import ReviewOutcomeContext, build_review_stage_outcome
from sandbox_executor.review_target import DiffVerdict, ReviewTarget

from tests.flow.github.fake_github import FakeGitHub

BRANCH = "I-1796659404-hac-review-loop-merged-pr-guard/P-1/E-1/_"


def _make_context(tmp_path: Path, *, iterations_done: int = 0, max_iterations: int = 5) -> FlowContext:
    ctx = FlowContext(
        repo_dir=str(tmp_path),
        intent_branch="I-1796659404-hac-review-loop-merged-pr-guard",
        execution_branch=BRANCH,
        dry_run=False,
        review_iterations_done=iterations_done,
        max_review_iterations=max_iterations,
    )
    ctx.stage_results["execute"] = StageResult(
        stage=FlowStage.EXECUTE,
        status=StageStatus.SUCCESS,
        payload={"head_sha": "abc123", "test_pass_rate": 1.0, "exit_code": 0},
    )
    return ctx


def _make_target() -> ReviewTarget:
    return ReviewTarget(
        raw=BRANCH,
        head_branch=BRANCH,
        head_sha="abc123def456",
        base_branch="main",
    )


def _assert_clean_merged(res: dict[str, Any], github: FakeGitHub, *, pr_number: int | None = 42) -> None:
    assert res["approved"] is True
    assert res["merged"] is True
    assert res["ready_for_maintainer_merge"] is False
    assert res["consensus"]["approved"] is True
    assert res["consensus"]["status"] == "merged"
    assert "error" not in res
    assert res["pr"]["pr_number"] == pr_number
    assert res["pr"]["state"] == "MERGED"
    assert res["posting"] == {"skipped": True, "reason": "pr_already_merged"}
    methods = set(github.methods())
    assert not methods.intersection({"post_review", "post_comment", "open_or_update"})


def _forbid_ensemble(*_args: Any, **_kwargs: Any) -> list[Any]:
    raise AssertionError("ensemble runner must not be called")


def test_merged_pr_with_unverified_diff_finishes_cleanly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _make_context(tmp_path)
    github = FakeGitHub(
        standing_view={"number": 42, "state": "MERGED", "mergeable": "UNKNOWN", "mergeStateStatus": "UNKNOWN"}
    )
    monkeypatch.setattr(
        loop_iteration,
        "classify_review_diff",
        lambda *_a, **_kw: (DiffVerdict.UNVERIFIED, "head branch could not be fetched"),
    )

    res = review_loop.run_review_loop(
        ctx,
        target=BRANCH,
        max_iterations=3,
        github=github,
        run_ensemble_fn=_forbid_ensemble,
    )

    _assert_clean_merged(res, github, pr_number=42)
    assert res["total_iterations"] == 0
    assert res["consensus"]["passes"] == 0


def test_merged_pr_with_empty_diff_finishes_cleanly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _make_context(tmp_path)
    github = FakeGitHub(
        standing_view={"number": 77, "state": "MERGED", "mergeable": "UNKNOWN", "mergeStateStatus": "UNKNOWN"}
    )
    monkeypatch.setattr(
        loop_iteration,
        "classify_review_diff",
        lambda *_a, **_kw: (DiffVerdict.EMPTY, "no changes"),
    )

    res = review_loop.run_review_loop(
        ctx,
        target=BRANCH,
        max_iterations=3,
        github=github,
        run_ensemble_fn=_forbid_ensemble,
    )

    _assert_clean_merged(res, github, pr_number=77)


def test_merged_pr_with_unresolvable_target_finishes_cleanly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _make_context(tmp_path)
    github = FakeGitHub(
        standing_view={"number": 88, "state": "MERGED", "mergeable": "UNKNOWN", "mergeStateStatus": "UNKNOWN"}
    )
    monkeypatch.setattr(
        loop_iteration,
        "classify_review_diff",
        lambda *_a, **_kw: (DiffVerdict.VERIFIED, "1 file changed"),
    )
    monkeypatch.setattr(
        loop_iteration,
        "_resolve_reviewed_target",
        lambda *_a, **_kw: (None, "branch could not be resolved"),
    )

    res = review_loop.run_review_loop(
        ctx,
        target=BRANCH,
        max_iterations=3,
        github=github,
        run_ensemble_fn=_forbid_ensemble,
    )

    _assert_clean_merged(res, github, pr_number=88)


def test_closed_pr_with_merge_commit_in_view_finishes_cleanly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _make_context(tmp_path)
    github = FakeGitHub(
        standing_view={
            "number": 91,
            "state": "CLOSED",
            "mergeCommit": {"oid": "deadbeef"},
            "mergeable": "UNKNOWN",
            "mergeStateStatus": "UNKNOWN",
        }
    )
    monkeypatch.setattr(
        loop_iteration,
        "classify_review_diff",
        lambda *_a, **_kw: (DiffVerdict.UNVERIFIED, "head branch could not be fetched"),
    )

    res = review_loop.run_review_loop(
        ctx,
        target=BRANCH,
        max_iterations=3,
        github=github,
        run_ensemble_fn=_forbid_ensemble,
    )

    _assert_clean_merged(res, github, pr_number=91)


def test_closed_pr_with_merge_commit_via_gh_fallback_finishes_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _make_context(tmp_path)

    def _cli(args: list[str], _cwd: str) -> subprocess.CompletedProcess[str]:
        payload = {"number": 92, "state": "CLOSED", "mergedAt": "2026-12-07T16:00:00Z", "mergeCommit": None}
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(payload), stderr="")

    github = FakeGitHub(
        standing_view={"number": 92, "state": "CLOSED", "mergeable": "UNKNOWN", "mergeStateStatus": "UNKNOWN"},
        cli=_cli,
    )
    monkeypatch.setattr(
        loop_iteration,
        "classify_review_diff",
        lambda *_a, **_kw: (DiffVerdict.UNVERIFIED, "head branch could not be fetched"),
    )

    res = review_loop.run_review_loop(
        ctx,
        target=BRANCH,
        max_iterations=3,
        github=github,
        run_ensemble_fn=_forbid_ensemble,
    )

    _assert_clean_merged(res, github, pr_number=92)


@pytest.mark.parametrize(
    ("verdict", "detail"),
    [
        (DiffVerdict.UNVERIFIED, "head branch could not be fetched"),
        (DiffVerdict.EMPTY, "no changes"),
    ],
)
def test_open_pr_with_missing_branch_stays_hard_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verdict: DiffVerdict, detail: str
) -> None:
    ctx = _make_context(tmp_path)
    github = FakeGitHub(
        standing_view={"number": 15, "state": "OPEN", "mergeable": "UNKNOWN", "mergeStateStatus": "UNKNOWN"}
    )
    monkeypatch.setattr(loop_iteration, "classify_review_diff", lambda *_a, **_kw: (verdict, detail))

    res = review_loop.run_review_loop(
        ctx,
        target=BRANCH,
        max_iterations=3,
        github=github,
        run_ensemble_fn=_forbid_ensemble,
    )

    assert not res.get("approved")
    assert not res.get("merged")
    assert res["consensus"]["approved"] is False
    assert res.get("error")


def test_closed_pr_without_merge_commit_stays_hard_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _make_context(tmp_path)

    def _cli(args: list[str], _cwd: str) -> subprocess.CompletedProcess[str]:
        payload = {"number": 16, "state": "CLOSED", "mergedAt": None, "mergeCommit": None}
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(payload), stderr="")

    github = FakeGitHub(
        standing_view={"number": 16, "state": "CLOSED", "mergeable": "UNKNOWN", "mergeStateStatus": "UNKNOWN"},
        cli=_cli,
    )
    monkeypatch.setattr(
        loop_iteration,
        "classify_review_diff",
        lambda *_a, **_kw: (DiffVerdict.UNVERIFIED, "head branch could not be fetched"),
    )

    res = review_loop.run_review_loop(
        ctx,
        target=BRANCH,
        max_iterations=3,
        github=github,
        run_ensemble_fn=_forbid_ensemble,
    )

    assert not res.get("approved")
    assert not res.get("merged")
    assert res["consensus"]["approved"] is False
    assert res.get("error")


def test_unavailable_gh_with_missing_branch_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _make_context(tmp_path)
    github = FakeGitHub(available=False)
    monkeypatch.setattr(
        loop_iteration,
        "classify_review_diff",
        lambda *_a, **_kw: (DiffVerdict.UNVERIFIED, "head branch could not be fetched"),
    )

    res = review_loop.run_review_loop(
        ctx,
        target=BRANCH,
        max_iterations=3,
        github=github,
        run_ensemble_fn=_forbid_ensemble,
    )

    assert not res.get("approved")
    assert not res.get("merged")
    assert res["consensus"]["approved"] is False
    assert res.get("error")


def test_iteration_entry_merged_pr_short_circuits_before_ensemble(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _make_context(tmp_path)
    github = FakeGitHub(
        standing_view={"number": 55, "state": "MERGED", "mergeable": "UNKNOWN", "mergeStateStatus": "UNKNOWN"}
    )
    target = _make_target()
    monkeypatch.setattr(
        loop_iteration,
        "classify_review_diff",
        lambda *_a, **_kw: (DiffVerdict.VERIFIED, "1 file changed"),
    )
    monkeypatch.setattr(loop_iteration, "_resolve_reviewed_target", lambda *_a, **_kw: (target, None))

    def _forbid_commit(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("_commit_pending_ledger_rows must not be called for a merged PR")

    def _forbid_sync(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("target sync must not be called for a merged PR")

    monkeypatch.setattr(loop_iteration, "_commit_pending_ledger_rows", _forbid_commit)
    monkeypatch.setattr(sync_points, "sync_before_review_iteration", _forbid_sync)

    res = review_loop.run_review_loop(
        ctx,
        target=BRANCH,
        max_iterations=3,
        auto_pr=False,
        github=github,
        run_ensemble_fn=_forbid_ensemble,
    )

    _assert_clean_merged(res, github, pr_number=55)
    assert res["total_iterations"] == 0
    assert res["consensus"]["passes"] == 0


def test_sync_and_review_iteration_skips_target_sync_when_pr_merged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _make_context(tmp_path)
    github = FakeGitHub(
        standing_view={"number": 56, "state": "MERGED", "mergeable": "UNKNOWN", "mergeStateStatus": "UNKNOWN"}
    )
    target = _make_target()
    monkeypatch.setattr(
        loop_iteration,
        "classify_review_diff",
        lambda *_a, **_kw: (DiffVerdict.VERIFIED, "1 file changed"),
    )
    monkeypatch.setattr(loop_iteration, "_resolve_reviewed_target", lambda *_a, **_kw: (target, None))
    probes = iter(
        [
            {
                "mergeable": "MERGEABLE",
                "merge_state_status": "CLEAN",
                "is_dirty": False,
                "pr_number": 56,
                "pr_state": "OPEN",
            },
            {
                "mergeable": "UNKNOWN",
                "merge_state_status": "UNKNOWN",
                "is_dirty": False,
                "pr_number": 56,
                "pr_state": "MERGED",
            },
        ]
    )
    monkeypatch.setattr(loop_iteration, "check_pr_mergeability", lambda *_a, **_kw: next(probes))
    monkeypatch.setattr(
        loop_iteration,
        "_commit_pending_ledger_rows",
        lambda *_a, **_kw: type("C", (), {"parent": target.head_sha, "sha": "fedcba987654"})(),
    )

    def _forbid_sync(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("sync_before_review_iteration must not be called for a merged PR")

    monkeypatch.setattr(sync_points, "sync_before_review_iteration", _forbid_sync)

    res = review_loop.run_review_loop(
        ctx,
        target=BRANCH,
        max_iterations=3,
        auto_pr=False,
        github=github,
        run_ensemble_fn=_forbid_ensemble,
    )

    _assert_clean_merged(res, github, pr_number=56)
    assert res["total_iterations"] == 0
    assert res["consensus"]["passes"] == 0


def test_merged_pr_with_carried_findings_skips_carried_pre_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _make_context(tmp_path, iterations_done=1, max_iterations=5)
    ctx.carried_review_findings = [
        {
            "id": "FIND-001",
            "severity": "important",
            "path": "app.py",
            "line": 12,
            "summary": "stale finding from prior run",
            "recommendation": "fix it",
        }
    ]
    github = FakeGitHub(
        standing_view={"number": 73, "state": "MERGED", "mergeable": "UNKNOWN", "mergeStateStatus": "UNKNOWN"}
    )
    target = _make_target()
    monkeypatch.setattr(
        loop_iteration,
        "classify_review_diff",
        lambda *_a, **_kw: (DiffVerdict.VERIFIED, "1 file changed"),
    )
    monkeypatch.setattr(loop_iteration, "_resolve_reviewed_target", lambda *_a, **_kw: (target, None))

    def _forbid_resolver(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("carried-finding resolver must not be called for a merged PR")

    res = review_loop.run_review_loop(
        ctx,
        target=BRANCH,
        max_iterations=3,
        first_iteration=2,
        auto_pr=False,
        github=github,
        run_ensemble_fn=_forbid_ensemble,
        run_resolver_fn=_forbid_resolver,
    )

    _assert_clean_merged(res, github, pr_number=73)
    assert res["total_iterations"] == 1
    assert res["consensus"]["passes"] == 0


def test_engine_review_loop_exhausted_budget_exits_cleanly_when_pr_merged(tmp_path: Path) -> None:
    ctx = _make_context(tmp_path, iterations_done=5, max_iterations=5)
    github = FakeGitHub(
        standing_view={"number": 64, "state": "MERGED", "mergeable": "UNKNOWN", "mergeStateStatus": "UNKNOWN"}
    )

    res = review_loop._run_engine_review_loop(ctx, github=github)

    _assert_clean_merged(res, github, pr_number=64)
    assert res["total_iterations"] == 5
    assert "accounting" in res


def test_engine_review_loop_exhausted_budget_keeps_error_when_pr_open(tmp_path: Path) -> None:
    ctx = _make_context(tmp_path, iterations_done=5, max_iterations=5)
    github = FakeGitHub(
        standing_view={"number": 65, "state": "OPEN", "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"}
    )

    res = review_loop._run_engine_review_loop(ctx, github=github)

    assert res["consensus"]["approved"] is False
    assert "budget" in res["error"]


def test_stage_4_outcome_accepts_merged_loop_result_without_restart(tmp_path: Path) -> None:
    ctx = _make_context(tmp_path, iterations_done=2, max_iterations=5)
    loop_res = review_loop._merged_pr_result(BRANCH, 2, 5, 101, passes=0)
    consensus_info = {**loop_res["consensus"], "max_review_iterations": ctx.max_review_iterations}
    outcome_ctx = ReviewOutcomeContext(
        start_time="2026-12-07T16:00:00Z",
        end_time="2026-12-07T16:00:05Z",
        review_package={"consensus": consensus_info, "pr": loop_res["pr"]},
        consensus_info=consensus_info,
        mergeability=loop_res["mergeability"],
        loop_res=loop_res,
        reviewers=loop_res["reviewers"],
        dry_run_simulation=False,
    )

    assert review_stage._quota_retry_allowed(ctx, loop_res) is False
    assert review_stage._resolve_review_failure_error(ctx, outcome_ctx) is None
    stage_result = build_review_stage_outcome(ctx, outcome_ctx)
    assert stage_result.status is StageStatus.APPROVED
    assert stage_result.error is None
