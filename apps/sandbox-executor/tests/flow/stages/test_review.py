"""Tests that Stage 4 never records or approves a test pass that Stage 3 did not measure."""

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus, run_review_loop, run_review_stage

from tests.flow.github.fake_github import FakeGitHub, merge_view
from tests.flow.helpers import _verified_diff


@pytest.fixture(autouse=True)
def isolated_cooldown_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def _git_ok(stdout: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=0, stdout=stdout, stderr="")


class _CallRecorder:
    def __init__(self, return_value: object = None, side_effect: Any = None) -> None:
        self.return_value = return_value
        self.side_effect = side_effect
        self.calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def __call__(self, *args: object, **kwargs: object) -> Any:
        self.calls.append((args, kwargs))
        if self.side_effect is not None:
            return self.side_effect(*args, **kwargs)
        return self.return_value

    @property
    def call_count(self) -> int:
        return len(self.calls)


class TestStage4TestEvidence:
    """Stage 4 never records or approves a test pass that Stage 3 did not measure."""

    @staticmethod
    def _ctx(tmp_path: Path, payload: dict[str, Any] | None, *, dry_run: bool = False) -> FlowContext:
        ctx = FlowContext(
            repo_dir=str(tmp_path),
            plan_branch="I-1-x/P-2-a-b/_",
            execution_branch="I-1-x/P-2-a-b/E-3-a-b/_",
            dry_run=dry_run,
        )
        if payload is not None:
            ctx.stage_results["execute"] = StageResult(
                stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS, payload=payload
            )
        return ctx

    def _loop(self, ctx: FlowContext) -> dict[str, Any]:
        # A clean PR with no CI checks reported (CI falls back to local tests); the post succeeds on the fake.
        github = FakeGitHub(standing_view=merge_view())
        with pytest.MonkeyPatch.context() as mp, _verified_diff():
            mp.setattr("shutil.which", lambda *_a, **_k: None)
            # No CI registration wait: these tests are about Stage 3 evidence, as when gh was absent.
            return run_review_loop(ctx, auto_pr=False, max_iterations=1, ci_registration_timeout=0, github=github)

    def test_local_tests_fallback_without_recorded_result_is_not_measured_and_never_approves(self, tmp_path):
        res = self._loop(self._ctx(tmp_path, {"exit_code": 0, "test_pass_rate": None}))

        assert res["consensus"]["approved"] is False
        assert res["ci_checks"]["all_passed"] is False
        assert res["ci_checks"]["measured"] is False
        assert res["ci_checks"]["checks"] == [{"name": "local_tests", "bucket": "skipping", "state": "NOT_MEASURED"}]
        assert res["findings"] == ["FIND-CI-001"]

    def test_review_loop_without_stage3_result_never_approves_on_local_tests(self, tmp_path):
        res = self._loop(self._ctx(tmp_path, None))

        assert res["consensus"]["approved"] is False
        assert res["ci_checks"]["measured"] is False

    def test_recorded_passing_result_approves(self, tmp_path):
        res = self._loop(self._ctx(tmp_path, {"head_sha": "stage3-head", "exit_code": 0, "test_pass_rate": 1.0}))

        assert res["consensus"]["approved"] is True
        assert res["ci_checks"]["all_passed"] is True
        assert "measured" not in res["ci_checks"]

    def test_recorded_failing_result_fails_local_tests(self, tmp_path):
        res = self._loop(self._ctx(tmp_path, {"head_sha": "stage3-head", "exit_code": 0, "test_pass_rate": 0.5}))

        assert res["consensus"]["approved"] is False
        assert res["ci_checks"]["checks"] == [{"name": "local_tests", "bucket": "fail", "state": "FAILURE"}]
        assert res["findings"] == ["FIND-CI-001"]

    def test_dry_run_flags_unmeasured_tests_on_its_simulated_consensus(self, tmp_path):
        res = self._loop(self._ctx(tmp_path, {"exit_code": 0}, dry_run=True))

        assert res["ci_checks"]["measured"] is False

    @pytest.mark.parametrize(
        ("payload", "expected"),
        [
            (
                {"exit_code": 0, "test_pass_rate": None},
                {"exit_code": 0, "pass_rate": None, "measured": False, "passed": None},
            ),
            ({"exit_code": 0}, {"exit_code": 0, "pass_rate": None, "measured": False, "passed": None}),
            (
                {"head_sha": "stage3-head", "exit_code": 0, "test_pass_rate": 1.0},
                {"exit_code": 0, "pass_rate": 1.0, "measured": True, "passed": True},
            ),
            (
                {"head_sha": "stage3-head", "exit_code": 0, "test_pass_rate": 0.5},
                {"exit_code": 0, "pass_rate": 0.5, "measured": True, "passed": False},
            ),
            ({"exit_code": 2}, {"exit_code": 2, "pass_rate": None, "measured": False, "passed": False}),
        ],
    )
    def test_review_package_test_results_reflect_recorded_evidence(self, tmp_path, monkeypatch, payload, expected):
        ctx = self._ctx(tmp_path, payload)
        loop_res = {"consensus": {"approved": False}, "mergeability": {"is_dirty": False}}
        monkeypatch.setattr("sandbox_executor.flow.stages.review.run_git", lambda *_a, **_k: _git_ok())
        monkeypatch.setattr("sandbox_executor.flow.stages.review.at_stage_boundary", lambda *_a, **_k: None)
        monkeypatch.setattr("sandbox_executor.flow.review.loop.run_review_loop", lambda *_a, **_k: loop_res)
        res = run_review_stage(ctx)

        results = res.payload["review_package"]["test_results"]
        assert {key: results[key] for key in expected} == expected
        assert {results[key] for key in ("source", "run_error")} == {None}

    def test_review_stage_approval_wording_and_status(self, tmp_path, monkeypatch):
        ctx = self._ctx(tmp_path, {"head_sha": "stage3-head", "exit_code": 0, "test_pass_rate": 1.0})
        loop_res = {
            "consensus": {"approved": True, "status": "approved"},
            "mergeability": {"is_dirty": False},
            "reviewers": [{"status": "COMPLETED", "verdict": "APPROVED"}],
        }
        monkeypatch.setattr("sandbox_executor.flow.stages.review.run_git", lambda *_a, **_k: _git_ok())
        monkeypatch.setattr("sandbox_executor.flow.stages.review.at_stage_boundary", lambda *_a, **_k: None)
        monkeypatch.setattr("sandbox_executor.flow.stages.review._checkout_execution_branch", lambda *_a, **_k: None)
        monkeypatch.setattr("sandbox_executor.flow.review.loop.run_review_loop", lambda *_a, **_k: loop_res)
        res = run_review_stage(ctx)

        assert res.status == StageStatus.APPROVED
        assert res.summary_line() == "review: approved"
        assert res.payload["approved"] is True
        assert res.payload["ready_for_maintainer_merge"] is True
        assert res.payload["halted_for_human"] is False
        assert any("Stage 4 approved: Review Loop reached consensus approval" in log for log in ctx.logs)
        assert not any("SAFETY HALT" in log for log in ctx.logs)
        approval_lines = [log for log in ctx.logs if "Stage 4 approved:" in log]
        assert len(approval_lines) == 1
        assert "ready for the maintainer to merge" not in approval_lines[0]
        assert "not ready to merge until Stage 5 succeeds" in approval_lines[0]

    def test_review_stage_dry_run_wording_and_status(self, tmp_path, monkeypatch):
        ctx = self._ctx(tmp_path, {"head_sha": "stage3-head", "exit_code": 0, "test_pass_rate": 1.0}, dry_run=True)
        loop_res = {
            "consensus": {"approved": False, "status": "not_measured"},
            "mergeability": {"is_dirty": False},
            "reviewers": [{"status": "COMPLETED", "verdict": "APPROVED"}],
        }
        monkeypatch.setattr("sandbox_executor.flow.stages.review.run_git", lambda *_a, **_k: _git_ok())
        monkeypatch.setattr("sandbox_executor.flow.stages.review.at_stage_boundary", lambda *_a, **_k: None)
        monkeypatch.setattr("sandbox_executor.flow.review.loop.run_review_loop", lambda *_a, **_k: loop_res)
        res = run_review_stage(ctx)

        assert res.status == StageStatus.HALTED_FOR_HUMAN
        assert res.summary_line() == "review: halted"
        assert res.payload["halted_for_human"] is True
        assert any("SAFETY HALT" in log for log in ctx.logs)
        assert any("Dry-run review loop finished; consensus not measured and not approved." in log for log in ctx.logs)


