from __future__ import annotations

import dataclasses
import json
from types import SimpleNamespace

import pytest
from sandbox_executor.entrypoint.executor_test_run import measurement_fields
from sandbox_executor.entrypoint.test_failure_loop import LoopOutcome
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.github.ci_policy import local_tests_ci_status, summarise_ci_checks
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.review import approval_gates, local_tests, records
from sandbox_executor.flow.review.approval_coverage import CHANGED, SAME_FINGERPRINT, ApprovalCoverage
from sandbox_executor.flow.review.approval_gates import (
    APPROVED_REVIEWERS,
    GREEN,
    PENDING,
    RED,
    UNKNOWN,
    DiffGate,
    IterationGates,
    PipelineGate,
    diff_gate_holds,
    diff_gate_of,
    gates_summary,
    mark_pipeline_red,
    pipeline_gate_holds,
    pipeline_gate_of,
    pipeline_state_of,
    record_diff_gate,
    record_iteration_gates,
    record_pipeline_gate,
    reusable_approved_reviewers,
)
from sandbox_executor.flow.review.approval_revision import (
    _PASS_INTENT_REVISION_KEY,
    _REUSED_INTENT_REVISION_KEY,
    _ApprovalStanding,
)
from sandbox_executor.flow.review.background_stage_lifetime import STAGE_MEASUREMENT_ATTR
from sandbox_executor.flow.review.background_test_measurement import BackgroundTestMeasurement
from sandbox_executor.flow.review.ci_evidence import apply_local_test_evidence
from sandbox_executor.flow.review.ci_inspection import inspect_ci
from sandbox_executor.flow.review.ci_outcome import gate_ci_flags
from sandbox_executor.flow.review.recorded_test_blockers import (
    RecordedTestRun,
    recorded_run_location,
    recorded_test_run,
)
from sandbox_executor.flow.review.verdict import _finding_outcome_blockers
from sandbox_executor.plan_ev_calibration import EXECUTIONS_LEDGER_REL
from sandbox_executor.review_ensemble import ConsensusVerdict, ReviewerVerdict

from tests.flow.helpers import DEFERRED_EXECUTION_BRANCH, _append_jsonl, _git, unreduced_agent_context
from tests.flow.review.test_skip_redundant_review_tests import _inputs
from tests.flow.test_background_test_measurement import SUITE
from tests.review_fakes import clean_reviewer, objecting_reviewer

HEAD = "a" * 40
OTHER = "b" * 40
SAME_PREFIX = "a" * 7 + "c" * 33
REPO = "/repo"


@pytest.fixture(autouse=True)
def _no_git(monkeypatch):
    monkeypatch.setattr(approval_gates, "approval_covers", lambda *_a: ApprovalCoverage(False, CHANGED))
    monkeypatch.setattr(approval_gates, "approval_fingerprint_of", lambda *_a: None)


@pytest.mark.parametrize("diff_ok", [True, False])
@pytest.mark.parametrize("state", [GREEN, RED, PENDING, UNKNOWN])
def test_approval_is_the_conjunction_of_both_gates(tmp_path, diff_ok, state):
    ctx = unreduced_agent_context(repo_dir=str(tmp_path))
    record_diff_gate(ctx, DiffGate(diff_ok, HEAD))
    record_pipeline_gate(ctx, PipelineGate(HEAD, state))

    assert diff_gate_holds(ctx, REPO, HEAD) is diff_ok
    assert pipeline_gate_holds(ctx, HEAD) is (state == GREEN)
    assert (diff_gate_holds(ctx, REPO, HEAD) and pipeline_gate_holds(ctx, HEAD)) is (diff_ok and state == GREEN)


def test_recording_one_gate_never_changes_the_other(tmp_path):
    ctx = unreduced_agent_context(repo_dir=str(tmp_path))
    record_diff_gate(ctx, DiffGate(True, HEAD, "pf2:x"))
    record_pipeline_gate(ctx, PipelineGate(HEAD, RED))
    assert diff_gate_of(ctx) == DiffGate(True, HEAD, "pf2:x")

    record_diff_gate(ctx, DiffGate(False, OTHER))
    assert pipeline_gate_of(ctx) == PipelineGate(HEAD, RED)


@pytest.mark.parametrize("head", [OTHER, SAME_PREFIX, HEAD[:7], "", None])
def test_a_green_pipeline_on_another_head_never_holds(tmp_path, head):
    ctx = unreduced_agent_context(repo_dir=str(tmp_path))
    record_pipeline_gate(ctx, PipelineGate(HEAD, GREEN))
    assert pipeline_gate_holds(ctx, head) is False


def test_the_diff_gate_holds_on_a_covered_head(tmp_path, monkeypatch):
    ctx = unreduced_agent_context(repo_dir=str(tmp_path))
    record_diff_gate(ctx, DiffGate(True, HEAD))
    monkeypatch.setattr(approval_gates, "approval_covers", lambda *_a: ApprovalCoverage(True, SAME_FINGERPRINT))
    assert diff_gate_holds(ctx, REPO, OTHER) is True


