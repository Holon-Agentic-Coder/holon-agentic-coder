from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.review import carried_findings
from sandbox_executor.flow.review.carried_findings import _CarriedPrePassDeps, _run_pre_iteration_carried_pass
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.review.resolver import ResolverOutcome
from sandbox_executor.flow.review.streaming_dispatch import _run_streaming_pass
from sandbox_executor.out_of_touch_set_evidence import collect_requests
from sandbox_executor.review_report import FindingDisposition, FindingRow
from sandbox_executor.review_target import ReviewTarget

from tests.flow.review.test_streaming_resolvers import (
    STREAMING_TARGET,
    _check,
    _ci_inputs,
    _init_git_repo,
    _status,
)
from tests.test_review_carried_findings import _carried_pass
from tests.test_review_dispatch import _make_context

HEAD_A = "a" * 40
HEAD_B = "b" * 40
EXEC_TARGET = "feature/exec"

FLAKE_ROW = FindingRow(
    id="FIND-CI-001-RUN",
    severity="important",
    path="",
    line=None,
    reviewers=(),
    summary=(
        "The CI run of the previously fixed head also failed these checks: "
        "pytest (run 111; failed steps: Run tests; failing tests: apps/demo/tests/test_flake.py::test_flaky)."
    ),
    recommendation="Fix the code so each named check passes.",
)

UNREPRODUCED_REJECTION = FindingDisposition(
    FLAKE_ROW.id,
    FLAKE_ROW.severity,
    FLAKE_ROW.path,
    FLAKE_ROW.line,
    FLAKE_ROW.summary,
    disposition="rejected",
    rejection_reason="inaccurate",
    evidence="could not reproduce the failure: reran apps/demo/tests/test_flake.py::test_flaky locally and it passed",
)


SPACED_FLAKE_ROW = replace(
    FLAKE_ROW,
    summary=(
        "The CI run of the previously fixed head also failed these checks: "
        "Test - Hygiene (run 111; failed steps: Run lint-md); "
        "unit (ubuntu-latest) (run 222; failed steps: Run tests)."
    ),
)

SPACED_REJECTION = replace(UNREPRODUCED_REJECTION, summary=SPACED_FLAKE_ROW.summary)

PENDING_FLAKE_DISPOSITION = replace(UNREPRODUCED_REJECTION, disposition="applied", rejection_reason=None)


def _ci_status(pytest_bucket: str) -> dict[str, Any]:
    checks = [
        {"name": "pytest", "bucket": pytest_bucket, "state": "SUCCESS" if pytest_bucket == "pass" else "FAILURE"},
        {"name": "hygiene", "bucket": "fail", "state": "FAILURE"},
    ]
    buckets = [str(check["bucket"]) for check in checks]
    return {
        "source": "github_cli",
        "measured": True,
        "total": 2,
        "passed": buckets.count("pass"),
        "failed": buckets.count("fail"),
        "pending": 0,
        "all_passed": "fail" not in buckets and "pending" not in buckets,
        "checks": checks,
    }


def _flake_loop_state(ci_status: dict[str, Any]) -> _ReviewLoopState:
    state = _ReviewLoopState.create(1, 3, False)
    state.carried_rows = [FLAKE_ROW]
    state.iter_findings = [FLAKE_ROW]
    state.all_dispositions = [UNREPRODUCED_REJECTION]
    state.last_ci_status = dict(ci_status)
    state.resolved_target = ReviewTarget(raw=EXEC_TARGET, head_branch=EXEC_TARGET, head_sha=HEAD_B)
    return state


def test_spaced_and_parenthesised_check_names_are_extracted_from_the_summary() -> None:
    assert carried_findings._CI_CHECK_IN_SUMMARY.findall(SPACED_FLAKE_ROW.summary) == [
        "Test - Hygiene",
        "unit (ubuntu-latest)",
    ]


