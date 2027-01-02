from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.calibration_review_churn import review_churn_report_lines
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus, run_review_loop
from sandbox_executor.flow.review import ci_unchanged_guard, loop_state
from sandbox_executor.flow.review.loop_runtime import _iteration_convergence
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.stages.review import _describe_consensus_failure
from sandbox_executor.flow.stages.review_outcome import ReviewOutcomeContext
from sandbox_executor.review_accounting import accounting_of, count_accounting, settle_review_loop
from sandbox_executor.review_convergence import (
    CI_UNCHANGED_CAUSE,
    CI_UNCHANGED_HALT_ITERATIONS,
    DEFAULT_MAX_REVIEW_ITERATIONS,
    CiUnchangedStreak,
    ci_unchanged_halt_message,
    ci_unchanged_halted,
    convergence_signal,
    iteration_cap_reached,
    next_ci_unchanged_streak,
    unconverged_review_message,
)
from sandbox_executor.review_report import FindingDisposition, finding_signature
from sandbox_executor.review_target import ReviewTarget

from tests.flow.helpers import _git
from tests.review_fakes import FakeEnsemble, objecting_reviewer, with_clean_peers
from tests.review_flow_repo import flow_worktree_copy
from tests.review_loop_stubs import EXEC_TARGET, _ensemble_ctx, _LoopStubs, _rows

FINDING_SUMMARY = "important problem in the handler"
EXPLICIT_REVIEW_CAP = 4


def _applied(findings: Any) -> list[dict[str, Any]]:
    return [
        {
            "id": f.id,
            "severity": f.severity,
            "path": f.path,
            "line": f.line,
            "summary": f.summary,
            "disposition": "applied",
        }
        for f in findings
    ]


def _committing_resolver(work: Path, passes: list[int]):
    def resolver(target, iteration, findings, action_ids, rejected_findings):
        passes.append(iteration)
        (work / "src" / "app.py").write_text(f"x = {iteration + 1}\n", encoding="utf-8")
        _git(work, "add", "src/app.py")
        _git(work, "commit", "-q", "-m", f"fix iteration {iteration}")
        _git(work, "push", "-q", "origin", f"HEAD:refs/heads/{EXEC_TARGET}")
        return {"dispositions": _applied(findings), "head_sha": _git(work, "rev-parse", "HEAD"), "pushed": True}

    return resolver


def _repeating_ensemble(dispatches: list[int]) -> FakeEnsemble:
    def ensemble(size: int):
        dispatches.append(size)
        return with_clean_peers([objecting_reviewer(1)])

    return FakeEnsemble(ensemble)


@pytest.fixture
def non_converging_loop(tmp_path, tmp_path_factory, monkeypatch) -> dict[str, Any]:
    _, work = flow_worktree_copy(tmp_path_factory, tmp_path)
    dispatches: list[int] = []
    passes: list[int] = []

    def real_head(repo_dir: str, review_target: str):
        return ReviewTarget(review_target, review_target, _git(work, "rev-parse", "HEAD")), None

    monkeypatch.setattr("sandbox_executor.flow.review.loop_iteration._resolve_reviewed_target", real_head)
    context = _ensemble_ctx(work, max_review_iterations=EXPLICIT_REVIEW_CAP)
    with _LoopStubs():
        loop_res = run_review_loop(
            context,
            target=EXEC_TARGET,
            max_iterations=context.max_review_iterations,
            ensemble_size=3,
            run_ensemble_fn=_repeating_ensemble(dispatches),
            run_resolver_fn=_committing_resolver(work, passes),
        )
    return {"context": context, "loop_res": loop_res, "dispatches": dispatches, "passes": passes, "work": work}


def _outcome(consensus_info: dict[str, Any], loop_res: dict[str, Any]) -> ReviewOutcomeContext:
    return ReviewOutcomeContext(
        start_time="2026-12-10T00:00:00Z",
        end_time="2026-12-10T00:01:00Z",
        review_package={},
        consensus_info=consensus_info,
        mergeability={},
        loop_res=loop_res,
        reviewers=loop_res.get("reviewers") or [],
        dry_run_simulation=False,
    )


def test_the_default_review_cap_is_the_documented_twenty_five(tmp_path):
    assert DEFAULT_MAX_REVIEW_ITERATIONS == 25
    assert _ensemble_ctx(tmp_path).max_review_iterations == 25