def test_the_diff_gate_follows_its_own_fingerprint_on_a_moved_head(tmp_path, monkeypatch):
    ctx = unreduced_agent_context(repo_dir=str(tmp_path))
    record_diff_gate(ctx, DiffGate(True, HEAD, "pf2:same", "main"))
    seen: list[tuple] = []

    def fingerprint(repo_dir, head, base):
        seen.append((repo_dir, head, base))
        return "pf2:same" if head == OTHER else "pf2:changed"

    monkeypatch.setattr(approval_gates, "approval_fingerprint_of", fingerprint)
    assert diff_gate_holds(ctx, REPO, OTHER) is True
    assert diff_gate_holds(ctx, REPO, SAME_PREFIX) is False
    assert seen[0] == (REPO, OTHER, "main")


def test_an_unapproved_diff_gate_never_holds(tmp_path, monkeypatch):
    ctx = unreduced_agent_context(repo_dir=str(tmp_path))
    record_diff_gate(ctx, DiffGate(False, HEAD, "pf2:same"))
    monkeypatch.setattr(approval_gates, "approval_covers", lambda *_a: ApprovalCoverage(True, SAME_FINGERPRINT))
    assert diff_gate_holds(ctx, REPO, HEAD) is False


@pytest.mark.parametrize(
    ("ci_green", "ci_status", "state"),
    [
        (True, {}, GREEN),
        (False, {"pending": 2}, RED),
        (None, {"pending": 1}, PENDING),
        (None, {}, UNKNOWN),
        (None, {"all_passed": True}, GREEN),
        (None, {"all_passed": True, "pending": 1}, PENDING),
        (None, {"all_passed": False}, UNKNOWN),
    ],
)
def test_pipeline_state_of(ci_green, ci_status, state):
    assert pipeline_state_of(ci_green, ci_status) == state


@pytest.mark.parametrize("gates", [None, "x", {"diff": "x", "pipeline": 3}, {"diff": {}, "pipeline": {"state": GREEN}}])
def test_missing_or_malformed_records_read_as_absent(tmp_path, gates):
    ctx = unreduced_agent_context(repo_dir=str(tmp_path))
    ctx.review_state = {"gates": gates} if gates is not None else {}
    assert diff_gate_of(ctx) is None and pipeline_gate_of(ctx) is None
    assert (diff_gate_holds(ctx, REPO, HEAD) and pipeline_gate_holds(ctx, HEAD)) is False
    assert gates_summary(ctx) == {"diff": None, "pipeline": None}


def test_from_dict_tolerates_missing_keys_and_rejects_an_unknown_state():
    assert PipelineGate.from_dict({"head_sha": HEAD, "state": "purple"}).state == UNKNOWN
    assert DiffGate.from_dict({"reviewed_head": HEAD, "approved": "yes"}) == DiffGate(False, HEAD)


def test_flow_context_round_trip_keeps_the_gates(tmp_path):
    ctx = unreduced_agent_context(repo_dir=str(tmp_path))
    record_diff_gate(ctx, DiffGate(True, HEAD, "pf2:x", "main", 3, verdicts=("APPROVED",)))
    record_pipeline_gate(ctx, PipelineGate(HEAD, GREEN, ("11",)))
    restored = FlowContext.from_dict(ctx.to_dict())

    assert restored.review_state == ctx.review_state
    assert diff_gate_of(restored) == diff_gate_of(ctx)
    assert (diff_gate_holds(restored, REPO, HEAD) and pipeline_gate_holds(restored, HEAD)) is True
    assert FlowContext.from_dict({k: v for k, v in ctx.to_dict().items() if k != "review_state"}).review_state == {}


def test_mark_pipeline_red_keeps_the_diff_gate(tmp_path):
    ctx = unreduced_agent_context(repo_dir=str(tmp_path))
    record_diff_gate(ctx, DiffGate(True, HEAD))
    record_pipeline_gate(ctx, PipelineGate(HEAD, GREEN))
    mark_pipeline_red(ctx, OTHER, [{"run_id": "12", "conclusion": "failure"}, {"run_id": None}])

    assert pipeline_gate_of(ctx) == PipelineGate(OTHER, RED, ("12",), source="merged_head")
    assert diff_gate_holds(ctx, REPO, HEAD) is True
    assert (diff_gate_holds(ctx, REPO, OTHER) and pipeline_gate_holds(ctx, OTHER)) is False


def _record_gates(ctx, reviewers, verdict=ConsensusVerdict.CHANGES_REQUESTED, **facts):
    gates = IterationGates(
        HEAD, 2, reviewers, len(reviewers), True, [], True, {}, "main", fingerprint_of=lambda _head: "pf2:f"
    )
    record_iteration_gates(ctx, dataclasses.replace(gates, **facts), verdict)