def test_flake_clears_when_the_spaced_check_names_all_pass(tmp_path: Path) -> None:
    ctx = _make_context(tmp_path, intent_data={"slug": "ci-flake-spaced"})
    state = _flake_loop_state(
        {
            "checks": [
                {"name": name, "bucket": "pass", "state": "SUCCESS"}
                for name in (
                    "Test - Hygiene",
                    "unit (ubuntu-latest)",
                )
            ]
        }
    )
    state.carried_rows = [SPACED_FLAKE_ROW]
    state.iter_findings = [SPACED_FLAKE_ROW]
    state.all_dispositions = [SPACED_REJECTION]

    assert carried_findings._clear_stale_ci_in_loop(ctx, state, False) is True
    assert state.carried_rows == []
    assert state.iter_findings == []


def test_flake_does_not_clear_when_only_a_fragment_of_a_spaced_name_passes(tmp_path: Path) -> None:
    ctx = _make_context(tmp_path, intent_data={"slug": "ci-flake-fragment"})
    state = _flake_loop_state({"checks": [{"name": "Hygiene", "bucket": "pass", "state": "SUCCESS"}]})
    state.carried_rows = [SPACED_FLAKE_ROW]
    state.iter_findings = [SPACED_FLAKE_ROW]
    state.all_dispositions = [SPACED_REJECTION]

    assert carried_findings._clear_stale_ci_in_loop(ctx, state, False) is False
    assert state.carried_rows == [SPACED_FLAKE_ROW]
    assert state.iter_findings == [SPACED_FLAKE_ROW]


def test_pr_1566_replay_clears_the_carried_flake_in_loop_and_proceeds_to_rereview(tmp_path: Path) -> None:
    ctx = _make_context(tmp_path, intent_data={"slug": "ci-flake-replay"})
    state = _flake_loop_state(_ci_status("pass"))
    ctx.review_state["blocked_on"] = {"head_sha": HEAD_A, "finding_ids": ["FIND-CI-001-RUN"], "reason": "stale CI"}

    cleared = carried_findings._clear_stale_ci_in_loop(ctx, state, False)

    assert cleared is True
    assert state.carried_rows == []
    assert state.iter_findings == []
    assert "blocked_on" not in ctx.review_state
    assert not any("FIND-CI-001-RUN" in blocker for blocker in state.blockers)
    assert any("Cleared stale CI carried finding FIND-CI-001-RUN in loop" in line for line in ctx.logs)
    assert any("non-blocking flaky observation" in line and HEAD_B[:8] in line for line in ctx.logs)


def test_carried_flake_does_not_clear_while_the_same_check_still_fails_on_the_newer_head(tmp_path: Path) -> None:
    ctx = _make_context(tmp_path, intent_data={"slug": "ci-flake-still-red"})
    state = _flake_loop_state(_ci_status("fail"))

    cleared = carried_findings._clear_stale_ci_in_loop(ctx, state, False)

    assert cleared is False
    assert state.carried_rows == [FLAKE_ROW]
    assert state.iter_findings == [FLAKE_ROW]
    assert "blocked_on" not in ctx.review_state


def test_carried_flake_does_not_clear_without_an_unreproducible_rejection(tmp_path: Path) -> None:
    ctx = _make_context(tmp_path, intent_data={"slug": "ci-flake-no-evidence"})
    state = _flake_loop_state(_ci_status("pass"))
    state.all_dispositions = []

    cleared = carried_findings._clear_stale_ci_in_loop(ctx, state, False)

    assert cleared is False
    assert state.carried_rows == [FLAKE_ROW]
    assert state.iter_findings == [FLAKE_ROW]


def test_carried_flake_with_an_out_of_touch_set_marker_records_a_non_blocking_observation(tmp_path: Path) -> None:
    ctx = _make_context(tmp_path, intent_data={"slug": "ci-flake-marker"})
    state = _flake_loop_state(_ci_status("pass"))
    state.all_dispositions = [
        replace(
            UNREPRODUCED_REJECTION,
            evidence="could not reproduce; requires out-of-touch-set edit: apps/demo/tests/test_flake.py",
        )
    ]

    cleared = carried_findings._clear_stale_ci_in_loop(ctx, state, False)

    assert cleared is True
    assert state.carried_rows == []
    assert collect_requests(state.all_dispositions) is None
    assert not any("out-of-touch-set" in blocker for blocker in state.blockers)