def test_a_finding_raised_past_the_cap_ends_in_a_re_scope_report_not_another_review(non_converging_loop):
    context, loop_res = non_converging_loop["context"], non_converging_loop["loop_res"]
    consensus_info = {**loop_res["consensus"], "max_review_iterations": context.max_review_iterations}

    message = _describe_consensus_failure(context, _outcome(consensus_info, loop_res))

    assert context.max_review_iterations == EXPLICIT_REVIEW_CAP != DEFAULT_MAX_REVIEW_ITERATIONS
    assert len(non_converging_loop["dispatches"]) == 4
    assert non_converging_loop["passes"] == [1, 2, 3, 4]
    assert loop_res["consensus"]["approved"] is False
    assert loop_res["consensus"]["iterations"] == 4
    assert "stopped at the review iteration cap (4 of 4) without converging; re-scope:" in message
    assert FINDING_SUMMARY in message


def test_every_iteration_row_records_its_convergence_signal(non_converging_loop):
    rows = [row for row in _rows(non_converging_loop["work"], "ACT-REV") if "review_reviewer_index" not in row]
    signals = [row["review_convergence"] for row in rows]

    assert [signal["iteration"] for signal in signals] == [1, 2, 3, 4]
    assert [signal["repeated_findings"] for signal in signals] == [0, 1, 1, 1]
    assert [signal["new_findings"] for signal in signals] == [1, 0, 0, 0]
    assert [signal["head_moved"] for signal in signals] == [False, True, True, True]


def test_a_re_raised_rejected_nit_counts_as_repeated_not_new():
    reviewer = objecting_reviewer(1, severity="nit")
    finding = reviewer.findings[0]
    sig = finding_signature(finding.severity, finding.path, finding.line, finding.summary)
    state = _ReviewLoopState.create(1, 4, False, review_target=EXEC_TARGET)
    state.iteration, state.reviewers = 2, [reviewer]
    state.rejected_history[sig] = FindingDisposition(
        "R1-F1", finding.severity, finding.path, finding.line, finding.summary, rejection_reason="inaccurate"
    )

    signal = _iteration_convergence(state)

    assert (signal["repeated_findings"], signal["new_findings"]) == (1, 0)


def test_convergence_signal_counts_new_and_repeated_findings():
    signal = convergence_signal(2, {"a", "b"}, {"b", "c"}, "head-1", "head-2")

    assert (signal.open_findings, signal.new_findings, signal.repeated_findings) == (2, 1, 1)
    assert signal.head_moved is True
    assert convergence_signal(1, {"a"}, set(), "", "head-1").head_moved is False
    assert convergence_signal(3, {"a"}, {"a"}, "head-1", "head-1").head_moved is False


@pytest.mark.parametrize(
    ("consensus", "reached"),
    [
        ({"approved": True, "iterations": 4, "max_review_iterations": 4}, False),
        ({"approved": False, "iterations": 3, "max_review_iterations": 4}, False),
        ({"approved": False, "iterations": 4, "max_review_iterations": 4}, True),
        ({"approved": False, "iterations": "4", "max_review_iterations": 4}, False),
        ({"approved": False, "iterations": True, "max_review_iterations": True}, False),
        ({"approved": False, "iterations": 4, "max_review_iterations": 0}, False),
    ],
)
def test_iteration_cap_reached_only_for_an_unapproved_run_at_the_cap(consensus, reached):
    assert iteration_cap_reached(consensus) is reached


def _open_finding(number: int) -> dict[str, Any]:
    return {"severity": "important", "path": f"src/m{number}.py", "line": number, "summary": f"problem {number}"}


AT_CAP = {"approved": False, "iterations": 4, "max_review_iterations": 4}


def test_no_convergence_message_is_unchanged():
    message = unconverged_review_message({**AT_CAP, "iterations": 3}, {"no_convergence": True}, "r1", True)

    assert message == (
        "Autonomous review halted after 3 iteration(s): finding set did not converge across 3 consecutive "
        "iterations (r1; rejected: no-convergence)."
    )


def test_re_scope_names_at_most_five_findings_including_a_fix_applied_at_the_cap():
    applied = {**_open_finding(9), "path": "src/fixed.py", "line": None, "id": "R1-F1", "disposition": "applied"}
    loop_res = {
        "open_findings": [_open_finding(n) for n in range(1, 5)],
        "dispositions": [applied],
        "reviewers": [_raised(applied)],
    }

    message = unconverged_review_message(AT_CAP, loop_res, "r1", True)

    assert message is not None
    assert message.startswith(
        "Autonomous review stopped at the review iteration cap (4 of 4) without converging; re-scope: "
        "important src/m1.py:1 problem 1; "
    )
    assert "important src/fixed.py problem 9" in message
    assert message.count("important src/") == 5
    assert "--amend-intent" in message and "--max-review-iterations" in message
    assert "re-cut" not in message


def _raised(*findings: dict[str, Any]) -> dict[str, Any]:
    return {"findings": [{**f, "file": f["path"]} for f in findings]}