def _three_clean():
    return [clean_reviewer(1), clean_reviewer(2), clean_reviewer(3)]


def test_a_clean_two_reviewer_ensemble_never_approves_the_diff(tmp_path):
    ctx = unreduced_agent_context(repo_dir=str(tmp_path))
    two = [clean_reviewer(1), clean_reviewer(2)]
    _record_gates(ctx, two, blockers=_finding_outcome_blockers(two, (), ()))

    assert diff_gate_of(ctx).approved is False and diff_gate_of(ctx).fingerprint is None
    assert (diff_gate_holds(ctx, REPO, HEAD) and pipeline_gate_holds(ctx, HEAD)) is False


def test_an_undisposed_finding_blocker_never_approves_the_diff(tmp_path):
    ctx = unreduced_agent_context(repo_dir=str(tmp_path))
    blocker = "1 finding(s) without a resolver outcome (applied with a commit or rejected with a reason): R1-F1"
    _record_gates(ctx, _three_clean(), blockers=[blocker])

    assert diff_gate_of(ctx).approved is False and diff_gate_of(ctx).fingerprint is None
    assert (diff_gate_holds(ctx, REPO, HEAD) and pipeline_gate_holds(ctx, HEAD)) is False


def test_three_clean_reviewers_without_blockers_approve_the_diff(tmp_path):
    ctx = unreduced_agent_context(repo_dir=str(tmp_path))
    _record_gates(ctx, _three_clean(), ConsensusVerdict.APPROVED)

    assert diff_gate_of(ctx).approved is True and diff_gate_of(ctx).fingerprint == "pf2:f"


@pytest.mark.parametrize("verdict", [ReviewerVerdict.CHANGES_REQUESTED, ReviewerVerdict.APPROVED])
def test_an_open_critical_finding_never_approves_the_diff(tmp_path, verdict):
    ctx = unreduced_agent_context(repo_dir=str(tmp_path))
    critical = objecting_reviewer(2, "critical", verdict)
    _record_gates(ctx, [clean_reviewer(1), critical])

    assert diff_gate_of(ctx).approved is False and diff_gate_of(ctx).fingerprint is None
    assert pipeline_gate_of(ctx).state == GREEN
    assert (diff_gate_holds(ctx, REPO, HEAD) and pipeline_gate_holds(ctx, HEAD)) is False


def test_a_blocker_never_approves_the_diff(tmp_path):
    ctx = unreduced_agent_context(repo_dir=str(tmp_path))
    _record_gates(ctx, [clean_reviewer(1)], None, blockers=["carried"])
    assert diff_gate_of(ctx).approved is False


def test_clean_reviewers_with_red_ci_approve_the_diff_only(tmp_path):
    ctx = unreduced_agent_context(repo_dir=str(tmp_path))
    link = "https://github.com/o/r/actions/runs/77/job/1"
    ci_status = {"checks": [{"bucket": "fail", "link": link}, {"bucket": "pass", "link": "x"}]}
    _record_gates(ctx, _three_clean(), ci_green=False, ci_status=ci_status)

    assert diff_gate_of(ctx) == DiffGate(True, HEAD, "pf2:f", "main", 2, "full", ("APPROVED",) * 3)
    assert pipeline_gate_of(ctx) == PipelineGate(HEAD, RED, ("77",))
    assert (diff_gate_holds(ctx, REPO, HEAD) and pipeline_gate_holds(ctx, HEAD)) is False


def test_drift_between_the_gates_and_the_verdict_is_logged(tmp_path):
    ctx = unreduced_agent_context(repo_dir=str(tmp_path))
    _record_gates(ctx, _three_clean())
    assert any("Gate drift at iteration 2" in line for line in ctx.logs)


def test_a_scoped_re_review_records_a_scoped_diff_gate(tmp_path):
    ctx = unreduced_agent_context(repo_dir=str(tmp_path))
    facts = IterationGates(HEAD, 3, [clean_reviewer(1)], 1, True, [], True, {}, "main", None, mode="scoped")
    record_iteration_gates(ctx, facts, ConsensusVerdict.APPROVED)
    assert diff_gate_of(ctx).mode == "scoped"


def test_a_red_state_without_a_failed_check_records_no_run_ids(tmp_path):
    ctx = unreduced_agent_context(repo_dir=str(tmp_path))
    ci_status = {"checks": [{"bucket": "pass", "link": "https://github.com/o/r/actions/runs/7/job/1"}]}
    _record_gates(ctx, [clean_reviewer(1)], ci_green=False, ci_status=ci_status)
    assert pipeline_gate_of(ctx).run_ids == ()


