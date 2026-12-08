from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor.flow import FlowContext, serialize_open
from sandbox_executor.flow.review import approval_gates, delta_review, loop_iteration
from sandbox_executor.flow.review.approval_coverage import CHANGED, ApprovalCoverage
from sandbox_executor.flow.review.approval_gates import APPROVED_REVIEWERS, diff_gate_holds, diff_gate_of
from sandbox_executor.flow.review.loop import run_review_loop
from sandbox_executor.review_ensemble import (
    ConsensusVerdict,
    ParsedTrailer,
    ReviewCounts,
    ReviewerResult,
    ReviewerVerdict,
    serialize_review_outcome,
)
from sandbox_executor.review_report import FindingRow, with_reviewer_detail
from sandbox_executor.review_target import ReviewTarget

from tests.review_loop_stubs import EXEC_TARGET, FakeGitHub, merge_view
from tests.test_review_dispatch import _host_loop_patches, _make_context

HEAD_A = "a" * 40
HEAD_B = "b" * 40
CODE_FINDING = FindingRow("R1-F1", "important", "src/app.py", 10, (1,), "missing guard", "Add guard.")

GREEN_CI = {
    "available": True,
    "all_passed": True,
    "failed": 0,
    "pending": 0,
    "passed": 1,
    "total": 1,
    "source": "github_cli",
    "measured": True,
}
RED_CI = {
    "available": True,
    "all_passed": False,
    "failed": 1,
    "pending": 0,
    "passed": 0,
    "total": 1,
    "source": "github_cli",
    "measured": True,
}
PENDING_CI = {
    "available": True,
    "all_passed": False,
    "failed": 0,
    "pending": 1,
    "passed": 0,
    "total": 1,
    "source": "github_cli",
    "measured": True,
}


def _approving_reviewers() -> tuple[list[ReviewerResult], ConsensusVerdict]:
    clean = ParsedTrailer(ReviewerVerdict.APPROVED, ReviewCounts(), ())
    reviewers = [
        with_reviewer_detail(
            ReviewerResult.completed(i, "test-agent", "test-model", f"r{i}.md", "", clean),
            {"roles": [{"role": "correctness", "verdict": "PASS", "review": "ok"}], "verified": [], "findings": []},
        )
        for i in (1, 2, 3)
    ]
    return reviewers, ConsensusVerdict.APPROVED


def _dispatcher(log: list[str]) -> Callable[..., int]:
    def fake_dispatcher(_role, _runner, _model, positional_args, **kwargs):
        result_file = Path(kwargs["result_file"])
        if "--resolve" in positional_args:
            log.append("resolver")
            payload = {"resolver": True, "dispositions": [], "error": None, "exit_code": 0, "output_tail": ""}
            result_file.write_text(json.dumps(payload), encoding="utf-8")
            return 0
        log.append("ensemble")
        reviewers, verdict = _approving_reviewers()
        result_file.write_text(json.dumps(serialize_review_outcome(reviewers, verdict)), encoding="utf-8")
        return 0

    return fake_dispatcher


@dataclass(frozen=True)
class _LoopOpts:
    head_sha: str
    ci_statuses: tuple[dict, ...]
    begin_calls: list[tuple[str | None, int]]
    merge_views: tuple[dict, ...] | None = None
    max_iterations: int = 3
    infra_error: str | None = None