def test_re_scope_skips_a_reused_id_applied_in_an_earlier_reviewed_iteration():
    earlier = {**_open_finding(7), "id": "R1-F1", "disposition": "applied"}
    final = {**_open_finding(8), "id": "R1-F1", "disposition": "applied"}
    loop_res = {"dispositions": [earlier, final], "reviewers": [_raised(final)]}

    message = unconverged_review_message(AT_CAP, loop_res, "r1", True)

    assert message is not None
    assert "problem 8" in message and "problem 7" not in message


def test_re_scope_caps_the_named_findings_at_five():
    loop_res = {"open_findings": [_open_finding(n) for n in range(1, 8)]}

    message = unconverged_review_message(AT_CAP, loop_res, "r1", True)

    assert message is not None
    assert "problem 5" in message and "problem 6" not in message


def test_no_re_scope_without_objections_or_below_the_cap():
    loop_res = {"open_findings": [_open_finding(1)]}

    assert unconverged_review_message(AT_CAP, loop_res, "r1", False) is None
    assert unconverged_review_message({**AT_CAP, "iterations": 3}, loop_res, "r1", True) is None


def test_red_ci_at_the_cap_with_approving_reviewers_keeps_the_ci_report(tmp_path):
    context = FlowContext(repo_dir=str(tmp_path), execution_branch=EXEC_TARGET)
    reviewers = [{"status": "completed", "verdict": "APPROVED", "counts": {}} for _ in range(3)]
    ci_checks = {"measured": True, "all_passed": False, "failed": 1, "passed": 0, "pending": 0, "total": 1}
    loop_res = {"reviewers": reviewers, "ci_checks": ci_checks, "tests_failed": True}

    message = _describe_consensus_failure(context, _outcome(dict(AT_CAP), loop_res))

    assert "re-scope" not in message
    assert "requested changes" not in message


def _flow_context_with_review(approved: bool) -> FlowContext:
    context = FlowContext()
    count_accounting(context, "full_reviews")
    context.review_iterations_done = 3
    context.stage_results["review"] = StageResult(
        stage=FlowStage.REVIEW, status=StageStatus.SUCCESS, payload={"consensus": {"approved": approved}}
    )
    return context


def test_accounting_of_a_flow_context_records_iterations_against_the_cap():
    accounting = accounting_of(_flow_context_with_review(approved=True))

    assert accounting is not None
    assert accounting["review_loop"] == {"iterations": 3, "cap": 25, "converged": True}
    assert accounting_of(_flow_context_with_review(approved=False))["review_loop"]["converged"] is False


def test_accounting_without_iterations_done_has_no_review_loop():
    context = FlowContext()
    count_accounting(context, "full_reviews")

    assert "review_loop" not in accounting_of(context)


def test_a_carried_review_loop_round_trips_and_a_malformed_one_is_dropped():
    accounting = accounting_of(_flow_context_with_review(approved=True))

    assert accounting_of({"review_accounting": accounting}) == accounting
    malformed = {**accounting, "review_loop": {"iterations": -1, "cap": 4, "converged": True}}
    assert "review_loop" not in accounting_of({"review_accounting": malformed})


def test_settle_review_loop_reads_the_stage_consensus():
    accounting = accounting_of(_flow_context_with_review(approved=False))

    settle_review_loop(accounting, {"approved": True})

    assert accounting["review_loop"]["converged"] is True


def test_review_churn_section_states_iterations_against_the_cap():
    accounting = accounting_of(_flow_context_with_review(approved=True))

    lines = review_churn_report_lines({"review_accounting": accounting})

    assert "- **Review iterations:** `3` of cap `25`; converged: `yes`" in lines
    assert not any("Review iterations" in line for line in review_churn_report_lines({}))


def test_the_ci_unchanged_halt_constants():
    assert CI_UNCHANGED_HALT_ITERATIONS == 3
    assert CI_UNCHANGED_CAUSE == "ci-unchanged-no-findings"


def test_identical_failing_checks_on_the_same_head_count_up():
    streak = None
    counts = []
    for _ in range(3):
        streak = next_ci_unchanged_streak(streak, ["unit-tests", "lint"], "head-a", True)
        counts.append(streak.count if streak else 0)
    assert counts == [1, 2, 3]
    assert streak == CiUnchangedStreak(("lint", "unit-tests"), "head-a", 3)


def test_failing_check_names_compare_order_insensitively():
    first = next_ci_unchanged_streak(None, ["b", "a"], "head-a", True)
    assert next_ci_unchanged_streak(first, ["a", "b"], "head-a", True) == CiUnchangedStreak(("a", "b"), "head-a", 2)


@pytest.mark.parametrize(
    ("failing_checks", "head"),
    [(["a", "c"], "head-a"), (["a"], "head-a"), (["a", "b"], "head-b")],
    ids=["changed-set", "shrunk-set", "new-head"],
)
def test_a_changed_failing_set_or_head_restarts_the_count(failing_checks, head):
    previous = CiUnchangedStreak(("a", "b"), "head-a", 2)
    assert next_ci_unchanged_streak(previous, failing_checks, head, True) == CiUnchangedStreak(
        tuple(sorted(failing_checks)), head, 1
    )