def test_an_objecting_reviewer_still_records_a_green_pipeline(tmp_path):
    ctx = unreduced_agent_context(repo_dir=str(tmp_path))
    critical = objecting_reviewer(2, "critical", ReviewerVerdict.CHANGES_REQUESTED)
    _record_gates(ctx, [clean_reviewer(1), critical], ci_green=None, ci_status={"all_passed": True, "pending": 0})
    assert pipeline_gate_of(ctx).state == GREEN


@pytest.mark.parametrize(
    ("ci_green", "ci_status", "verdict"),
    [
        (False, {}, ConsensusVerdict.CHANGES_REQUESTED),
        (None, {"pending": 1}, ConsensusVerdict.PENDING_CI),
    ],
)
def test_approved_diff_gate_persists_reviewers_across_json_checkpoint_round_trip(
    tmp_path, ci_green, ci_status, verdict
):
    ctx = unreduced_agent_context(repo_dir=str(tmp_path))
    reviewers = _three_clean()
    _record_gates(ctx, reviewers, verdict, ci_green=ci_green, ci_status=ci_status)

    raw_json = json.loads(json.dumps(ctx.to_dict()))
    restored_ctx = FlowContext.from_dict(raw_json)
    reused = reusable_approved_reviewers(restored_ctx, REPO, HEAD, 3)

    assert reused is not None
    assert [records._reviewer_summary(r) for r in reused] == [records._reviewer_summary(r) for r in reviewers]


def test_non_approved_diff_gate_clears_persisted_reviewers(tmp_path):
    ctx = unreduced_agent_context(repo_dir=str(tmp_path))
    _record_gates(ctx, _three_clean(), ci_green=False)
    assert APPROVED_REVIEWERS in ctx.review_state

    _record_gates(ctx, _three_clean(), blockers=["carried"])
    assert APPROVED_REVIEWERS not in ctx.review_state

    _record_gates(ctx, _three_clean(), ci_green=False)
    assert APPROVED_REVIEWERS in ctx.review_state
    record_diff_gate(ctx, DiffGate(False, HEAD))
    assert APPROVED_REVIEWERS not in ctx.review_state


def test_reusable_approved_reviewers_returns_none_when_diff_gate_does_not_hold(tmp_path):
    ctx = unreduced_agent_context(repo_dir=str(tmp_path))
    _record_gates(ctx, _three_clean(), ci_green=False)
    assert reusable_approved_reviewers(ctx, REPO, OTHER, 3) is None
    assert reusable_approved_reviewers(ctx, REPO, HEAD, 0) is None


@pytest.mark.parametrize(
    "mutator",
    [
        lambda state: state.pop(APPROVED_REVIEWERS, None),
        lambda state: state.__setitem__(APPROVED_REVIEWERS, "not-a-list"),
        lambda state: state.__setitem__(APPROVED_REVIEWERS, state[APPROVED_REVIEWERS][:2]),
        lambda state: state.__setitem__(APPROVED_REVIEWERS, [*state[APPROVED_REVIEWERS][:2], {"bad": True}]),
        lambda state: state[APPROVED_REVIEWERS][1].__setitem__("index", 1),
        lambda state: state[APPROVED_REVIEWERS][0].__setitem__("verdict", "CHANGES_REQUESTED"),
        lambda state: state[APPROVED_REVIEWERS][0].__setitem__("status", "FAILED"),
        lambda state: state[APPROVED_REVIEWERS][0].__setitem__("counts", {"critical": 0, "important": 0, "nit": 1}),
        lambda state: state[APPROVED_REVIEWERS][0].__setitem__(
            "findings", [{"severity": "nit", "file": "a.py", "line": 1, "summary": "x"}]
        ),
    ],
)
def test_reusable_approved_reviewers_fails_closed_on_invalid_stored_state(tmp_path, mutator):
    ctx = unreduced_agent_context(repo_dir=str(tmp_path))
    _record_gates(ctx, _three_clean(), ci_green=False)
    mutator(ctx.review_state)
    assert reusable_approved_reviewers(ctx, REPO, HEAD, 3) is None


def test_an_open_box_still_blocks_a_green_head(tmp_path, monkeypatch):
    open_box = "executions/E-3-a-b.md:9: unchecked acceptance checklist item: the halt is logged"
    monkeypatch.setattr(approval_gates, "acceptance_gate_blockers", lambda *_a: (open_box,))
    ctx = unreduced_agent_context(repo_dir=str(tmp_path))
    _record_gates(ctx, _three_clean(), ConsensusVerdict.APPROVED)

    assert diff_gate_of(ctx).approved is False
    assert pipeline_gate_of(ctx).state == GREEN
    assert any(f"[Review Loop] Acceptance gate blocker: {open_box}" in line for line in ctx.logs)


