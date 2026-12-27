from __future__ import annotations

import dataclasses
import json
from types import SimpleNamespace

import pytest
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.github import ci_head_checks
from sandbox_executor.flow.review import approval_gates, records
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
from sandbox_executor.flow.review.verdict import _finding_outcome_blockers
from sandbox_executor.review_ensemble import ConsensusVerdict, ReviewerVerdict

from tests.flow.helpers import unreduced_agent_context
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


NOTE_COUNT = "reported test failures: 11 failed"
UNIT_CHECK = "unit (ubuntu-latest)"
MACOS_CHECK = "unit (macos-latest)"
UNIT_STEP = "Run unit tests"
UNREADABLE = None


def _check_run(name, number=1, **overrides):
    url = f"https://github.com/o/r/actions/runs/{number}/job/{number}"
    run = {"id": number, "name": name, "status": "completed", "conclusion": "success", "head_sha": HEAD}
    return {**run, "details_url": url, **overrides}


def _step(conclusion="success", name=UNIT_STEP):
    return {"name": name, "conclusion": conclusion}


def _jobs(*steps, name=UNIT_CHECK):
    return {"jobs": [{"name": name, "steps": list(steps)}]}


PROVEN = _jobs(_step(name="Checkout repository"), _step(), _step("skipped", "Upload timing record"))


def _fake_github(monkeypatch, check_runs, jobs=PROVEN):
    def stdout(argv, _repo_dir, _proxy_env):
        if any(argument.endswith("/check-runs") for argument in argv):
            if check_runs is UNREADABLE:
                return UNREADABLE
            return "\n".join(json.dumps({**run, "check_suite_id": 1}) for run in check_runs)
        if any(argument.endswith("/check-suites") for argument in argv):
            return json.dumps({"id": 1, "status": "completed"})
        if argv[1:3] == ["run", "view"]:
            answer = jobs.get(argv[3], jobs) if isinstance(jobs, dict) else jobs
            return json.dumps(answer) if isinstance(answer, dict) else answer
        return ""

    monkeypatch.setattr(ci_head_checks, "_run_gh", SimpleNamespace(stdout=stdout))


def _approved_with_notes(tmp_path, monkeypatch, blockers):
    monkeypatch.setattr(approval_gates, "acceptance_gate_blockers", lambda *_a: tuple(blockers))
    ctx = unreduced_agent_context(repo_dir=str(tmp_path))
    _record_gates(ctx, _three_clean(), ConsensusVerdict.APPROVED)
    return diff_gate_of(ctx).approved, ctx


def test_counts_in_the_notes_do_not_block_a_head_whose_green_ci_ran_the_unit_tests(tmp_path, monkeypatch):
    jobs = {"1": PROVEN, "3": _jobs(_step("skipped"), name=MACOS_CHECK)}
    checks = [_check_run(UNIT_CHECK), _check_run("build", number=2), _check_run(MACOS_CHECK, number=3)]
    _fake_github(monkeypatch, checks, jobs)

    approved, ctx = _approved_with_notes(tmp_path, monkeypatch, [NOTE_COUNT, "reported test failures: 2 failed"])

    assert approved is True
    assert any("2 test failure count(s)" in line for line in ctx.logs)


SHARDS = ("unit (ubuntu-latest, shard 1 of 2)", "unit (ubuntu-latest, shard 2 of 2)")


@pytest.mark.parametrize(
    ("check_runs", "jobs"),
    [
        pytest.param(UNREADABLE, PROVEN, id="checks-unreadable"),
        pytest.param([], PROVEN, id="no-checks"),
        pytest.param([_check_run("build")], PROVEN, id="no-unit-check"),
        pytest.param([_check_run(UNIT_CHECK, head_sha=OTHER)], PROVEN, id="other-head"),
        pytest.param([_check_run(UNIT_CHECK, status="in_progress", conclusion="")], PROVEN, id="unit-pending"),
        pytest.param([_check_run(UNIT_CHECK, conclusion="skipped")], PROVEN, id="unit-job-skipped"),
        pytest.param([_check_run(UNIT_CHECK, details_url=None)], PROVEN, id="no-run-id"),
        pytest.param(
            [_check_run(UNIT_CHECK), _check_run("build", number=2, conclusion="failure")], PROVEN, id="other-failed"
        ),
        pytest.param(
            [_check_run(UNIT_CHECK), _check_run("build", number=2, status="queued", conclusion="")],
            PROVEN,
            id="other-pending",
        ),
        pytest.param([_check_run(UNIT_CHECK)], UNREADABLE, id="jobs-unreadable"),
        pytest.param([_check_run(UNIT_CHECK)], "not json", id="jobs-not-json"),
        pytest.param([_check_run(UNIT_CHECK)], json.dumps({"jobs": [1]}), id="jobs-malformed"),
        pytest.param([_check_run(UNIT_CHECK)], _jobs(_step("skipped")), id="step-skipped"),
        pytest.param([_check_run(UNIT_CHECK)], _jobs(_step("failure")), id="step-failed"),
        pytest.param([_check_run(UNIT_CHECK)], _jobs(_step(name="Checkout repository")), id="step-absent"),
        pytest.param([_check_run(UNIT_CHECK)], _jobs(_step(), _step("skipped")), id="one-of-two-steps-skipped"),
        pytest.param([_check_run(UNIT_CHECK)], _jobs(_step(), name="build"), id="step-only-in-another-job"),
        pytest.param(
            [_check_run(SHARDS[0]), _check_run(SHARDS[1], number=2)],
            {"1": _jobs(_step(), name=SHARDS[0]), "2": _jobs(_step("skipped"), name=SHARDS[1])},
            id="one-of-two-unit-jobs-skipped-its-step",
        ),
    ],
)
def test_counts_in_the_notes_block_without_that_proof(tmp_path, monkeypatch, check_runs, jobs):
    _fake_github(monkeypatch, check_runs, jobs)

    approved, _ctx = _approved_with_notes(tmp_path, monkeypatch, [NOTE_COUNT])

    assert approved is False


def test_an_unmet_criterion_still_blocks_a_green_head(tmp_path, monkeypatch):
    _fake_github(monkeypatch, [_check_run(UNIT_CHECK)])
    unmet = "unchecked acceptance checklist item: the halt is logged"

    approved, _ctx = _approved_with_notes(tmp_path, monkeypatch, [NOTE_COUNT, unmet])

    assert approved is False