def test_the_review_stage_builds_one_adapter_and_hands_it_to_the_loop(tmp_path, monkeypatch):
    """Stage 4 constructs exactly one ``GitHubAdapter`` over the worktree and passes that instance to the loop."""
    ctx = FlowContext(repo_dir=str(tmp_path), execution_branch="I-1-x/P-2-a-b/E-3-a-b/_", token_reduce=False)
    loop_res = {"consensus": {"approved": False, "status": "failed"}, "mergeability": {"is_dirty": False}}
    github = FakeGitHub()
    adapter = _CallRecorder(return_value=github)
    loop = _CallRecorder(return_value=loop_res)
    monkeypatch.setattr("sandbox_executor.flow.stages.review.run_git", lambda *_a, **_k: _git_ok())
    monkeypatch.setattr("sandbox_executor.flow.stages.review.at_stage_boundary", lambda *_a, **_k: None)
    monkeypatch.setattr("sandbox_executor.flow.stages.review._checkout_execution_branch", lambda *_a, **_k: None)
    monkeypatch.setattr("sandbox_executor.flow.stages.review.GitHubAdapter", adapter)
    monkeypatch.setattr("sandbox_executor.flow.review.loop.run_review_loop", loop)
    run_review_stage(ctx)

    assert adapter.calls == [((ctx.target_worktree, {}), {})]
    assert len(loop.calls) == 1
    assert loop.calls[0][1]["github"] is github


