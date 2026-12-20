from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from sandbox_executor.flow import FlowContext, StageStatus, load_checkpoint, run_review_stage, save_checkpoint
from sandbox_executor.flow.github.ci_policy import summarise_ci_checks
from sandbox_executor.flow.review import ci_noise_rerun, loop_resolver_step, records
from sandbox_executor.flow.review.approval_gates import APPROVED_REVIEWERS, DiffGate, record_diff_gate
from sandbox_executor.flow.review.budget_window import (
    _can_continue_review_loop,
    _is_budget_exhausted,
    _record_engine_loop_iterations,
)
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.review_accounting import (
    accounting_of,
    count_accounting,
    format_iteration_windows,
    iteration_windows_of,
    restart_review_passes,
    start_review_window,
)

from tests.flow.github.fake_github import ci_checks_payload
from tests.review_fakes import FAKE_HEAD_SHA, FakeEnsemble, clean_reviewer, install_fake_reviewers
from tests.review_loop_stubs import EXEC_TARGET, _ensemble_ctx, _LoopStubs

_LABEL_HYGIENE_FAILURE = summarise_ci_checks(
    [
        {
            "name": "label-hygiene",
            "bucket": "fail",
            "state": "FAILURE",
            "link": "https://github.com/o/r/actions/runs/91/job/5",
        }
    ]
)


def _checkpoint_ctx(tmp_path: Path, *, done: int, budget: int = 25, gate: DiffGate | None = None) -> FlowContext:
    ctx = FlowContext(
        repo_dir=str(tmp_path),
        intent_data={"slug": "budget-resume"},
        execution_branch=EXEC_TARGET,
        dry_run=True,
        token_reduce=False,
        max_review_iterations=budget,
        review_iterations_done=done,
    )
    if gate is not None:
        record_diff_gate(ctx, gate)
    path = save_checkpoint(ctx, str(tmp_path / "checkpoint.json"))
    return load_checkpoint(path).context


def _init_git_branch(repo: Path, branch: str) -> tuple[str, str]:
    def git(*args: str) -> str:
        proc = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
        return proc.stdout.strip()

    git("init", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test User")
    (repo / "a.txt").write_text("v1\n", encoding="utf-8")
    git("add", "a.txt")
    git("commit", "-m", "init")
    git("checkout", "-b", branch)
    first_sha = git("rev-parse", "HEAD")
    (repo / "a.txt").write_text("v2\n", encoding="utf-8")
    git("add", "a.txt")
    git("commit", "-m", "second")
    second_sha = git("rev-parse", "HEAD")
    return first_sha, second_sha


def _label_hygiene_resolver(target, iteration, findings, action_ids, rejected_findings):
    dispositions = [
        {
            "id": finding.id,
            "severity": finding.severity,
            "path": finding.path,
            "line": finding.line,
            "summary": finding.summary,
            "disposition": "rejected",
            "rejection_reason": "not diff-grounded",
            "evidence": ".github/workflows/hygiene.yml:12 checks PR labels outside the git diff",
        }
        for finding in findings
    ]
    return {"dispositions": dispositions, "head_sha": target.head_sha, "pushed": False}


def _hygiene_step_failures(_repo_dir, _proxy_env):
    return lambda check: {
        "name": check["name"],
        "failed_steps": ["Check PR labels"],
        "duration_seconds": 1.0,
        "timing_gate": False,
    }


def test_approved_head_resume_at_25_starts_fresh_window_dispatches_and_logs_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    ctx = _checkpoint_ctx(tmp_path, done=25, budget=25, gate=DiffGate(approved=True, reviewed_head=FAKE_HEAD_SHA))
    dispatched: list[dict] = []

    def stub_run_review_loop(**kwargs):
        dispatched.append(kwargs)
        return {
            "consensus": {"approved": True, "score": 1.0, "iterations": 1, "passes": 1, "status": "approved"},
            "total_iterations": 1,
            "counted_iterations": 1,
        }

    monkeypatch.setattr("sandbox_executor.flow.review.loop.run_review_loop", stub_run_review_loop)

    result = run_review_stage(ctx)

    assert result.status == StageStatus.APPROVED
    assert len(dispatched) == 1
    assert dispatched[0]["first_iteration"] == 1
    assert dispatched[0]["max_iterations"] == 25
    assert ctx.review_iterations_done == 1
    expected_windows = [{"window": 1, "iterations": 25, "cap": 25, "reason": "approved_head_resume"}]
    assert iteration_windows_of(ctx) == expected_windows

    saved = save_checkpoint(ctx, str(tmp_path / "checkpoint_after.json"))
    reloaded = load_checkpoint(saved).context
    assert iteration_windows_of(reloaded) == expected_windows
    assert reloaded.review_iterations_done == 1

    joined_logs = "\n".join(ctx.logs)
    assert "window 1: 25/25" in joined_logs
    assert "window 2: 1/25" in joined_logs


@pytest.mark.parametrize("gate", [None, DiffGate(approved=False, reviewed_head=FAKE_HEAD_SHA)])
def test_unapproved_checkpoint_at_25_still_halts_without_dispatching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gate: DiffGate | None
):
    ctx = _checkpoint_ctx(tmp_path, done=25, budget=25, gate=gate)
    monkeypatch.setattr(
        "sandbox_executor.flow.review.loop.run_review_loop",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not dispatch")),
    )

    result = run_review_stage(ctx)

    assert result.status == StageStatus.FAILED
    assert "exhausted after 25 iteration(s)" in str(result.error)
    assert iteration_windows_of(ctx) == []


