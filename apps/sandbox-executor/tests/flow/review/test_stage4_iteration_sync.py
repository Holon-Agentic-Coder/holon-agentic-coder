from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext, serialize_open, sync_after_resolver_turn, sync_iteration_mergeability
from sandbox_executor.flow.review import loop_iteration, sync_points
from sandbox_executor.flow.review.approval_gates import DiffGate, record_diff_gate
from sandbox_executor.flow.review.ensemble import _resolve_reviewed_target
from sandbox_executor.flow.review.main_baseline_guard import BaselineSeams, baseline_sync_refusal
from sandbox_executor.flow.target_sync_result import SyncBoundary
from sandbox_executor.review_ensemble import ReviewerResult
from sandbox_executor.review_report import FindingRow
from sandbox_executor.review_target import ReviewTarget

from tests.flow.helpers import _git
from tests.flow.review.test_conflict_halt import (
    APP_CONFLICT,
    NEXT_STEP,
    ConflictResolver,
    ReviewRun,
    install_resolver,
)
from tests.flow.sync_boundary_repos import APP, APP_RESOLVED, CLEAN_TARGET_MOVE, CODE_BASE, FLOW_CODE
from tests.flow_repo_templates import FlowCommit, build_flow_history, flow_history_copy
from tests.ledger_conflict_repos import FLOW_BRANCH, commit_on
from tests.review_fakes import FakeEnsemble, objecting_reviewer, with_clean_peers

CLEAN_MERGEABILITY = {"mergeable": "MERGEABLE", "merge_state_status": "CLEAN", "is_dirty": False}


def _ctx(work: Path) -> FlowContext:
    return FlowContext(
        target_worktree=str(work),
        intent_data={"intent_id": "I-194", "slug": "stage4-sync", "target_branch": "main"},
        execution_branch=FLOW_BRANCH,
        agent="claude-agent",
        model="claude-opus-5-5",
        token_reduce=False,
    )