FRAGMENT_REL = "holon-knowledge/ledger/pending/executions/I-1-x.jsonl"
GATE_PREFIX = "[Review Loop] Acceptance gate blocker: "
NO_ROW = ", but no row of the executions ledger records it"
GREEN_COUNTS = {"test_pass_rate": 1.0, "tests_passed": 10, "tests_failed": 0, "tests_errored": 0, "test_exit_code": 0}
RED_COUNTS = {"test_pass_rate": 0.8, "tests_passed": 8, "tests_failed": 2, "tests_errored": 0, "test_exit_code": 1}
KNOWN_FAILURES = {
    **RED_COUNTS,
    "test_failure_classification": "pre-existing",
    "test_pre_existing_failures": ["tests/test_a.py::test_one", "tests/test_a.py::test_two"],
}
FAILING_RUN = TestMeasurement(0.8, 8, 2, 0, 1, None, "")
RED_STAGE_3_ROW = {
    "entry_type": "summary",
    "execution_id": "E-3-a-b",
    "status": "success",
    **measurement_fields(FAILING_RUN),
    "test_failure_rows": ["ACT-1"],
}
STAGE_3_RUN_ROW = {"event_type": "test_run", "execution_id": "E-3-a-b", "stage": "stage_3", "head_sha": OTHER}
PENDING_CHECK = {"name": "unit", "bucket": "pending", "state": "IN_PROGRESS"}
FAILED_CHECK = {"name": "docs", "bucket": "fail", "state": "FAILURE"}
RED_EXIT_ONLY = {**GREEN_COUNTS, "test_exit_code": 1}
LOCAL_RUN_ROW = {"action_id": "ACT-1", "event_type": "test_run", "execution_id": "E-3-a-b", "head_sha": OTHER}


def asked_context(tmp_path, **changes):
    asked = {"execution_branch": DEFERRED_EXECUTION_BRANCH, "intent_data": {"acceptance_criteria": ["The tests pass"]}}
    return unreduced_agent_context(repo_dir=str(tmp_path), **{**asked, **changes})


def _recorded_run_gate(ctx, monkeypatch, stage_3=None, rerun_status="blocked"):
    judged = FAILING_RUN if rerun_status == "blocked" else TestMeasurement(1.0, 10, 0, 0, 0, None, "")
    outcome = LoopOutcome(rerun_status, judged, "introduced", [{"action_id": "ACT-1"}])
    monkeypatch.setattr(local_tests, "run_git", lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=HEAD))
    monkeypatch.setattr(local_tests, "run_measurement", lambda *_a, **_k: FAILING_RUN)
    monkeypatch.setattr(local_tests, "_review_failure_loop", lambda *_a: SimpleNamespace(run=lambda *_run: outcome))
    if stage_3 is not None:
        payload = {"head_sha": HEAD, **stage_3}
        ctx.stage_results["execute"] = StageResult(FlowStage.EXECUTE, StageStatus.SUCCESS, payload=payload)
    return local_tests._ReviewTestGate(ctx, ctx.repo_dir, lambda _target: HEAD)


def run_facts(ctx, monkeypatch, stage_3=None, rerun_status="blocked", checks=()):
    ci_status = summarise_ci_checks(list(checks)) if checks else local_tests_ci_status()
    rate, failed = _recorded_run_gate(ctx, monkeypatch, stage_3, rerun_status).evidence(ci_status)
    apply_local_test_evidence(ci_status, failed, rate, dry_run=False, unmeasured_blocks=True)
    return {"ci_green": gate_ci_flags(ci_status, failed)[0], "ci_status": ci_status}


def _gate_blockers(ctx):
    return [line.split(GATE_PREFIX, 1)[1] for line in ctx.logs if GATE_PREFIX in line]


@pytest.mark.parametrize(
    ("stage_3", "rerun_status", "expected"),
    [
        pytest.param(GREEN_COUNTS, "blocked", RecordedTestRun("passed", "stage_3", HEAD), id="green"),
        pytest.param(KNOWN_FAILURES, "blocked", RecordedTestRun("passed", "stage_3", HEAD), id="only-known-failures"),
        pytest.param(RED_COUNTS, "blocked", RecordedTestRun("failed", "stage_3", HEAD), id="red-stage-3"),
        pytest.param(None, "flaky_passed", RecordedTestRun("passed", "review_local", HEAD), id="flaky-then-passed"),
        pytest.param(None, "blocked", RecordedTestRun("failed", "review_local", HEAD), id="red-local-run"),
    ],
)
def test_the_recorded_run_of_the_test_gate_decides_the_saved_approval(
    tmp_path, monkeypatch, stage_3, rerun_status, expected
):
    ctx = asked_context(tmp_path)
    row = LOCAL_RUN_ROW if stage_3 is None else RED_STAGE_3_ROW
    _append_jsonl(tmp_path / EXECUTIONS_LEDGER_REL, {"execution_id": "E-9-c-d"})
    _append_jsonl(tmp_path / EXECUTIONS_LEDGER_REL, row)
    facts = run_facts(ctx, monkeypatch, stage_3, rerun_status)
    _record_gates(ctx, _three_clean(), **facts)

    failed = expected.state == "failed"
    blocker = f"{EXECUTIONS_LEDGER_REL}:2: recorded test run of {HEAD[:9]} failed ({expected.test_source})"
    assert recorded_test_run(HEAD, **facts) == expected
    assert _gate_blockers(ctx) == ([blocker] if failed else [])
    assert diff_gate_of(ctx).approved is not failed
    assert (APPROVED_REVIEWERS in ctx.review_state) is not failed
    assert pipeline_gate_of(ctx).state == (RED if failed else GREEN)