def _approved_stage(ctx: FlowContext, loop_res: dict[str, Any]) -> StageResult:
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("sandbox_executor.flow.stages.review.run_git", lambda *_a, **_k: _git_ok())
        mp.setattr("sandbox_executor.flow.stages.review.at_stage_boundary", lambda *_a, **_k: None)
        mp.setattr("sandbox_executor.flow.stages.review._checkout_execution_branch", lambda *_a, **_k: None)
        mp.setattr("sandbox_executor.flow.review.loop.run_review_loop", lambda *_a, **_k: loop_res)
        return run_review_stage(ctx)


def test_the_review_stage_reports_the_counted_review_accounting(tmp_path):
    """Counts from the context reach the Stage 4 log, the payload and the flow summary lines."""
    from sandbox_executor.flow import review_summary_lines
    from sandbox_executor.review_accounting import count_accounting, count_carry_over

    ctx = FlowContext(repo_dir=str(tmp_path), execution_branch="I-1-x/P-2-a-b/E-3-a-b/_", token_reduce=False)
    for key in ("full_reviews", "scoped_reviews", "scoped_reviews", "pipeline_runs", "pipeline_reruns"):
        count_accounting(ctx, key)
    count_accounting(ctx, "non_defect_churn", "ci_noise")
    count_carry_over(ctx, "a" * 40, "b" * 40)
    loop_res = {
        "consensus": {"approved": True, "status": "approved"},
        "mergeability": {"is_dirty": False},
        "reviewers": [{"status": "COMPLETED", "verdict": "APPROVED"}],
    }

    res = _approved_stage(ctx, loop_res)

    accounting = res.payload["review_accounting"]
    assert res.payload["review_package"]["review_accounting"] == accounting
    assert (accounting["full_reviews"], accounting["scoped_reviews"], accounting["approval_carry_overs"]) == (1, 2, 1)
    assert "seen_events" not in accounting
    lines = review_summary_lines(loop_res)
    assert "  Reviews        : 1 full, 2 scoped; carry-overs: 1" in lines
    assert "  Non-defect churn: target merge 1, bookkeeping 0, CI noise 1" in lines
    assert any("Pipelines      : 1 run(s), 1 rerun(s)" in log for log in ctx.logs)