def test_sync_iteration_mergeability_merges_clean_moved_base_so_local_check_matches_merge_ref(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    base_only_path = "src/base_only.py"
    moved_base = FlowCommit("main", {base_only_path: "ADDED_ON_MAIN = True\n"}, "main adds new module")
    pr_commit = FlowCommit(
        FLOW_BRANCH,
        {"src/app.py": "x = 1\n", "src/pr_guard.py": f"FORBIDDEN = {base_only_path!r}\n"},
        "pr change with base-sensitive check",
    )
    repos = flow_history_copy(tmp_path_factory, tmp_path, CODE_BASE, (moved_base, pr_commit))
    main_sha, before_sha = repos.shas
    assert not (repos.work / base_only_path).exists()

    probe_calls = 0

    def mergeability_probe() -> dict[str, object]:
        nonlocal probe_calls
        probe_calls += 1
        return dict(CLEAN_MERGEABILITY)

    updated, mergeability, is_dirty, sync_error = sync_iteration_mergeability(
        _ctx(repos.work),
        ReviewTarget(raw=FLOW_BRANCH, head_branch=FLOW_BRANCH, head_sha=before_sha),
        "main",
        1,
        mergeability_probe,
    )

    assert sync_error is None
    assert is_dirty is False
    assert mergeability["merge_state_status"] == "CLEAN"
    assert updated is not None and updated.head_sha != before_sha
    assert probe_calls == 2
    assert _git(repos.work, "rev-list", "--parents", "-n", "1", updated.head_sha).split() == [
        updated.head_sha,
        before_sha,
        main_sha,
    ]
    assert _git(repos.origin, "rev-parse", f"refs/heads/{FLOW_BRANCH}") == updated.head_sha
    assert _git(repos.work, "rev-parse", "HEAD") == updated.head_sha
    assert (repos.work / base_only_path).exists()


def test_sync_after_resolver_turn_and_turn_boundary_keep_deferring_clean_moved_base(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    repos = flow_history_copy(tmp_path_factory, tmp_path, CODE_BASE, (CLEAN_TARGET_MOVE, FLOW_CODE))
    before_sha = repos.shas[1]
    ctx = _ctx(repos.work)

    turn_result = sync_points.sync_review_head(ctx, FLOW_BRANCH, "main", SyncBoundary.TURN)
    assert (turn_result.status, turn_result.head_before, turn_result.head_after) == (
        "deferred",
        before_sha,
        before_sha,
    )

    updated, sync_error = sync_after_resolver_turn(
        ctx, ReviewTarget(raw=FLOW_BRANCH, head_branch=FLOW_BRANCH, head_sha=before_sha), "main", 1
    )

    assert sync_error is None
    assert updated is not None and updated.head_sha == before_sha
    assert _git(repos.work, "rev-parse", FLOW_BRANCH) == before_sha
    assert _git(repos.origin, "rev-parse", f"refs/heads/{FLOW_BRANCH}") == before_sha
    assert not (repos.work / "docs/clean.md").exists()


def test_sync_iteration_mergeability_defers_when_approved_head_hits_red_main_baseline(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    repos = flow_history_copy(tmp_path_factory, tmp_path, CODE_BASE, (CLEAN_TARGET_MOVE, FLOW_CODE))
    before_sha = repos.shas[1]
    ctx = _ctx(repos.work)
    record_diff_gate(ctx, DiffGate(True, before_sha, None, "main"))
    red_seams = BaselineSeams(
        probe=lambda _sha: [{"name": "hygiene", "status": "completed", "conclusion": "failure", "run_id": "21"}],
        failing_paths=lambda _run_id: ("docs/clean.md",),
    )
    monkeypatch.setattr(
        sync_points, "baseline_sync_refusal", lambda context, probe: baseline_sync_refusal(context, probe, red_seams)
    )
    probe_calls = 0

    def mergeability_probe() -> dict[str, object]:
        nonlocal probe_calls
        probe_calls += 1
        return dict(CLEAN_MERGEABILITY)

    updated, _, is_dirty, sync_error = sync_iteration_mergeability(
        ctx, ReviewTarget(raw=FLOW_BRANCH, head_branch=FLOW_BRANCH, head_sha=before_sha), "main", 1, mergeability_probe
    )

    assert sync_error is None
    assert is_dirty is False
    assert updated is not None and updated.head_sha == before_sha
    assert probe_calls == 1
    assert _git(repos.work, "rev-parse", FLOW_BRANCH) == before_sha
    assert ctx.review_state["main_baseline"]["head_sha"] == before_sha


def test_sync_iteration_mergeability_is_noop_when_target_has_not_moved(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    repos = flow_history_copy(tmp_path_factory, tmp_path, CODE_BASE, (FLOW_CODE,))
    before_sha = repos.shas[0]
    probe_calls = 0

    def mergeability_probe() -> dict[str, object]:
        nonlocal probe_calls
        probe_calls += 1
        return dict(CLEAN_MERGEABILITY)

    updated, _, is_dirty, sync_error = sync_iteration_mergeability(
        _ctx(repos.work),
        ReviewTarget(raw=FLOW_BRANCH, head_branch=FLOW_BRANCH, head_sha=before_sha),
        "main",
        1,
        mergeability_probe,
    )

    assert sync_error is None
    assert is_dirty is False
    assert updated is not None and updated.head_sha == before_sha
    assert probe_calls == 1
    assert _git(repos.work, "rev-parse", FLOW_BRANCH) == before_sha


CODE_FINDING = FindingRow("R1-F1", "important", APP, 1, (1,), "missing guard", "Add guard.")
REAL_SYNC = sync_points.sync_review_head


class StepLog:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, run: ReviewRun, *reviews: ReviewerResult) -> None:
        self.review_run = run
        self.steps: list[str] = []
        self.sync_branches: set[str] = set()
        self.resolver_heads: list[str] = []
        self.origin_heads: list[str] = []
        self.ensemble = FakeEnsemble(self._review)
        self._reviews = iter(reviews)
        monkeypatch.setattr(sync_points, "sync_review_head", self._sync)
        monkeypatch.setattr(loop_iteration, "_resolve_reviewed_target", _resolve_reviewed_target)

    def _sync(self, context: FlowContext, branch: str, target_branch: str, boundary: SyncBoundary, **kwargs: Any):
        self.sync_branches.add(target_branch)
        result = REAL_SYNC(context, branch, target_branch, boundary, **kwargs)
        self.steps.append(f"{boundary.value} sync {result.status}")
        return result

    def _review(self, size: int) -> list[ReviewerResult]:
        self.steps.append("reviewers")
        return with_clean_peers([review for review in [next(self._reviews, None)] if review], size)

    def _resolver(self, target: ReviewTarget, findings: list[FindingRow], **_kwargs: Any) -> dict[str, Any]:
        self.steps.append("resolver")
        self.resolver_heads.append(target.head_sha)
        self.origin_heads.append(self.review_run.origin_head)
        rejected = {"disposition": "rejected", "rejection_reason": "the guard exists"}
        return {"dispositions": [{"id": finding.id, **rejected} for finding in findings], "pushed": False}

    def loop(self, *carried: FindingRow) -> dict[str, Any]:
        self.review_run.context.carried_review_findings = serialize_open(list(carried), {})
        return self.review_run.loop(run_ensemble_fn=self.ensemble, run_resolver_fn=self._resolver)


def test_every_iteration_syncs_before_its_reviewers_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = ReviewRun(build_flow_history(tmp_path, CODE_BASE, (CLEAN_TARGET_MOVE, FLOW_CODE)), ConflictResolver())
    log = StepLog(monkeypatch, run, objecting_reviewer(1))

    log.loop()

    assert log.steps == [
        "stage_start sync merged",
        "reviewers",
        "resolver",
        "turn sync unchanged",
        "stage_start sync unchanged",
        "reviewers",
    ]


def test_a_resume_with_carried_findings_syncs_before_the_resolver_and_again_before_the_reviewers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolver = install_resolver(monkeypatch, ConflictResolver(edit=APP_RESOLVED[0]))
    run = ReviewRun(build_flow_history(tmp_path, CODE_BASE, APP_CONFLICT), resolver)
    main_sha, head_before = run.repos.shas
    log = StepLog(monkeypatch, run)

    res = log.loop(CODE_FINDING)

    assert log.steps == [
        "turn sync merged",
        "resolver",
        "turn sync unchanged",
        "stage_start sync unchanged",
        "reviewers",
    ]
    (merged_head,) = log.resolver_heads
    assert log.origin_heads == [merged_head] and len(resolver.heads) == 1
    parents = _git(run.repos.work, "rev-list", "--parents", "-n", "1", merged_head).split()[1:]
    assert sorted(parents) == sorted([head_before, main_sha])
    _git(run.repos.origin, "merge-base", "--is-ancestor", merged_head, res["consensus"]["target_commit"])


def test_a_clean_target_move_is_left_to_the_iteration_sync_when_findings_are_carried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = ReviewRun(build_flow_history(tmp_path, CODE_BASE, (CLEAN_TARGET_MOVE, FLOW_CODE)), ConflictResolver())
    log = StepLog(monkeypatch, run)

    log.loop(CODE_FINDING)

    assert log.steps[:2] == ["turn sync deferred", "resolver"]
    assert log.steps[-2:] == ["stage_start sync merged", "reviewers"]
    assert log.resolver_heads == [run.repos.shas[1]]


@pytest.mark.parametrize(
    ("carried", "boundary"),
    [((), "stage_start"), ((CODE_FINDING,), "turn")],
    ids=["before-an-iteration", "before-the-carried-pass"],
)
def test_a_failing_sync_starts_no_reviewer_and_no_resolver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, carried: tuple[FindingRow, ...], boundary: str
) -> None:
    resolver = install_resolver(monkeypatch, ConflictResolver("cannot_decide"))
    run = ReviewRun(build_flow_history(tmp_path, CODE_BASE, APP_CONFLICT), resolver)
    log = StepLog(monkeypatch, run)

    res = log.loop(*carried)

    assert log.steps == [f"{boundary} sync blocked"]
    assert f"{APP} (PR #41)" in res["error"] and NEXT_STEP in res["error"]
    assert [row["id"] for row in res["open_findings"]] == [row.id for row in carried]


def test_the_host_sync_uses_the_target_branch_of_the_intent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    main_change = FlowCommit("main", {APP: "z = 3\n"}, "change on main (#40)")
    repos = build_flow_history(tmp_path, CODE_BASE, (FLOW_CODE, main_change))
    _git(repos.origin, "branch", "develop", "main~1")
    _git(repos.work, "fetch", "-q", "origin")
    develop_sha = commit_on(repos.work, "develop", {APP: "y = 2\n"}, "change on develop (#41)")
    resolver = install_resolver(monkeypatch, ConflictResolver(edit=APP_RESOLVED[0]))
    run = ReviewRun(repos, resolver, target_branch="develop")
    log = StepLog(monkeypatch, run)

    log.loop(CODE_FINDING)

    assert log.sync_branches == {"develop"} and log.steps[:2] == ["turn sync merged", "resolver"]
    _git(repos.origin, "merge-base", "--is-ancestor", develop_sha, log.resolver_heads[0])
    assert _git(repos.origin, "rev-list", "--count", f"{log.resolver_heads[0]}..main") == "1"