@pytest.mark.parametrize("checks", [(PENDING_CHECK,), (FAILED_CHECK,), (PENDING_CHECK, FAILED_CHECK)])
@pytest.mark.parametrize(
    ("run", "blocks"),
    [
        pytest.param((RED_COUNTS, "blocked"), True, id="red-stage-3"),
        pytest.param((RED_EXIT_ONLY, "blocked"), True, id="red-by-its-exit-code-alone"),
        pytest.param((None, "blocked"), True, id="red-local-run"),
        pytest.param((GREEN_COUNTS, "blocked"), False, id="green"),
        pytest.param((KNOWN_FAILURES, "blocked"), False, id="only-known-failures"),
        pytest.param((None, "flaky_passed"), False, id="flaky-then-passed"),
    ],
)
def test_the_recorded_run_decides_beside_pending_and_failed_checks(tmp_path, monkeypatch, checks, run, blocks):
    ctx = asked_context(tmp_path)
    source, row = ("review_local", LOCAL_RUN_ROW) if run[0] is None else ("stage_3", RED_STAGE_3_ROW)
    _append_jsonl(tmp_path / EXECUTIONS_LEDGER_REL, row)
    facts = run_facts(ctx, monkeypatch, *run, checks)
    _record_gates(ctx, _three_clean(), **facts)

    blocker = f"{EXECUTIONS_LEDGER_REL}:1: recorded test run of {HEAD[:9]} failed ({source})"
    assert facts["ci_status"]["test_source"] == source
    assert _gate_blockers(ctx) == ([blocker] if blocks else [])
    assert diff_gate_of(ctx).approved is not blocks


@pytest.mark.parametrize(
    ("counts", "blocks"),
    [
        pytest.param(GREEN_COUNTS, False, id="green"),
        pytest.param(RED_COUNTS, True, id="red"),
        pytest.param(RED_EXIT_ONLY, True, id="red-by-its-exit-code-alone"),
    ],
)
def test_the_recorded_run_decides_on_a_conflicting_head_with_a_pending_check(tmp_path, monkeypatch, counts, blocks):
    ctx = asked_context(tmp_path)
    _append_jsonl(tmp_path / EXECUTIONS_LEDGER_REL, RED_STAGE_3_ROW)
    gate = _recorded_run_gate(ctx, monkeypatch, counts)
    ci = inspect_ci(_inputs(summarise_ci_checks([PENDING_CHECK]), test_gate=gate, is_dirty=True), ctx)
    _record_gates(ctx, _three_clean(), ci_green=ci.ci_green, ci_status=ci.ci_status)

    blocker = f"{EXECUTIONS_LEDGER_REL}:1: recorded test run of {HEAD[:9]} failed (stage_3)"
    assert (ci.ci_green, ci.tests_failed) == (False, blocks)
    assert _gate_blockers(ctx) == ([blocker] if blocks else [])
    assert diff_gate_of(ctx).approved is not blocks


UNFINISHED_RUN = TestMeasurement(None, None, None, None, 1, "the background test measurement did not finish", "")
GREEN_RUN = TestMeasurement(1.0, 10, 0, 0, 0, None, "")


@pytest.mark.parametrize("is_dirty", [False, True], ids=["mergeable", "conflicting"])
@pytest.mark.parametrize(("measurement", "blocks"), [(UNFINISHED_RUN, True), (GREEN_RUN, False)], ids=["red", "green"])
def test_a_resumed_background_run_decides_beside_a_pending_check(tmp_path, monkeypatch, is_dirty, measurement, blocks):
    ctx = asked_context(tmp_path, background_test_measurement=True)
    row = {**RED_STAGE_3_ROW, **measurement_fields(measurement), "test_measurement": "background", "head_sha": HEAD}
    _append_jsonl(tmp_path / EXECUTIONS_LEDGER_REL, row)
    suite = SUITE(lambda *_a, **_k: pytest.fail("a suite started"))
    background = BackgroundTestMeasurement(HEAD, suite, str(tmp_path))
    background.adopt(suite.recorded(row))
    setattr(ctx, STAGE_MEASUREMENT_ATTR, background)
    monkeypatch.setattr("sandbox_executor.flow.review.background_stage_lifetime.git_head", lambda _repo: HEAD)
    gate = _recorded_run_gate(ctx, monkeypatch)
    probed = {"test_gate": gate, "is_dirty": is_dirty, "ci_policy": CiWaitPolicy(0.0)}
    ci = inspect_ci(_inputs(summarise_ci_checks([PENDING_CHECK]), **probed), ctx)
    _record_gates(ctx, _three_clean(), ci_green=ci.ci_green, ci_status=ci.ci_status)

    blocker = f"{EXECUTIONS_LEDGER_REL}:1: recorded test run of {HEAD[:9]} failed (review_local)"
    assert (ci.tests_failed, ci.ci_status["test_source"]) == (blocks, "review_local")
    assert "local_test_excerpt" not in ci.ci_status
    assert _gate_blockers(ctx) == ([blocker] if blocks else [])
    assert diff_gate_of(ctx).approved is not blocks