def _run_loop(ctx: FlowContext, monkeypatch: pytest.MonkeyPatch, opts: _LoopOpts) -> dict:
    monkeypatch.delenv("HOLON_IN_SANDBOX", raising=False)
    monkeypatch.delenv("HOLON_ROLE", raising=False)
    statuses = list(opts.ci_statuses)
    idx = 0

    def fake_probe(*_args, **_kwargs):
        nonlocal idx
        current = statuses[min(idx, len(statuses) - 1)]
        idx += 1
        return dict(current)

    def fake_begin(context, repo_dir, head, iteration):
        opts.begin_calls.append((head, iteration))
        return orig_begin(context, repo_dir, head, iteration)

    orig_begin = delta_review.begin_review_pass
    target_obj = (
        None if opts.infra_error else ReviewTarget(raw=EXEC_TARGET, head_branch=EXEC_TARGET, head_sha=opts.head_sha)
    )
    fp_map = {HEAD_A: "pf2:aaa", HEAD_B: "pf2:bbb"}
    github = FakeGitHub(
        views=list(opts.merge_views) if opts.merge_views is not None else None,
        standing_view=merge_view(),
        head_sha=opts.head_sha,
    )
    patches = list(_host_loop_patches())
    for p in patches:
        p.start()
    try:
        with monkeypatch.context() as mp:
            mp.setattr(loop_iteration, "_resolve_reviewed_target", lambda *_a, **_kw: (target_obj, opts.infra_error))
            mp.setattr(
                "sandbox_executor.flow.review.local_tests.run_git",
                lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout=opts.head_sha + "\n"),
            )
            mp.setattr("sandbox_executor.flow.review.loop_runtime.probe_ci_checks", fake_probe)
            mp.setattr(loop_iteration, "sync_after_resolver_turn", lambda _c, tgt, _tb, _it: (tgt, None))
            mp.setattr(loop_iteration, "_commit_pending_ledger_rows", lambda *_a, **_kw: None)
            mp.setattr(
                "sandbox_executor.flow.review.loop_finalize._commit_pending_ledger_rows", lambda *_a, **_kw: None
            )
            mp.setattr("sandbox_executor.flow.review.resolver.push_commit", lambda *_a, **_kw: None)
            mp.setattr(delta_review, "begin_review_pass", fake_begin)
            mp.setattr(approval_gates, "approval_covers", lambda *_a, **_kw: ApprovalCoverage(False, CHANGED))
            mp.setattr(approval_gates, "approval_fingerprint_of", lambda _r, h, _b=None: fp_map.get(h))
            mp.setattr(loop_iteration, "approval_fingerprint_of", lambda _r, h, base_branch=None: fp_map.get(h))
            return run_review_loop(
                ctx,
                target=EXEC_TARGET,
                max_iterations=opts.max_iterations,
                auto_pr=False,
                ci_poll_interval=0.0,
                ci_wait_budget=0.0,
                sleep=lambda _: None,
                skip_post=True,
                github=github,
            )
    finally:
        for p in reversed(patches):
            p.stop()


