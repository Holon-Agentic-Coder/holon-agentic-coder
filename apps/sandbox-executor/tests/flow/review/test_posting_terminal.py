from __future__ import annotations

import itertools
import subprocess
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import workspace_mount
from sandbox_executor.flow import run_review_loop
from sandbox_executor.flow.github.adapter_runner import GhResult
from sandbox_executor.flow.review.posting import PostFacts, decide_post
from sandbox_executor.ledger import read_merged_rows

from tests.review_fakes import FakeEnsemble, clean_reviewer, failed_reviewers, objecting_reviewer
from tests.review_flow_repo import LEDGER
from tests.test_review_dispatch import EXEC_TARGET
from tests.test_review_loop import _ensemble_ctx, _LoopStubs, _rows


def _rejecting_resolver(target, iteration, findings, action_ids, rejected_findings):
    return {"dispositions": [], "head_sha": target.head_sha, "pushed": False}


def _run(tmp_path: Path, ensemble: FakeEnsemble, **kwargs: Any):
    ctx = _ensemble_ctx(tmp_path)
    params: dict[str, Any] = {"max_iterations": 2, "ensemble_size": 1, "run_ensemble_fn": ensemble}
    params.update(kwargs)
    stubs = params.pop("stubs", None) or _LoopStubs()
    with stubs as active:
        res = run_review_loop(ctx, target=EXEC_TARGET, **params)
    return res, active, ctx


def _not_posted(tmp_path: Path, stubs: _LoopStubs, ctx, reason: str) -> None:
    assert stubs.posts() == []
    assert not _rows(tmp_path, "ACT-POST")
    assert any("Not posting a review consensus" in line and reason in line for line in ctx.logs)


def test_clean_approval_posts_exactly_once(tmp_path):
    res, stubs, _ = _run(tmp_path, FakeEnsemble(), ensemble_size=3)

    assert res["consensus"]["approved"] is True
    assert len(stubs.posts()) == 1
    assert len(_rows(tmp_path, "ACT-POST")) == 1


def test_iteration_cap_with_open_findings_posts_changes_requested_once(tmp_path):
    ensemble = FakeEnsemble([objecting_reviewer(1)])
    res, stubs, _ = _run(tmp_path, ensemble, run_resolver_fn=_rejecting_resolver)

    assert len(ensemble.calls) == 2
    assert res["consensus"]["approved"] is False
    assert len(stubs.posts()) == 1
    ((_, flag, body),) = stubs.posts()
    assert flag == "--comment" and "**Ensemble Consensus Verdict**: `CHANGES_REQUESTED`" in body
    assert "### Prior Iteration History" in body and "#### Iteration 1" in body
    assert len(_rows(tmp_path, "ACT-POST")) == 1


def test_resolver_error_posts_nothing_and_writes_no_act_post(tmp_path):
    def failing_resolver(target, iteration, findings, action_ids, rejected_findings):
        return {"dispositions": [], "head_sha": target.head_sha, "pushed": False, "error": "gate failed"}

    res, stubs, ctx = _run(
        tmp_path, FakeEnsemble([objecting_reviewer(1)]), max_iterations=3, run_resolver_fn=failing_resolver
    )

    assert "gate failed" in res["resolver_error"]
    _not_posted(tmp_path, stubs, ctx, "halted")


def test_no_convergence_halt_posts_nothing(tmp_path):
    ensemble = FakeEnsemble([objecting_reviewer(1)])
    res, stubs, ctx = _run(tmp_path, ensemble, max_iterations=6, run_resolver_fn=_rejecting_resolver)

    assert res["no_convergence"] is True
    _not_posted(tmp_path, stubs, ctx, "halted")


def test_stopping_before_the_cap_without_a_resolver_pass_posts_nothing(tmp_path):
    stubs = _LoopStubs(merge={"is_dirty": True, "merge_state_status": "DIRTY", "mergeable": "CONFLICTING"})
    _, stubs, ctx = _run(tmp_path, FakeEnsemble([clean_reviewer(1)]), max_iterations=5, stubs=stubs)

    _not_posted(tmp_path, stubs, ctx, "before the iteration cap")


def test_a_post_that_raises_writes_one_failure_row_and_fails_closed(tmp_path):
    stubs = _LoopStubs()
    exploded = GhResult(True, 127, "", "gh exploded", error="gh exploded")
    stubs.github.review_results, stubs.github.comment_result = [exploded], exploded
    res, stubs, _ = _run(tmp_path, FakeEnsemble(), ensemble_size=3, stubs=stubs)

    assert len(stubs.posts()) == 1
    rows = _rows(tmp_path, "ACT-POST")
    assert [row["outcome"] for row in rows] == ["failure"]
    assert res["consensus"]["status"] == "post_failed"
    assert res["consensus"]["approved"] is False


def test_skip_post_posts_nothing(tmp_path):
    ctx = _ensemble_ctx(tmp_path)
    with _LoopStubs() as stubs:
        run_review_loop(
            ctx,
            target=EXEC_TARGET,
            max_iterations=1,
            ensemble_size=1,
            run_ensemble_fn=FakeEnsemble([clean_reviewer(1)]),
            skip_post=True,
        )

    assert stubs.posts() == []
    assert not _rows(tmp_path, "ACT-POST")


def test_no_completed_reviewer_posts_nothing(tmp_path):
    _, stubs, ctx = _run(tmp_path, FakeEnsemble(failed_reviewers(1)), max_iterations=1)

    _not_posted(tmp_path, stubs, ctx, "")