def test_a_legacy_loop_result_renders_review_churn_not_recorded(tmp_path):
    from sandbox_executor.flow import review_summary_lines

    ctx = FlowContext(repo_dir=str(tmp_path), execution_branch="I-1-x/P-2-a-b/E-3-a-b/_", token_reduce=False)
    loop_res = {"consensus": {"approved": False, "status": "failed"}, "mergeability": {"is_dirty": False}}

    res = _approved_stage(ctx, loop_res)

    assert res.payload["review_accounting"] is None
    assert "  Review churn   : not recorded" in review_summary_lines({"consensus": {"approved": False}})
    assert any("Review churn   : not recorded" in log for log in ctx.logs)


REVIEW_PAYLOAD_KEYS = {
    "review_package",
    "consensus",
    "halted_for_human",
    "human_merge_gate_enforced",
    "mergeability",
    "posting",
    "pr",
    "review_accounting",
}


def _quota_reviewer(index: int, agent: str, cause: str) -> dict[str, Any]:
    return {
        "index": index,
        "agent": agent,
        "model": f"{agent}-model",
        "status": "FAILED",
        "verdict": None,
        "failure_reason": f"the reviewer exited with code 3 ({cause}: error: quota reached",
    }


def _failed_review(tmp_path: Path, reviewers: list[dict[str, Any]], **loop: Any) -> tuple[FlowContext, StageResult]:
    from sandbox_executor.review_ensemble import ConsensusVerdict

    ctx = FlowContext(repo_dir=str(tmp_path), execution_branch="I-1-x/P-2-a-b/E-3-a-b/_", token_reduce=False)
    loop_res = {
        "consensus": {"approved": False, "status": "failed"},
        "mergeability": {"is_dirty": False},
        "reviewers": reviewers,
        "ensemble_verdict": str(ConsensusVerdict.FAILED),
        **loop,
    }
    return ctx, _approved_stage(ctx, loop_res)


def _parked_lines(ctx: FlowContext) -> list[str]:
    return [line for line in ctx.logs if "parked_quota" in line]


def test_a_quota_failed_reviewer_parks_the_review_stage(tmp_path):
    ctx, res = _failed_review(tmp_path, [_quota_reviewer(0, "codex-agent", "quota (resets 2026-11-27T10:30Z)")])

    record = res.payload["quota_park"]
    assert res.status == StageStatus.FAILED
    assert (record["status"], record["stage"]) == ("parked_quota", "review")
    assert (record["exhausted_agent"], record["exhausted_model"]) == ("codex-agent", "codex-agent-model")
    assert (record["reset_at"], record["resume_after"]) == ("2026-11-27T10:30:00Z", "2026-11-27T10:31:00Z")
    assert set(res.payload) >= REVIEW_PAYLOAD_KEYS
    assert res.error is not None and res.error.startswith("Autonomous review failed: the reviewer ensemble")
    assert "parked_quota" not in res.error and "Final verdicts:" in res.error
    assert ctx.stage_results["review"].payload["quota_park"] is record
    assert len(_parked_lines(ctx)) == 1
    assert all(part in _parked_lines(ctx)[0] for part in ("codex-agent", "codex-agent-model", "2026-11-27T10:31:00Z"))