def _status(all_passed, *, tests_failed=False, **fields):
    evidence = {"test_source": "ci_head", "test_head_sha": HEAD}
    ci_status = {"source": "github_cli", "all_passed": all_passed, "failed": 0, "pending": 0, **evidence, **fields}
    return {"ci_green": gate_ci_flags(ci_status, tests_failed)[0], "ci_status": ci_status}


NO_EVIDENCE = {"test_source": None, "test_head_sha": None}


@pytest.mark.parametrize(
    ("facts", "state"),
    [
        pytest.param(_status(True), "passed", id="green-ci-evidence"),
        pytest.param(_status(True, tests_failed=True), "failed", id="red-by-the-test-verdict-alone"),
        pytest.param(_status(True, tests_failed=True, test_head_sha=OTHER), "unmeasured", id="other-head"),
        pytest.param(_status(True, **NO_EVIDENCE), "unmeasured", id="no-evidence-green-ci"),
        pytest.param(_status(False, failed=1, **NO_EVIDENCE), "unmeasured", id="no-evidence-red-ci"),
        pytest.param(
            _status(False, failed=1, checks=[{"bucket": "fail"}, "x"]), "unmeasured", id="red-by-other-checks"
        ),
        pytest.param(_status(False, pending=1), "unmeasured", id="pending"),
        pytest.param(
            _status(False, failed=1, test_source="review_local", local_test_excerpt="exit code 3"),
            "failed",
            id="excerpt-of-a-failed-local-run",
        ),
        pytest.param(
            _status(False, failed=1, test_source="resolver_evidence", test_counts={"failed": 2}),
            "unmeasured",
            id="earlier-counts-beside-resolver-evidence",
        ),
    ],
)
def test_only_a_stated_test_verdict_reads_as_passed_or_failed(tmp_path, facts, state):
    ctx = asked_context(tmp_path)
    _append_jsonl(tmp_path / EXECUTIONS_LEDGER_REL, RED_STAGE_3_ROW)
    _record_gates(ctx, _three_clean(), **facts)

    assert recorded_test_run(HEAD, **facts).state == state
    assert diff_gate_of(ctx).approved is (state != "failed")
    assert len(_gate_blockers(ctx)) == (1 if state == "failed" else 0)


def _ledger_text(*lines):
    texts = [line if isinstance(line, str) else json.dumps(line, ensure_ascii=False) for line in lines]
    return "\n".join([*texts, ""])


PASSED_RERUN_ROW = {**RED_STAGE_3_ROW, "test_outcome": "passed_with_flaky"}