@pytest.mark.parametrize("reason", ["reviewer crashed", "reviewer turn timed out", "reviewer stalled"])
def test_a_failed_reviewer_turn_at_the_cap_posts_nothing(tmp_path, reason):
    ensemble = FakeEnsemble([clean_reviewer(1), *failed_reviewers(2, reason=reason)])
    res, stubs, ctx = _run(tmp_path, ensemble, max_iterations=1, ensemble_size=2)

    assert res["ensemble_verdict"] == "FAILED"
    _not_posted(tmp_path, stubs, ctx, "failed verdict")
    summary = _summary_row(tmp_path)
    assert summary["status"] == "failed"
    assert "failed verdict" in summary["review_post_withheld"]


def test_a_resumed_pass_with_a_failed_reviewer_turn_posts_nothing(tmp_path):
    ensemble = FakeEnsemble([clean_reviewer(1), *failed_reviewers(2, reason="reviewer turn timed out")])
    _, stubs, ctx = _run(tmp_path, ensemble, max_iterations=1, ensemble_size=2, first_iteration=3)

    _not_posted(tmp_path, stubs, ctx, "failed verdict")


def test_a_review_iteration_budget_breach_at_the_cap_posts_nothing(tmp_path):
    ticks = itertools.count(step=10_000.0)
    ensemble = FakeEnsemble([objecting_reviewer(1)])
    res, stubs, ctx = _run(tmp_path, ensemble, max_iterations=1, clock=lambda: next(ticks), sleep=lambda _: None)

    assert res["budget_breach"]["budget_name"] == "review_iteration"
    _not_posted(tmp_path, stubs, ctx, "halted")


def test_an_unresolved_ref_at_the_cap_posts_nothing(tmp_path):
    _init_repo_without_target(tmp_path)
    stubs = _LoopStubs()
    stubs.github.standing_view = None
    _, stubs, ctx = _run(tmp_path, FakeEnsemble([objecting_reviewer(1)]), max_iterations=1, stubs=stubs)

    _not_posted(tmp_path, stubs, ctx, "halted")
    assert "halted" in _summary_row(tmp_path)["review_post_withheld"]


def test_a_cap_with_every_reviewer_completed_posts_once_with_no_withheld_reason(tmp_path):
    res, stubs, _ = _run(tmp_path, FakeEnsemble([objecting_reviewer(1)]), max_iterations=1)

    assert res["ensemble_verdict"] == "CHANGES_REQUESTED"
    assert len(stubs.posts()) == 1
    assert _summary_row(tmp_path)["review_post_withheld"] is None


def _init_repo_without_target(path: Path) -> None:
    git = ["git", "-c", "user.email=t@holon.test", "-c", "user.name=T", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    subprocess.run([*git, "-C", str(path), "commit", "-q", "--allow-empty", "-m", "base"], check=True)


def _summary_row(tmp_path: Path) -> dict[str, Any]:
    (row,) = [r for r in read_merged_rows(str(tmp_path / LEDGER)) if r.get("entry_type") == "summary"]
    return row


def _facts(**overrides: Any) -> PostFacts:
    base: dict[str, Any] = {
        "dry_run": False,
        "skip_post": False,
        "failed": False,
        "reviewer_completed": True,
        "consensus_reached": False,
        "halted_early": False,
        "verdict_terminal": True,
        "iteration": 3,
        "last_label": 3,
    }
    base.update(overrides)
    return PostFacts(**base)


@pytest.mark.parametrize(
    ("overrides", "post", "reason"),
    [
        ({"consensus_reached": True, "iteration": 1}, True, ""),
        ({}, True, ""),
        ({"iteration": 2}, False, "before the iteration cap"),
        ({"halted_early": True}, False, "halted"),
        ({"verdict_terminal": False}, False, "failed verdict"),
        ({"verdict_terminal": False, "halted_early": True}, False, "halted"),
        ({"verdict_terminal": False, "iteration": 2}, False, "failed verdict"),
        ({"consensus_reached": True, "halted_early": True, "iteration": 1}, True, ""),
        ({"failed": True}, False, "the review failed"),
        ({"reviewer_completed": False}, False, "no reviewer completed"),
        ({"dry_run": True}, False, ""),
        ({"skip_post": True}, False, ""),
    ],
)
def test_decide_post_matrix(overrides, post, reason):
    decision = decide_post(_facts(**overrides))

    assert decision.post is post
    assert reason in decision.reason


def test_dry_run_and_skip_post_count_a_suppressed_record():
    assert decide_post(_facts(dry_run=True)).count_suppressed is True
    assert decide_post(_facts(skip_post=True)).count_suppressed is True
    assert decide_post(_facts(failed=True)).count_suppressed is False


@pytest.mark.parametrize(
    ("mounted", "overrides", "post", "reason"),
    [
        (True, {"consensus_reached": True, "iteration": 1}, False, "acceptance check"),
        (False, {"consensus_reached": True, "iteration": 1}, True, ""),
        (True, {"consensus_reached": False, "iteration": 3, "last_label": 3}, True, ""),
    ],
)
def test_decide_post_withholds_only_mounted_container_approvals(monkeypatch, mounted, overrides, post, reason):
    monkeypatch.setattr(workspace_mount, "workspace_mounted", lambda *_a, **_k: mounted)
    decision = decide_post(_facts(**overrides))

    assert decision.post is post
    assert reason in decision.reason