def test_the_latest_named_reset_among_quota_failed_reviewers_is_recorded(tmp_path):
    reviewers = [
        _quota_reviewer(0, "early-agent", "quota (resets 2026-11-27T10:30Z)"),
        _quota_reviewer(1, "late-agent", "quota (resets 2026-11-27T13:15Z)"),
    ]
    _, res = _failed_review(tmp_path, reviewers)

    record = res.payload["quota_park"]
    assert (record["exhausted_agent"], record["exhausted_model"]) == ("late-agent", "late-agent-model")
    assert (record["reset_at"], record["resume_after"]) == ("2026-11-27T13:15:00Z", "2026-11-27T13:16:00Z")


def test_a_bare_quota_reason_records_null_times(tmp_path):
    reviewer = {
        **_quota_reviewer(0, "codex-agent", "quota"),
        "failure_reason": "the reviewer exited with code 3 (quota)",
    }
    _, res = _failed_review(tmp_path, [reviewer])

    assert (res.payload["quota_park"]["reset_at"], res.payload["quota_park"]["resume_after"]) == (None, None)


def test_a_review_failure_without_a_quota_failed_reviewer_has_no_park(tmp_path):
    reviewers = [
        {**_quota_reviewer(0, "a", "other"), "failure_reason": "the reviewer exited with code 1 (other: boom"},
        {"index": 1, "agent": "b", "model": "m", "status": "COMPLETED", "verdict": "CHANGES_REQUESTED"},
    ]
    ctx, res = _failed_review(tmp_path, reviewers)

    assert res.status == StageStatus.FAILED
    assert "quota_park" not in res.payload
    assert _parked_lines(ctx) == []


def test_an_approved_review_has_no_park(tmp_path):
    ctx = FlowContext(repo_dir=str(tmp_path), execution_branch="I-1-x/P-2-a-b/E-3-a-b/_", token_reduce=False)
    loop_res = {
        "consensus": {"approved": True, "status": "approved"},
        "mergeability": {"is_dirty": False},
        "reviewers": [{"status": "COMPLETED", "verdict": "APPROVED"}],
    }

    res = _approved_stage(ctx, loop_res)

    assert res.status == StageStatus.APPROVED
    assert "quota_park" not in res.payload


CLAUDE_QUOTA = "quota (resets 2026-11-27T10:30Z)"


def _claude_quota_loop(model: str = "claude-opus-5-5", **loop: Any) -> dict[str, Any]:
    from sandbox_executor.review_ensemble import ConsensusVerdict

    reviewer = {**_quota_reviewer(0, "claude-agent", CLAUDE_QUOTA), "model": model}
    return {
        "consensus": {"approved": False, "status": "failed"},
        "mergeability": {"is_dirty": False},
        "reviewers": [reviewer],
        "ensemble_verdict": str(ConsensusVerdict.FAILED),
        **loop,
    }