@pytest.mark.parametrize(
    ("failing_checks", "head", "approved_without_findings"),
    [(["a"], "head-a", False), ([], "head-a", True), (["a"], "", True)],
    ids=["finding-or-objection", "green-ci", "no-head"],
)
def test_the_streak_resets_without_red_ci_a_head_or_a_clean_approval(failing_checks, head, approved_without_findings):
    previous = CiUnchangedStreak(("a",), "head-a", 2)
    assert next_ci_unchanged_streak(previous, failing_checks, head, approved_without_findings) is None


def test_the_halt_fires_at_the_third_unchanged_iteration():
    assert ci_unchanged_halted(None) is False
    assert ci_unchanged_halted(CiUnchangedStreak(("a",), "head-a", 2)) is False
    assert ci_unchanged_halted(CiUnchangedStreak(("a",), "head-a", 3)) is True


def test_the_halt_message_names_the_cause_the_checks_and_the_count():
    message = ci_unchanged_halt_message(CiUnchangedStreak(("lint", "unit-tests"), "head-a", 3))
    assert message.startswith(f"{CI_UNCHANGED_CAUSE}: CI checks lint, unit-tests failed unchanged")
    assert "for 3 consecutive iterations" in message
    assert "outside review" in message


@pytest.mark.parametrize(
    "template",
    [
        "CI checks failed in iteration {n}: ledger-invariants.",
        "Local tests failed in iteration {n} (defect): tests/test_a.py.",
        "CI timing gate failed in iteration {n}: every test passed but the job exceeded its time.",
    ],
)
def test_advance_convergence_streak_normalizes_iteration_number_in_ci_summaries(template: str) -> None:
    from sandbox_executor.review_report import FindingRow

    state = _ReviewLoopState.create(1, 25, False, review_target=EXEC_TARGET)
    state.resolved_target = ReviewTarget(EXEC_TARGET, EXEC_TARGET, "sha-same")
    halted = []
    for n in (1, 2, 3):
        state.iteration = n
        row = FindingRow(f"FIND-CI-{n:03d}", "important", "", None, (), template.format(n=n), "fix")
        halted.append(loop_state._advance_convergence_streak(state, [row], change_key="pf2:same"))

    assert halted == [False, False, True]
    assert state.no_convergence is True


def test_advance_convergence_streak_still_resets_when_failing_check_changes() -> None:
    from sandbox_executor.review_report import FindingRow

    state = _ReviewLoopState.create(1, 25, False, review_target=EXEC_TARGET)
    state.resolved_target = ReviewTarget(EXEC_TARGET, EXEC_TARGET, "sha-same")
    for n, check in ((1, "lint"), (2, "lint"), (3, "unit-tests")):
        state.iteration = n
        row = FindingRow(
            f"FIND-CI-{n:03d}", "important", "", None, (), f"CI checks failed in iteration {n}: {check}.", "fix"
        )
        assert loop_state._advance_convergence_streak(state, [row], change_key="pf2:same") is False

    assert state.no_convergence is False
    assert state.unchanged_streak == 1


def test_ci_unchanged_guard_halts_across_ledger_only_head_commits(tmp_path: Path, tmp_path_factory: Any) -> None:
    _, work = flow_worktree_copy(tmp_path_factory, tmp_path)
    context = _ensemble_ctx(work)
    state = _ReviewLoopState.create(1, 25, False, review_target=EXEC_TARGET)
    state.target_branch = "main"
    state.last_ci_status = {"checks": [{"name": "ledger-invariants", "bucket": "fail", "state": "FAILURE"}]}
    state.reviewers = with_clean_peers([])

    class _Rt:
        def __init__(self) -> None:
            self.context = context
            self.repo_dir = str(work)
            self.effective_dry_run = False

    rt: Any = _Rt()
    ledger = work / "holon-knowledge" / "ledger" / "executions.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    results = []
    for n in (1, 2, 3):
        with ledger.open("a", encoding="utf-8") as fh:
            fh.write(f'{{"action_id": "ACT-{n}"}}\n')
        _git(work, "add", "holon-knowledge/ledger/executions.jsonl")
        _git(work, "commit", "-q", "-m", f"chore(review): record review ledger rows (iteration {n})")
        state.resolved_target = ReviewTarget(EXEC_TARGET, EXEC_TARGET, _git(work, "rev-parse", "HEAD"))
        results.append(ci_unchanged_guard._halt_on_unchanged_ci(rt, state))

    assert results == [False, False, True]
    assert state.infra_error is not None and CI_UNCHANGED_CAUSE in state.infra_error