def test_pending_ci_checkpoint_resume_reuses_held_diff_gate_and_skips_ensemble(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    first_log: list[str] = []
    first_begins: list[tuple[str | None, int]] = []
    ctx = _make_context(tmp_path, dispatcher=_dispatcher(first_log), intent_data={"slug": "pending-resume"})

    first_res = _run_loop(ctx, monkeypatch, _LoopOpts(HEAD_A, (PENDING_CI,), first_begins))
    assert first_res["consensus"]["approved"] is False
    assert first_res["consensus"]["status"] == "pending_ci"
    assert first_log == ["ensemble"]
    assert len(first_begins) == 1
    assert diff_gate_of(ctx) is not None and diff_gate_of(ctx).approved is True
    assert APPROVED_REVIEWERS in ctx.review_state

    restored_ctx = FlowContext.from_dict(json.loads(json.dumps(ctx.to_dict())))
    resume_log: list[str] = []
    resume_begins: list[tuple[str | None, int]] = []
    restored_ctx.dispatcher = _dispatcher(resume_log)

    resumed_res = _run_loop(restored_ctx, monkeypatch, _LoopOpts(HEAD_A, (GREEN_CI,), resume_begins))
    assert resumed_res["consensus"]["approved"] is True
    assert resume_log == []
    assert resume_begins == []
    assert diff_gate_of(restored_ctx).verdicts == ("APPROVED", "APPROVED", "APPROVED")
    assert any("DiffGate holds" in line and "skipping ensemble dispatch" in line for line in restored_ctx.logs)


def test_ci_only_retry_within_loop_reuses_held_diff_gate_on_second_iteration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    log: list[str] = []
    begins: list[tuple[str | None, int]] = []
    ctx = _make_context(tmp_path, dispatcher=_dispatcher(log), intent_data={"slug": "ci-retry"})

    res = _run_loop(ctx, monkeypatch, _LoopOpts(HEAD_A, (RED_CI, RED_CI, GREEN_CI), begins))
    assert res["consensus"]["approved"] is True
    assert res["consensus"]["passes"] == 2
    assert log == ["ensemble", "resolver"]
    assert len(begins) == 1
    assert any("DiffGate holds at iteration 2; skipping ensemble dispatch." in line for line in ctx.logs)


def test_diff_fingerprint_invalidation_triggers_normal_re_review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    first_log: list[str] = []
    first_begins: list[tuple[str | None, int]] = []
    ctx = _make_context(tmp_path, dispatcher=_dispatcher(first_log), intent_data={"slug": "fp-invalid"})

    _run_loop(ctx, monkeypatch, _LoopOpts(HEAD_A, (PENDING_CI,), first_begins))
    assert first_log == ["ensemble"]

    monkeypatch.setattr(approval_gates, "approval_covers", lambda *_a, **_kw: ApprovalCoverage(False, CHANGED))
    monkeypatch.setattr(
        approval_gates, "approval_fingerprint_of", lambda _r, h, _b=None: {HEAD_A: "pf2:aaa", HEAD_B: "pf2:bbb"}.get(h)
    )
    assert diff_gate_holds(ctx, str(tmp_path), HEAD_B) is False

    second_log: list[str] = []
    second_begins: list[tuple[str | None, int]] = []
    ctx.dispatcher = _dispatcher(second_log)
    res = _run_loop(ctx, monkeypatch, _LoopOpts(HEAD_B, (GREEN_CI,), second_begins))
    assert res["consensus"]["approved"] is True
    assert second_log == ["ensemble"]
    assert len(second_begins) == 1


@pytest.mark.parametrize(
    "mutator",
    [
        lambda state: state.pop(APPROVED_REVIEWERS, None),
        lambda state: state.__setitem__(APPROVED_REVIEWERS, state[APPROVED_REVIEWERS][:2]),
        lambda state: state.__setitem__(APPROVED_REVIEWERS, [{"broken": True}]),
    ],
)
def test_missing_or_malformed_persisted_reviewers_falls_back_to_normal_ensemble(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutator
):
    first_log: list[str] = []
    ctx = _make_context(tmp_path, dispatcher=_dispatcher(first_log), intent_data={"slug": "fallback"})
    _run_loop(ctx, monkeypatch, _LoopOpts(HEAD_A, (PENDING_CI,), []))
    mutator(ctx.review_state)

    second_log: list[str] = []
    second_begins: list[tuple[str | None, int]] = []
    ctx.dispatcher = _dispatcher(second_log)
    res = _run_loop(ctx, monkeypatch, _LoopOpts(HEAD_A, (GREEN_CI,), second_begins))
    assert res["consensus"]["approved"] is True
    assert second_log == ["ensemble"]
    assert len(second_begins) == 1


def test_reuse_never_approves_dirty_pr_or_red_ci_or_open_carried_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    seed = _make_context(tmp_path, dispatcher=_dispatcher([]), intent_data={"slug": "guards"})
    _run_loop(seed, monkeypatch, _LoopOpts(HEAD_A, (PENDING_CI,), []))
    saved = json.dumps(seed.to_dict())

    dirty_ctx = FlowContext.from_dict(json.loads(saved))
    dirty_log: list[str] = []
    dirty_ctx.dispatcher = _dispatcher(dirty_log)
    dirty_views = (merge_view("CONFLICTING", "DIRTY"), merge_view("CONFLICTING", "DIRTY"))
    dirty_res = _run_loop(
        dirty_ctx, monkeypatch, _LoopOpts(HEAD_A, (GREEN_CI,), [], merge_views=dirty_views, max_iterations=1)
    )
    assert dirty_res["consensus"]["approved"] is False
    assert dirty_log == []

    red_ctx = FlowContext.from_dict(json.loads(saved))
    red_log: list[str] = []
    red_ctx.dispatcher = _dispatcher(red_log)
    red_res = _run_loop(red_ctx, monkeypatch, _LoopOpts(HEAD_A, (RED_CI,), [], max_iterations=1))
    assert red_res["consensus"]["approved"] is False
    assert "ensemble" not in red_log

    pending_ctx = FlowContext.from_dict(json.loads(saved))
    pending_log: list[str] = []
    pending_ctx.dispatcher = _dispatcher(pending_log)
    pending_res = _run_loop(pending_ctx, monkeypatch, _LoopOpts(HEAD_A, (PENDING_CI,), [], max_iterations=1))
    assert pending_res["consensus"]["approved"] is False
    assert pending_log == []

    carried_ctx = FlowContext.from_dict(json.loads(saved))
    carried_ctx.carried_review_findings = serialize_open([CODE_FINDING], {})
    carried_log: list[str] = []
    carried_ctx.dispatcher = _dispatcher(carried_log)
    carried_res = _run_loop(carried_ctx, monkeypatch, _LoopOpts(HEAD_A, (GREEN_CI,), [], max_iterations=1))
    assert carried_res["consensus"]["approved"] is False
    assert "ensemble" not in carried_log


def test_dry_run_and_infra_error_never_reuse_held_reviewers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    seed = _make_context(tmp_path, dispatcher=_dispatcher([]), intent_data={"slug": "dry-infra"})
    _run_loop(seed, monkeypatch, _LoopOpts(HEAD_A, (PENDING_CI,), []))
    saved = json.dumps(seed.to_dict())

    dry_ctx = FlowContext.from_dict(json.loads(saved))
    dry_ctx.dry_run = True
    dry_res = _run_loop(dry_ctx, monkeypatch, _LoopOpts(HEAD_A, (GREEN_CI,), [], max_iterations=1))
    assert dry_res["consensus"]["approved"] is False
    assert not any("DiffGate holds" in line for line in dry_ctx.logs)

    infra_ctx = FlowContext.from_dict(json.loads(saved))
    infra_res = _run_loop(
        infra_ctx, monkeypatch, _LoopOpts(HEAD_A, (GREEN_CI,), [], max_iterations=1, infra_error="git resolve failed")
    )
    assert infra_res["consensus"]["approved"] is False
    assert not any("DiffGate holds" in line for line in infra_ctx.logs)