def _claude_review(
    tmp_path: Path, loop_results: list[dict[str, Any]], iterations_per_loop: int = 1, **fields: Any
) -> tuple[FlowContext, Any, Any]:
    params: dict[str, Any] = {"agent": "claude-agent", "model": "claude-opus-5-5", **fields}
    ctx = FlowContext(repo_dir=str(tmp_path), execution_branch="I-1-x/P-2-a-b/E-3-a-b/_", token_reduce=False, **params)

    def review_loop(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        ctx.review_iterations_done += iterations_per_loop
        return loop_results.pop(0)

    loop = _CallRecorder(side_effect=review_loop)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("sandbox_executor.flow.stages.review.run_git", lambda *_a, **_k: _git_ok())
        mp.setattr("sandbox_executor.flow.stages.review.at_stage_boundary", lambda *_a, **_k: None)
        mp.setattr("sandbox_executor.flow.stages.review._checkout_execution_branch", lambda *_a, **_k: None)
        mp.setattr("sandbox_executor.flow.review.loop.run_review_loop", loop)
        res = run_review_stage(ctx)
    return ctx, res, loop


def test_a_quota_failed_reviewer_of_the_flow_runner_steps_down_and_reruns_the_loop(tmp_path):
    approved = {
        "consensus": {"approved": True, "status": "approved"},
        "mergeability": {"is_dirty": False},
        "reviewers": [{"status": "COMPLETED", "verdict": "APPROVED"}],
    }
    ctx, res, loop = _claude_review(tmp_path, [_claude_quota_loop(), approved])

    assert loop.call_count == 2
    assert res.status == StageStatus.APPROVED
    assert ctx.model == "claude-sonnet-4-6"
    [step_down] = res.payload["model_step_downs"]
    assert (step_down["exhausted_model"], step_down["replacement_model"]) == ("claude-opus-5-5", "claude-sonnet-4-6")
    assert step_down["resume_after"] == "2026-11-27T10:31:00Z"
    assert "quota_park" not in res.payload
    assert any("Quota step-down" in line for line in ctx.logs)


def test_an_exhausted_ladder_parks_the_review_with_its_step_downs(tmp_path):
    loops = [_claude_quota_loop("claude-sonnet-4-6"), _claude_quota_loop("claude-haiku-4-5")]
    ctx, res, loop = _claude_review(tmp_path, loops, model="claude-sonnet-4-6")

    assert loop.call_count == 2
    assert res.status == StageStatus.FAILED
    assert [record["replacement_model"] for record in res.payload["model_step_downs"]] == ["claude-haiku-4-5"]
    record = res.payload["quota_park"]
    assert (record["stage"], record["exhausted_agent"], record["exhausted_model"]) == (
        "review",
        "claude-agent",
        "claude-haiku-4-5",
    )
    assert len(_parked_lines(ctx)) == 1


@pytest.mark.parametrize(
    ("loop_fields", "context_fields"),
    [
        ({"budget_breach": {"iteration": 1, "budget_seconds": 60}}, {}),
        ({"mergeability": {"is_dirty": True}}, {}),
        ({"mergeability": {"is_dirty": False, "merge_state_status": "MISSING_REF"}}, {}),
        ({"error": "empty_diff"}, {}),
        ({}, {"max_review_iterations": 3, "iterations_per_loop": 3}),
    ],
    ids=["budget-breach", "dirty", "missing-ref", "loop-error", "no-iterations-left"],
)
def test_no_step_down_when_the_review_cannot_be_retried(tmp_path, loop_fields, context_fields):
    ctx, res, loop = _claude_review(tmp_path, [_claude_quota_loop(**loop_fields)], **context_fields)

    assert loop.call_count == 1
    assert ctx.model == "claude-opus-5-5"
    assert "model_step_downs" not in res.payload
    assert res.payload["quota_park"]["exhausted_model"] == "claude-opus-5-5"


def test_dirty_mergeability_fails_closed_with_verdicts_and_direct_log(tmp_path):
    ctx = FlowContext(
        repo_dir=str(tmp_path),
        execution_branch="I-1-x/P-2-a-b/E-3-a-b/_",
        intent_data={"target_branch": "release"},
        token_reduce=False,
    )
    loop_res = {
        "consensus": {"approved": True, "status": "approved"},
        "mergeability": {"is_dirty": True, "merge_state_status": "DIRTY", "mergeable": "CONFLICTING"},
        "reviewers": [{"agent": "r1", "status": "COMPLETED", "verdict": "APPROVED"}],
    }

    res = _approved_stage(ctx, loop_res)

    assert res.status == StageStatus.FAILED
    assert res.error is not None
    assert "[CRITICAL: CI SIGNAL SUPPRESSED]" in res.error
    assert "against release" in res.error
    assert "Final verdicts:" in res.error
    assert any("[CRITICAL: CI SIGNAL SUPPRESSED]" in log for log in ctx.logs)
    assert not any("Stage 4 failed:" in log for log in ctx.logs)


def test_missing_ref_mergeability_fails_closed_with_unresolved_ref_and_target(tmp_path):
    ctx = FlowContext(
        repo_dir=str(tmp_path),
        execution_branch="I-1-x/P-2-a-b/E-3-a-b/_",
        intent_data={"target_branch": "main"},
        token_reduce=False,
    )
    loop_res = {
        "consensus": {"approved": False, "status": "failed"},
        "mergeability": {
            "is_dirty": False,
            "merge_state_status": "MISSING_REF",
            "mergeable": "UNKNOWN",
            "diagnostics": {"missing_ref": "origin/missing-branch"},
        },
        "reviewers": [],
    }

    res = _approved_stage(ctx, loop_res)

    assert res.status == StageStatus.FAILED
    assert res.error is not None
    assert "origin/missing-branch" in res.error
    assert "against main" in res.error
    assert "mergeStateStatus=MISSING_REF" in res.error
    assert any("Review halted:" in log for log in ctx.logs)
    assert not any("Stage 4 failed:" in log for log in ctx.logs)


def test_no_convergence_fails_closed_with_iterations_and_rejection_reason(tmp_path):
    ctx = FlowContext(repo_dir=str(tmp_path), execution_branch="I-1-x/P-2-a-b/E-3-a-b/_", token_reduce=False)
    loop_res = {
        "consensus": {"approved": False, "status": "rejected", "iterations": 3},
        "mergeability": {"is_dirty": False},
        "no_convergence": True,
        "reviewers": [{"agent": "r1", "status": "COMPLETED", "verdict": "CHANGES_REQUESTED"}],
    }

    res = _approved_stage(ctx, loop_res)

    assert res.status == StageStatus.FAILED
    assert res.error is not None
    assert "after 3 iteration(s)" in res.error
    assert "rejected: no-convergence" in res.error
    assert "Final verdicts:" in res.error


def test_consensus_blockers_with_routed_ci_failure_preserves_ci_and_blockers(tmp_path):
    ctx = FlowContext(repo_dir=str(tmp_path), execution_branch="I-1-x/P-2-a-b/E-3-a-b/_", token_reduce=False)
    ctx.review_state["ci_routing"] = {
        "last": {"head_sha": "abc123", "classification": "noise_infra", "reruns": 1},
    }
    loop_res = {
        "consensus": {"approved": False, "status": "blocked", "target_commit": "abc123"},
        "mergeability": {"is_dirty": False},
        "ci_checks": {"all_passed": False, "checks": [{"name": "unit-tests", "bucket": "fail", "state": "FAILURE"}]},
        "consensus_blockers": ["ci_gate: unit-tests"],
        "reviewers": [{"agent": "r1", "status": "COMPLETED", "verdict": "APPROVED"}],
    }

    res = _approved_stage(ctx, loop_res)

    assert res.status == StageStatus.FAILED
    assert res.error is not None
    assert "CI noise (runner failure) still red after 1 rerun: unit-tests." in res.error
    assert "Autonomous review blocked: consensus withheld by ci_gate: unit-tests" in res.error


def test_diff_summary_sums_non_metadata_numstat_and_excludes_metadata_paths(tmp_path, monkeypatch):
    ctx = FlowContext(
        repo_dir=str(tmp_path),
        plan_branch="I-1-x/P-2-a-b/_",
        execution_branch="I-1-x/P-2-a-b/E-3-a-b/_",
        token_reduce=False,
    )
    numstat = (
        "10\t2\tapps/sandbox-executor/src/sandbox_executor/flow/stages/review.py\n"
        "5\t1\tapps/sandbox-executor/tests/flow/stages/test_review.py\n"
        "40\t3\texecutions/E-123.md\n"
        "12\t0\tholon-knowledge/ledger/executions.jsonl\n"
    )

    def fake_git(args: list[str], **_kwargs: Any) -> SimpleNamespace:
        if args[:2] == ["diff", "--numstat"]:
            return _git_ok(numstat)
        return _git_ok("true\n")

    loop_res = {
        "consensus": {"approved": True, "status": "approved"},
        "mergeability": {"is_dirty": False},
        "reviewers": [{"status": "COMPLETED", "verdict": "APPROVED"}],
    }
    monkeypatch.setattr("sandbox_executor.flow.stages.review.run_git", fake_git)
    monkeypatch.setattr("sandbox_executor.flow.stages.review.qualify_branch_revision", lambda _d, b, **_kw: b)
    monkeypatch.setattr("sandbox_executor.flow.stages.review.at_stage_boundary", lambda *_a, **_k: None)
    monkeypatch.setattr("sandbox_executor.flow.stages.review._checkout_execution_branch", lambda *_a, **_k: None)
    monkeypatch.setattr("sandbox_executor.flow.review.loop.run_review_loop", lambda *_a, **_k: loop_res)
    res = run_review_stage(ctx)

    assert res.payload["review_package"]["diff_summary"] == {
        "files_changed": 2,
        "insertions": 15,
        "deletions": 3,
    }


def _record_prepare_seams(monkeypatch, *, checkout_err=None, sync_result=None) -> list[tuple[str, tuple, dict]]:
    calls: list[tuple[str, tuple, dict]] = []

    def recorder(name: str, result: Any):
        def record(*args: Any, **kwargs: Any) -> Any:
            calls.append((name, args, kwargs))
            return result

        return record

    monkeypatch.setattr(
        "sandbox_executor.flow.stages.review._checkout_execution_branch", recorder("checkout", checkout_err)
    )
    monkeypatch.setattr("sandbox_executor.flow.stages.review.at_stage_boundary", recorder("sync", sync_result))
    monkeypatch.setattr("sandbox_executor.flow.stages.review.repair_flow_markdown", recorder("repair", []))
    monkeypatch.setattr("sandbox_executor.flow.stages.review.push_branch", recorder("push", None))
    return calls


def _prepare(tmp_path: Path) -> tuple[FlowContext, StageResult | None]:
    from sandbox_executor.flow.stages.review import _prepare_review_worktree

    ctx = FlowContext(target_worktree=str(tmp_path), execution_branch="I-1-x/P-2-AB/E-3-AB/_", agent="a", model="m")
    return ctx, _prepare_review_worktree(ctx, "2026-01-01T00:00:00Z", [])


def test_prepare_review_worktree_repairs_flow_markdown_after_checkout_and_sync(tmp_path, monkeypatch):
    calls = _record_prepare_seams(monkeypatch)

    ctx, result = _prepare(tmp_path)

    assert result is None
    assert [name for name, _, _ in calls] == ["checkout", "sync", "repair"]
    _, repair_args, repair_kwargs = calls[-1]
    assert repair_args == (ctx.target_worktree, ctx.execution_branch)
    assert repair_kwargs["dry_run"] is False


def test_repair_push_pushes_the_execution_branch_from_the_worktree(tmp_path, monkeypatch):
    calls = _record_prepare_seams(monkeypatch)

    ctx, _ = _prepare(tmp_path)
    calls[-1][2]["push"]()

    _, push_args, push_kwargs = calls[-1]
    assert push_args == (ctx.target_worktree, ctx.execution_branch)
    assert push_kwargs["log"] == ctx.log


def test_failed_checkout_skips_the_markdown_repair(tmp_path, monkeypatch):
    calls = _record_prepare_seams(monkeypatch, checkout_err="pathspec did not match")

    _, result = _prepare(tmp_path)

    assert result is not None
    assert result.status == StageStatus.FAILED
    assert [name for name, _, _ in calls] == ["checkout"]


def test_failed_stage_start_sync_skips_the_markdown_repair(tmp_path, monkeypatch):
    sync_failure = StageResult(stage=FlowStage.REVIEW, status=StageStatus.FAILED, start_time="t", error="sync")
    calls = _record_prepare_seams(monkeypatch, sync_result=sync_failure)

    _, result = _prepare(tmp_path)

    assert result is sync_failure
    assert [name for name, _, _ in calls] == ["checkout", "sync"]