def test_stale_approved_head_at_25_still_halts_without_dispatching(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    old_sha, _new_sha = _init_git_branch(tmp_path, EXEC_TARGET)
    ctx = _checkpoint_ctx(tmp_path, done=25, budget=25, gate=DiffGate(approved=True, reviewed_head=old_sha))
    monkeypatch.setattr(
        "sandbox_executor.flow.review.loop.run_review_loop",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not dispatch")),
    )

    result = run_review_stage(ctx)

    assert result.status == StageStatus.FAILED
    assert "exhausted after 25 iteration(s)" in str(result.error)
    assert iteration_windows_of(ctx) == []


def test_ci_label_hygiene_failure_after_unanimous_approval_does_not_increment_iteration_counter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from sandbox_executor.flow import run_review_loop

    ctx = _ensemble_ctx(tmp_path, max_review_iterations=25, review_iterations_done=1)
    record_diff_gate(ctx, DiffGate(approved=True, reviewed_head=FAKE_HEAD_SHA, iteration=1))
    ctx.review_state[APPROVED_REVIEWERS] = [records._reviewer_summary(clean_reviewer(i)) for i in range(1, 4)]

    ensemble = FakeEnsemble()
    install_fake_reviewers(monkeypatch, ensemble)
    monkeypatch.setattr(ci_noise_rerun, "gh_detail_lookup", _hygiene_step_failures)
    monkeypatch.setattr(loop_resolver_step, "gh_timing_seams", lambda r, p: (_hygiene_step_failures(r, p), list))

    with _LoopStubs(ci=_LABEL_HYGIENE_FAILURE):
        res = run_review_loop(
            ctx,
            target=EXEC_TARGET,
            max_iterations=24,
            ensemble_size=3,
            first_iteration=2,
            run_ensemble_fn=ensemble,
            run_resolver_fn=_label_hygiene_resolver,
            clock=lambda: 0.0,
            sleep=lambda _seconds: None,
        )

    _record_engine_loop_iterations(ctx, res)

    assert ensemble.calls == []
    assert res["counted_iterations"] == 1
    assert ctx.review_iterations_done == 1
    assert res["total_iterations"] == 4
    assert "ci-unchanged-no-findings" in str(res.get("error") or "")
    assert "label-hygiene" in str(res.get("error") or "")


def test_review_accounting_window_helpers_preserve_accounting_keys():
    ctx = FlowContext(max_review_iterations=25, review_iterations_done=0)
    count_accounting(ctx, "full_reviews")
    keys_before = set((accounting_of(ctx) or {}).keys())

    restart_review_passes(ctx)
    assert iteration_windows_of(ctx) == []

    ctx.review_iterations_done = 7
    restart_review_passes(ctx)
    assert ctx.review_iterations_done == 0
    assert iteration_windows_of(ctx) == [{"window": 1, "iterations": 7, "cap": 25, "reason": "restart"}]

    ctx.review_iterations_done = 25
    entry = start_review_window(ctx, reason="approved_head_resume")
    assert entry == {"window": 2, "iterations": 25, "cap": 25, "reason": "approved_head_resume"}
    assert ctx.review_iterations_done == 0
    assert format_iteration_windows(iteration_windows_of(ctx), 1, 25) == (
        "window 1: 7/25; window 2: 25/25; window 3: 1/25"
    )
    assert set((accounting_of(ctx) or {}).keys()) == keys_before


def test_small_budget_uncounted_ci_pass_does_not_prematurely_exhaust_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from sandbox_executor.flow import run_review_loop

    state = _ReviewLoopState.create(first_iteration=2, max_iterations=1, tests_failed=False)
    state.iteration = state.last_label
    assert _can_continue_review_loop(0, state) is True
    assert _is_budget_exhausted(state, 0) is False
    state.iteration = state.last_label + state.budget
    assert _can_continue_review_loop(0, state) is False
    assert _is_budget_exhausted(state, 0) is True

    ctx = _ensemble_ctx(tmp_path, max_review_iterations=2, review_iterations_done=1)
    record_diff_gate(ctx, DiffGate(approved=True, reviewed_head=FAKE_HEAD_SHA, iteration=1))
    ctx.review_state[APPROVED_REVIEWERS] = [records._reviewer_summary(clean_reviewer(i)) for i in range(1, 4)]

    ensemble = FakeEnsemble()
    install_fake_reviewers(monkeypatch, ensemble)
    monkeypatch.setattr(ci_noise_rerun, "gh_detail_lookup", _hygiene_step_failures)
    monkeypatch.setattr(loop_resolver_step, "gh_timing_seams", lambda r, p: (_hygiene_step_failures(r, p), list))

    with _LoopStubs(ci=_LABEL_HYGIENE_FAILURE) as stubs:

        def _resolver_fix_and_green(target, iteration, findings, action_ids, rejected_findings):
            stubs.github.checks = ci_checks_payload(passed=1)
            dispositions = [
                {
                    "id": finding.id,
                    "severity": finding.severity,
                    "path": finding.path,
                    "line": finding.line,
                    "summary": finding.summary,
                    "disposition": "applied",
                }
                for finding in findings
            ]
            return {"dispositions": dispositions, "head_sha": "fixed-ci-head-sha", "pushed": True}

        res = run_review_loop(
            ctx,
            target=EXEC_TARGET,
            max_iterations=1,
            ensemble_size=3,
            first_iteration=2,
            run_ensemble_fn=ensemble,
            run_resolver_fn=_resolver_fix_and_green,
            clock=lambda: 0.0,
            sleep=lambda _seconds: None,
        )

    assert res["approved"] is True
    assert len(ensemble.calls) == 1
    assert res["counted_iterations"] == 2
    assert res["total_iterations"] == 3
    assert "exhausted without consensus" not in "\n".join(ctx.logs)