def _no_diff_resolver(**_kwargs: Any) -> ResolverOutcome:
    return ResolverOutcome(head_sha=HEAD_B, pushed=False, error="nothing to commit (working tree clean)")


def test_pre_pass_replaces_the_clean_tree_halt_with_a_flaky_observation(tmp_path: Path) -> None:
    run = _carried_pass(tmp_path, _no_diff_resolver, head_sha=HEAD_B)
    run.recorder.all_dispositions.append(UNREPRODUCED_REJECTION)

    pre = _run_pre_iteration_carried_pass(
        [FLAKE_ROW], {}, run, _CarriedPrePassDeps(probe_ci=lambda: dict(_ci_status("pass")))
    )

    assert pre.blocked_on is None
    assert pre.carried_rows == []
    assert pre.resolver_error is None
    assert "blocked_on" not in run.context.review_state
    assert any("Cleared stale CI carried finding FIND-CI-001-RUN" in line for line in run.context.logs)
    assert any("non-blocking flaky observation" in line and "CI is green" not in line for line in run.context.logs)


def test_pre_pass_still_halts_on_a_clean_tree_when_the_same_check_still_fails(tmp_path: Path) -> None:
    run = _carried_pass(tmp_path, _no_diff_resolver, head_sha=HEAD_B)
    run.recorder.all_dispositions.append(UNREPRODUCED_REJECTION)

    pre = _run_pre_iteration_carried_pass(
        [FLAKE_ROW], {}, run, _CarriedPrePassDeps(probe_ci=lambda: dict(_ci_status("fail")))
    )

    assert pre.blocked_on is not None
    assert pre.blocked_on["finding_ids"] == ["FIND-CI-001-RUN"]
    assert [row.id for row in pre.carried_rows] == ["FIND-CI-001-RUN"]


def test_streaming_pass_drops_the_carried_flake_and_logs_a_flaky_observation(tmp_path: Path) -> None:
    repo, _remote, base_sha = _init_git_repo(tmp_path, {"alpha.py": "VAL = 1\n"})
    initial = _status(_check("pytest", "fail", "101"), _check("lint", "pending"))
    settled = _status(_check("pytest", "pass"), _check("lint", "pass"))
    dispatched: list[str] = []

    def probe() -> dict[str, Any]:
        return settled

    def resolver_fn(*, findings: list[FindingRow], **_kwargs: Any) -> ResolverOutcome:
        dispatched.extend(row.id for row in findings)
        return ResolverOutcome(head_sha=base_sha, pushed=False, tests_passed=True, test_summary="local ok")

    ctx = FlowContext(
        repo_dir=str(repo), execution_branch="feature/streaming", agent="a", model="m", token_reduce=False
    )
    inputs = _ci_inputs(probe, steps={"pytest": ["Run tests"]})
    state = _ReviewLoopState.create(1, 3, False, review_target="feature/streaming")
    state.iteration = 1
    state.resolved_target = replace(STREAMING_TARGET, head_sha=base_sha)
    state.last_ci_status = initial
    state.carried_rows = [FLAKE_ROW]
    state.iter_findings = [FLAKE_ROW]
    state.pending_dispositions = (PENDING_FLAKE_DISPOSITION,)
    state.all_dispositions = [replace(UNREPRODUCED_REJECTION, rejection_reason=None)]

    class _Recorder:
        def record(self, _iteration: int, _dispositions: Any) -> int:
            return 0

    class _Gate:
        def accept_resolver_evidence(self, _sha: str, _rejected: Any) -> None:
            return None

    rt = SimpleNamespace(
        context=ctx,
        repo_dir=str(repo),
        resolver_enabled=True,
        effective_dry_run=False,
        ci_seams=inputs,
        run_resolver_fn=resolver_fn,
        test_gate=_Gate(),
        recorder=_Recorder(),
    )

    assert _run_streaming_pass(rt, state, []) is True
    assert state.carried_rows == []
    assert state.iter_findings == []
    assert state.pending_dispositions == ()
    assert "FIND-CI-001-RUN" in dispatched
    assert any(
        "Cleared carried CI flake findings FIND-CI-001-RUN" in line and "pytest" in line and base_sha[:8] in line
        for line in ctx.logs
    )