@pytest.mark.parametrize(
    ("files", "location"),
    [
        pytest.param({FRAGMENT_REL: _ledger_text({}, RED_STAGE_3_ROW)}, f"{FRAGMENT_REL}:2", id="fragment-file"),
        pytest.param(
            {EXECUTIONS_LEDGER_REL: _ledger_text("{broken", "", "[1]", {"note": "a\u2028b"}, RED_STAGE_3_ROW)},
            f"{EXECUTIONS_LEDGER_REL}:5",
            id="every-physical-line-counts",
        ),
        pytest.param(
            {EXECUTIONS_LEDGER_REL: _ledger_text(STAGE_3_RUN_ROW, RED_STAGE_3_ROW, RED_STAGE_3_ROW, {})},
            f"{EXECUTIONS_LEDGER_REL}:3",
            id="latest-red-row",
        ),
        pytest.param(
            {EXECUTIONS_LEDGER_REL: _ledger_text(STAGE_3_RUN_ROW)},
            f"{EXECUTIONS_LEDGER_REL}:1",
            id="test-run-row-of-an-earlier-commit",
        ),
        pytest.param(
            {
                EXECUTIONS_LEDGER_REL: _ledger_text(
                    RED_STAGE_3_ROW,
                    PASSED_RERUN_ROW,
                    {**RED_STAGE_3_ROW, **GREEN_COUNTS},
                    {**STAGE_3_RUN_ROW, "outcome": "success"},
                )
            },
            f"{EXECUTIONS_LEDGER_REL}:1",
            id="a-passed-row-is-never-named",
        ),
        pytest.param({EXECUTIONS_LEDGER_REL: _ledger_text(LOCAL_RUN_ROW)}, None, id="only-a-run-of-the-review"),
        pytest.param(
            {EXECUTIONS_LEDGER_REL: _ledger_text({**RED_STAGE_3_ROW, "execution_id": "E-9-c-d"})},
            None,
            id="only-another-execution",
        ),
        pytest.param({}, None, id="no-ledger"),
        pytest.param({f"{EXECUTIONS_LEDGER_REL}/x": ""}, None, id="unreadable-ledger"),
    ],
)
def test_a_failed_stage_3_run_blocks_and_names_the_ledger_row_that_records_it(tmp_path, monkeypatch, files, location):
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    ctx = asked_context(tmp_path)
    _record_gates(ctx, _three_clean(), **run_facts(ctx, monkeypatch, RED_COUNTS))

    named = f"{location or f'{EXECUTIONS_LEDGER_REL}:1'}: recorded test run of {HEAD[:9]} failed (stage_3)"
    assert _gate_blockers(ctx) == [named if location else f"{named}{NO_ROW}"]
    assert diff_gate_of(ctx).approved is False
    assert pipeline_gate_of(ctx).state == RED


@pytest.mark.parametrize(
    "row", [LOCAL_RUN_ROW, {**RED_STAGE_3_ROW, "test_measurement": "background"}], ids=["local", "background"]
)
def test_a_review_run_is_found_from_a_later_head_only_while_the_code_is_the_same(tmp_path, row):
    ctx = asked_context(tmp_path)
    ledger = tmp_path / EXECUTIONS_LEDGER_REL
    _git(tmp_path, "init", "-q")

    def commit(message):
        _git(tmp_path, "add", "-A")
        _git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", message)
        return _git(tmp_path, "rev-parse", "HEAD")

    tested = commit("tested")
    _append_jsonl(ledger, {**row, "head_sha": tested})
    _append_jsonl(ledger, {**LOCAL_RUN_ROW, "head_sha": tested, "outcome": "success"})
    ledger_only = commit("ledger")
    (tmp_path / "code.py").write_text("x = 1\n", encoding="utf-8")
    code_change = commit("code")

    status = {"test_source": "review_local"}
    assert recorded_run_location(ctx, tested, status) == (EXECUTIONS_LEDGER_REL, 1)
    assert recorded_run_location(ctx, ledger_only, status) == (EXECUTIONS_LEDGER_REL, 1)
    assert recorded_run_location(ctx, code_change, status) is None


def test_a_red_recorded_run_plays_no_part_without_acceptance_criteria(tmp_path, monkeypatch):
    ctx = asked_context(tmp_path, intent_data={})
    _append_jsonl(tmp_path / EXECUTIONS_LEDGER_REL, RED_STAGE_3_ROW)
    _record_gates(ctx, _three_clean(), **run_facts(ctx, monkeypatch, RED_COUNTS))

    assert diff_gate_of(ctx).approved is True
    assert not any(GATE_PREFIX in line for line in ctx.logs)


@pytest.mark.parametrize(
    "stored_revision",
    [None, "2026-01-01T00:00:00Z@2", "text1:0123456789abcdef"],
    ids=["absent", "legacy", "text-digest"],
)
def test_reused_approval_preserves_intent_revision_verbatim_across_checkpoint_round_trip(
    tmp_path, monkeypatch, stored_revision
):
    monkeypatch.setattr(approval_gates, "_approval_counts", lambda *_a: _ApprovalStanding(True, "same_head"))
    ctx = unreduced_agent_context(repo_dir=str(tmp_path))
    reviewers = _three_clean()
    record_diff_gate(ctx, DiffGate(True, HEAD, "pf2:f", "main", 1, "full", ("APPROVED",) * 3, stored_revision))
    ctx.review_state[APPROVED_REVIEWERS] = [records._reviewer_summary(r) for r in reviewers]

    restored = FlowContext.from_dict(json.loads(json.dumps(ctx.to_dict())))
    reused = reusable_approved_reviewers(restored, REPO, HEAD, 3)
    assert reused is not None
    assert restored.review_state[_REUSED_INTENT_REVISION_KEY] == {"stored": stored_revision}
    restored.review_state[_PASS_INTENT_REVISION_KEY] = "text1:ffffffffffffffff"

    _record_gates(restored, reused, ConsensusVerdict.APPROVED)

    assert diff_gate_of(restored).intent_revision == stored_revision
    assert _REUSED_INTENT_REVISION_KEY not in restored.review_state
    assert _PASS_INTENT_REVISION_KEY not in restored.review_state
