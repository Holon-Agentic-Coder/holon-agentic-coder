from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from pathlib import Path

import pytest
from sandbox_executor.flow import (
    carried_blocker,
    deserialize_carried,
    in_flight,
    load_checkpoint,
    local_tests_ci_status,
    merge_findings,
    save_checkpoint,
    serialize_open,
    undisposed,
)
from sandbox_executor.flow.in_flight import InFlightFlow
from sandbox_executor.flow.review.carried_findings import (
    CarriedPass,
    _CarriedPrePassDeps,
    _run_pre_iteration_carried_pass,
)
from sandbox_executor.flow.review.loop import _run_engine_review_loop
from sandbox_executor.flow.review.resolver import DispositionRecorder, ResolverOutcome
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.out_of_touch_set_evidence import CONTRADICTING_TEST_REASON
from sandbox_executor.review_ensemble import (
    ConsensusVerdict,
    ParsedTrailer,
    ReviewCounts,
    ReviewerResult,
    ReviewerVerdict,
    ReviewFinding,
    serialize_review_outcome,
)
from sandbox_executor.review_report import FindingDisposition, FindingRow
from sandbox_executor.review_target import ReviewTarget

from tests.flow.helpers import _git
from tests.flow.review.test_contradicting_test_widening import (
    CONTRADICTING,
    CONTRADICTING_REPAIRED,
    LEAVES_THE_TEST,
    REPAIRS_THE_TEST,
    REVIEWED,
    _branch_worktree,
    _merge_main_with_contradicting_test,
    _run_loop,
)
from tests.review_flow_repo import plan_rows_on_origin
from tests.review_loop_stubs import EXEC_TARGET, _CallSpy
from tests.test_review_dispatch import _host_loop_patches, _make_context

NIT_A = FindingRow("R1-F1", "nit", "flow/calibrate_rerun.py", 40, (1,), "approval_pr_number runs outside try", "Move.")
NIT_B = FindingRow("R1-F2", "nit", "flow/calibrate_rerun.py", 90, (1,), "refreshed result is not stored", "Store.")
SESSION_LIMIT = "You've hit your session limit"


def test_open_findings_round_trip_through_the_checkpoint_shape():
    raw = serialize_open([NIT_A, NIT_B], {"R1-F1": "ACT-FIND-1"})

    rows, action_ids = deserialize_carried(json.loads(json.dumps(raw)))

    assert rows == [NIT_A, NIT_B]
    assert action_ids["R1-F1"] == "ACT-FIND-1"
    assert "R1-F2" not in action_ids


@pytest.mark.parametrize(
    "raw", [None, "nonsense", [None], [{"severity": "nit"}], [{"id": "R1-F1"}], [{"id": " ", "summary": "x"}]]
)
def test_malformed_carried_entries_are_skipped_never_treated_as_approved(raw):
    assert deserialize_carried(raw) == ([], {})


def test_merge_findings_puts_carried_first_and_deduplicates_by_signature():
    again = FindingRow("R2-F1", "nit", NIT_A.path, NIT_A.line, (2,), NIT_A.summary, "Again.")
    fresh = FindingRow("R2-F2", "important", "src/app.py", 3, (2,), "A new problem.", "Fix it.")

    assert merge_findings([again, fresh], [NIT_A]) == [NIT_A, fresh]


def test_undisposed_keeps_rows_without_an_applied_or_rejected_disposition():
    nit_a, nit_b = (
        partial(FindingDisposition, row.id, row.severity, row.path, row.line, row.summary) for row in (NIT_A, NIT_B)
    )

    assert undisposed([NIT_A, NIT_B], [nit_a(disposition="rejected"), nit_b(disposition="open")]) == [NIT_B]
    assert undisposed([NIT_A, NIT_B], [nit_a(disposition="applied"), nit_b(disposition="rejected")]) == []


def test_the_carried_blocker_names_each_finding():
    assert carried_blocker([]) == ""
    assert "R1-F2 (flow/calibrate_rerun.py:90)" in carried_blocker([NIT_B])


def _reviewers(objecting: bool) -> tuple[list[ReviewerResult], ConsensusVerdict]:
    clean = ParsedTrailer(ReviewerVerdict.APPROVED, ReviewCounts(), ())
    first = clean
    if objecting:
        nits = tuple(ReviewFinding("nit", row.path, row.line, row.summary) for row in (NIT_A, NIT_B))
        first = ParsedTrailer(ReviewerVerdict.CHANGES_REQUESTED, ReviewCounts(nit=2), nits)
    parsed = {1: first, 2: clean, 3: clean}
    reviewers = [ReviewerResult.completed(i, "test-agent", "test-model", f"r{i}.md", "", parsed[i]) for i in (1, 2, 3)]
    return reviewers, ConsensusVerdict.CHANGES_REQUESTED if objecting else ConsensusVerdict.APPROVED


def _dispatcher(log: list[str], objecting: bool, resolve: Callable[[list[dict]], tuple[int, dict]]):

    def fake_dispatcher(_role, _runner, _model, positional_args, **kwargs):
        result_file = Path(kwargs["result_file"])
        if "--resolve" in positional_args:
            findings = json.loads(result_file.read_text(encoding="utf-8")).get("findings", [])
            log.append("resolver:" + ",".join(f["id"] for f in findings))
            exit_code, outcome = resolve(findings)
            result_file.write_text(json.dumps(outcome), encoding="utf-8")
            return exit_code
        log.append("ensemble")
        reviewers, verdict = _reviewers(objecting)
        result_file.write_text(json.dumps(serialize_review_outcome(reviewers, verdict)), encoding="utf-8")
        return 0 if verdict is ConsensusVerdict.APPROVED else 1

    return fake_dispatcher


def _session_limit(_findings: list[dict]) -> tuple[int, dict]:
    return 1, {
        "resolver": True,
        "dispositions": [],
        "error": SESSION_LIMIT,
        "exit_code": 1,
        "output_tail": SESSION_LIMIT,
    }


def _resolved(dispositions: list[dict], head_sha: str) -> Callable[[list[dict]], tuple[int, dict]]:
    def resolve(_findings: list[dict]) -> tuple[int, dict]:
        return 0, {"resolver": True, "dispositions": dispositions, "head_sha": head_sha, "error": None}

    return resolve


def _engine_pass(ctx, monkeypatch: pytest.MonkeyPatch) -> dict:
    patches = list(_host_loop_patches())
    for p in patches:
        p.start()
    try:
        with monkeypatch.context() as mp:
            mp.setattr("sandbox_executor.flow.review.resolver.push_commit", lambda *_a, **_kw: None)
            return _run_engine_review_loop(ctx)
    finally:
        for p in reversed(patches):
            p.stop()


def _res_rows(tmp_path: Path) -> list[dict]:
    ledger = tmp_path / "holon-knowledge" / "ledger" / "executions.jsonl"
    rows = read_merged_rows(str(ledger))
    return [r for r in rows if str(r.get("action_id", "")).startswith("ACT-RES-") and r.get("review_finding_ids")]


@pytest.fixture
def halted_checkpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.delenv("HOLON_IN_SANDBOX", raising=False)
    monkeypatch.delenv("HOLON_ROLE", raising=False)
    log: list[str] = []
    ctx = _make_context(tmp_path, dispatcher=_dispatcher(log, True, _session_limit), intent_data={"slug": "rescrash"})

    res = _engine_pass(ctx, monkeypatch)

    assert log == ["ensemble", "resolver:R1-F1,R1-F2"]
    assert "session limit" in res["resolver_error"]
    assert res["consensus"]["approved"] is False
    assert _res_rows(tmp_path) == []
    assert [f["id"] for f in ctx.carried_review_findings] == ["R1-F1", "R1-F2"]
    return save_checkpoint(ctx)


def _resume(
    checkpoint: str,
    log: list[str],
    resolve: Callable[[list[dict]], tuple[int, dict]],
    monkeypatch: pytest.MonkeyPatch,
):
    ctx = load_checkpoint(checkpoint).context
    ctx.dispatcher = _dispatcher(log, False, resolve)
    return ctx, _engine_pass(ctx, monkeypatch)


def test_resume_resolves_carried_findings_before_reviewing_and_then_approves(
    tmp_path: Path, halted_checkpoint: str, monkeypatch: pytest.MonkeyPatch
):
    log: list[str] = []
    dispositions = [
        {"id": "R1-F1", "disposition": "applied"},
        {"id": "R1-F2", "disposition": "rejected", "rejection_reason": "inaccurate"},
    ]

    ctx, res = _resume(halted_checkpoint, log, _resolved(dispositions, "b" * 40), monkeypatch)

    assert log == ["resolver:R1-F1,R1-F2", "ensemble"]
    assert res["consensus"]["approved"] is True
    rows = {r["review_finding_ids"][0]: r for r in _res_rows(tmp_path)}
    assert (rows["R1-F1"]["review_disposition"], rows["R1-F2"]["review_disposition"]) == ("applied", "rejected")
    assert rows["R1-F2"]["rejection_reason"] == "inaccurate"
    assert ctx.carried_review_findings == []


def test_resume_refuses_approval_while_a_carried_finding_has_no_disposition(
    tmp_path: Path, halted_checkpoint: str, monkeypatch: pytest.MonkeyPatch
):
    log: list[str] = []
    dispositions = [{"id": "R1-F2", "disposition": "rejected", "rejection_reason": "inaccurate"}]

    _ctx, res = _resume(halted_checkpoint, log, _resolved(dispositions, "a" * 40), monkeypatch)

    # why: a finding still without an outcome goes back to the resolver until the no-convergence guard trips.
    assert log == ["resolver:R1-F1,R1-F2", *["ensemble", "resolver:R1-F1"] * 2, "ensemble"]
    assert res["ensemble_verdict"] != str(ConsensusVerdict.APPROVED)
    assert res["consensus"]["approved"] is False
    assert any("R1-F1" in blocker for blocker in res["consensus_blockers"])


def test_a_carried_finding_left_open_on_an_unchanged_head_halts_as_no_convergence(
    tmp_path: Path, halted_checkpoint: str, monkeypatch: pytest.MonkeyPatch
):
    log: list[str] = []
    dispositions = [{"id": "R1-F2", "disposition": "rejected", "rejection_reason": "inaccurate"}]

    ctx, res = _resume(halted_checkpoint, log, _resolved(dispositions, "a" * 40), monkeypatch)

    assert res["no_convergence"] is True
    assert log.count("ensemble") == 3
    assert [f["id"] for f in ctx.carried_review_findings] == ["R1-F1"]
    rows = {r["review_finding_ids"][0]: r for r in _res_rows(tmp_path) if r["review_disposition"]}
    assert (rows["R1-F1"]["review_disposition"], rows["R1-F1"]["rejection_reason"]) == ("rejected", "no-convergence")
    assert rows["R1-F2"]["rejection_reason"] == "inaccurate"


def test_resume_whose_resolver_fails_again_starts_no_review_iteration(
    tmp_path: Path, halted_checkpoint: str, monkeypatch: pytest.MonkeyPatch
):
    log: list[str] = []

    ctx, res = _resume(halted_checkpoint, log, _session_limit, monkeypatch)

    assert log == ["resolver:R1-F1,R1-F2"]
    assert res["consensus"]["approved"] is False
    assert "session limit" in res["resolver_error"]
    assert _res_rows(tmp_path) == []
    assert [f["id"] for f in ctx.carried_review_findings] == ["R1-F1", "R1-F2"]


def test_resume_with_an_unpushed_applied_fix_records_it_and_blocks_approval(
    tmp_path: Path, halted_checkpoint: str, monkeypatch: pytest.MonkeyPatch
):
    log: list[str] = []
    dispositions = [
        {"id": "R1-F1", "disposition": "applied"},
        {"id": "R1-F2", "disposition": "rejected", "rejection_reason": "inaccurate"},
    ]

    ctx, res = _resume(halted_checkpoint, log, _resolved(dispositions, ""), monkeypatch)

    # why: a finding still without an outcome goes back to the resolver on every later iteration.
    assert log[:3] == ["resolver:R1-F1,R1-F2", "ensemble", "resolver:R1-F1"]
    assert set(log[2:]) == {"ensemble", "resolver:R1-F1"}
    assert res["consensus"]["approved"] is False
    assert any(
        b.endswith("without a resolver outcome (applied with a commit or rejected with a reason): R1-F1")
        for b in res["consensus_blockers"]
    )
    # why: a fix never pushed leaves the head unchanged, so the no-convergence guard rejects the carried finding.
    assert res["no_convergence"] is True
    rows = {r["review_finding_ids"][0]: r.get("rejection_reason") for r in _res_rows(tmp_path)}
    assert rows == {"R1-F1": "no-convergence", "R1-F2": "inaccurate"}
    assert [f["id"] for f in ctx.carried_review_findings] == ["R1-F1"]


def test_a_failed_carried_pass_records_its_rejected_attempt(
    tmp_path: Path, halted_checkpoint: str, monkeypatch: pytest.MonkeyPatch
):
    def tests_failed(_findings: list[dict]) -> tuple[int, dict]:
        return 1, {
            "resolver": True,
            "dispositions": [],
            "error": "pre-push tests failed",
            "exit_code": 1,
            "failed_tests": ["tests/test_x.py::test_y"],
            "test_summary": "1 failed",
        }

    recorded = _CallSpy()
    monkeypatch.setattr("sandbox_executor.flow.review.loop_iteration._record_rejected_attempt", recorded)
    monkeypatch.setattr("sandbox_executor.flow.review.loop_resolver_step._record_rejected_attempt", recorded)
    _ctx, res = _resume(halted_checkpoint, [], tests_failed, monkeypatch)

    assert res["resolver_error"]
    assert recorded.call_count == 1


def test_a_dry_run_keeps_the_carried_findings_unchanged(
    tmp_path: Path, halted_checkpoint: str, monkeypatch: pytest.MonkeyPatch
):
    ctx = load_checkpoint(halted_checkpoint).context
    ctx.dry_run = True
    log: list[str] = []
    ctx.dispatcher = _dispatcher(log, False, _session_limit)

    res = _engine_pass(ctx, monkeypatch)

    assert "open_findings" not in res
    assert log == []
    assert [f["id"] for f in ctx.carried_review_findings] == ["R1-F1", "R1-F2"]


CI_FINDING = FindingRow("FIND-CI-001", "important", "", None, (), "CI checks failed: pytest", "Fix CI.")
GREEN_GITHUB_CI = {
    "available": True,
    "all_passed": True,
    "failed": 0,
    "pending": 0,
    "passed": 1,
    "total": 1,
    "source": "github_cli",
    "measured": True,
}
RED_GITHUB_CI = {
    "available": True,
    "all_passed": False,
    "failed": 1,
    "pending": 0,
    "passed": 0,
    "total": 1,
    "source": "github_cli",
    "measured": True,
}


def _carried_pass(tmp_path: Path, run_resolver_fn: Callable[..., object], head_sha: str = "a" * 40) -> CarriedPass:
    ctx = _make_context(tmp_path, intent_data={"slug": "ci-carried"})
    target = ReviewTarget(raw="feat/ci", head_branch="feat/ci", head_sha=head_sha)
    recorder = DispositionRecorder(
        context=ctx,
        exec_file=str(tmp_path / "executions.jsonl"),
        review_target=target.raw,
        finding_action_ids={},
        recorded_keys=set(),
        all_dispositions=[],
        effective_dry_run=True,
    )
    return CarriedPass(context=ctx, target=target, iteration=1, run_resolver_fn=run_resolver_fn, recorder=recorder)


def test_pre_pass_clears_sole_ci_finding_before_dispatch_and_removes_blocked_on(tmp_path: Path):
    calls: list[int] = []

    def fail_if_called(*_args, **_kwargs):
        calls.append(1)
        return ResolverOutcome(head_sha="a" * 40, pushed=False)

    run = _carried_pass(tmp_path, fail_if_called)
    run.context.review_state["blocked_on"] = {
        "head_sha": "a" * 40,
        "finding_ids": ["FIND-CI-001"],
        "reason": "clean tree",
    }

    pre = _run_pre_iteration_carried_pass([CI_FINDING], {}, run, _CarriedPrePassDeps(probe_ci=lambda: GREEN_GITHUB_CI))

    assert calls == []
    assert pre.outcome is None
    assert pre.carried_rows == []
    assert pre.pending_dispositions == ()
    assert pre.blocked_on is None
    assert pre.resolver_error is None
    assert pre.head_sha == "a" * 40
    assert pre.head_changed is False
    assert "blocked_on" not in run.context.review_state


def test_pre_pass_clears_sole_ci_finding_after_error_free_resolver_when_ci_is_green(tmp_path: Path):
    statuses = iter([RED_GITHUB_CI, GREEN_GITHUB_CI])
    calls: list[int] = []
    unpushed_applied = FindingDisposition(
        CI_FINDING.id, CI_FINDING.severity, CI_FINDING.path, CI_FINDING.line, CI_FINDING.summary, disposition="applied"
    )

    def resolver_returns_unpushed(*_args, **_kwargs):
        calls.append(1)
        return ResolverOutcome(dispositions=(unpushed_applied,), head_sha="a" * 40, pushed=False, error=None)

    run = _carried_pass(tmp_path, resolver_returns_unpushed)
    pre = _run_pre_iteration_carried_pass([CI_FINDING], {}, run, _CarriedPrePassDeps(probe_ci=lambda: next(statuses)))

    assert calls == [1]
    assert pre.outcome is not None
    assert pre.carried_rows == []
    assert pre.pending_dispositions == ()
    assert pre.blocked_on is None
    assert pre.resolver_error is None
    assert pre.head_sha == "a" * 40
    assert pre.head_changed is False


@pytest.mark.parametrize(
    ("carried", "ci_status"),
    [
        ([CI_FINDING], RED_GITHUB_CI),
        ([CI_FINDING], local_tests_ci_status()),
        ([NIT_A, CI_FINDING], GREEN_GITHUB_CI),
    ],
)
def test_pre_pass_does_not_auto_clear_on_non_green_ci_or_mixed_findings(
    tmp_path: Path, carried: list[FindingRow], ci_status: dict
):
    calls: list[int] = []

    def resolver_leaves_open(*_args, **_kwargs):
        calls.append(1)
        return ResolverOutcome(dispositions=(), head_sha="a" * 40, pushed=False, error=None)

    run = _carried_pass(tmp_path, resolver_leaves_open)
    pre = _run_pre_iteration_carried_pass(carried, {}, run, _CarriedPrePassDeps(probe_ci=lambda: ci_status))

    assert calls == [1]
    assert [row.id for row in pre.carried_rows] == [row.id for row in carried]
    assert pre.resolver_error is None


CARRIED = tuple(
    FindingRow(f"R1-F{number}", "important", path, 1, (1,), f"the handler in {path} is wrong", "Correct it.")
    for number, path in enumerate(REVIEWED, 1)
)


@pytest.fixture
def work(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    worktree = _branch_worktree(tmp_path, tmp_path_factory, monkeypatch)
    _merge_main_with_contradicting_test(worktree)
    return worktree


def test_a_carried_pass_adds_the_contradicting_test_and_the_review_starts_on_the_repaired_head(
    work: Path, monkeypatch: pytest.MonkeyPatch
):
    res, ctx, resolver = _run_loop(work, monkeypatch, [LEAVES_THE_TEST, REPAIRS_THE_TEST], carried=CARRIED)

    assert resolver.touch_sets() == [REVIEWED, [*REVIEWED, CONTRADICTING]]
    assert CONTRADICTING_TEST_REASON in plan_rows_on_origin(work)[-1]["scope_widening"][0]["reason"]
    assert res["resolver_error"] is None and res["open_findings"] == []
    assert sum("Starting review iteration" in line for line in ctx.logs) == 1
    assert not any("no review iteration starts" in line for line in ctx.logs)
    assert _git(work, "show", f"refs/remotes/origin/{EXEC_TARGET}:{CONTRADICTING}") == CONTRADICTING_REPAIRED.strip()
    assert "Saved fix of the stopped resolver" in resolver.prompts[1][0]
    assert "saved_resolver_fix" not in ctx.review_state
    remote_head = _git(work, "rev-parse", f"refs/remotes/origin/{EXEC_TARGET}")
    assert res["consensus"]["gates"]["diff"]["reviewed_head"] == remote_head


def test_a_carried_pass_halts_naming_the_held_test_and_its_holder(work: Path, monkeypatch: pytest.MonkeyPatch):
    holder = InFlightFlow("pull request #7 (branch other)", "other", changed_files=(CONTRADICTING,), number=7)
    monkeypatch.setattr(in_flight, "discover_in_flight_flows", lambda *_args, **_options: [holder])

    res, ctx, resolver = _run_loop(work, monkeypatch, [LEAVES_THE_TEST], carried=CARRIED)

    halted = [line for line in ctx.logs if "no review iteration starts" in line]
    assert len(halted) == 1 and len(resolver.payloads) == len(plan_rows_on_origin(work)) == 1
    for text in (halted[0], res["resolver_error"]):
        assert CONTRADICTING in text and f"it is held by {holder.label}" in text
    assert sum("Starting review iteration" in line for line in ctx.logs) == 0
    assert Path(ctx.review_state["saved_resolver_fix"]).is_file()


@pytest.mark.parametrize("second_error", [None, "tests failed again"])
def test_a_failed_carried_pass_runs_again_only_on_an_advanced_head(second_error: str | None, tmp_path: Path):
    heads: list[str] = []

    def run_resolver(target: ReviewTarget, *_args: object, **_kwargs: object) -> ResolverOutcome:
        heads.append(target.head_sha)
        return ResolverOutcome(error="tests failed" if len(heads) == 1 else second_error)

    run = _carried_pass(tmp_path, run_resolver)
    advanced = replace(run.target, head_sha="b" * 40)
    answers = iter([(advanced, ""), (None, "the test is held; tests failed again")])
    run = replace(run, advance_after_failure=lambda _outcome: next(answers))

    result = _run_pre_iteration_carried_pass([NIT_A], {}, run, _CarriedPrePassDeps())

    assert heads == ["a" * 40, "b" * 40]
    assert (result.head_sha, result.head_changed) == ("b" * 40, True)
    assert result.resolver_error == (second_error and "the test is held; tests failed again")


def test_a_failed_carried_pass_without_a_callback_halts_as_before(tmp_path: Path):
    run = _carried_pass(tmp_path, lambda *_args, **_kwargs: ResolverOutcome(error="tests failed"))

    result = _run_pre_iteration_carried_pass([NIT_A], {}, run, _CarriedPrePassDeps())

    assert (result.resolver_error, result.head_sha, result.head_changed) == ("tests failed", "a" * 40, False)
    assert result.carried_rows == [NIT_A]
    assert any("no review iteration starts: tests failed" in line for line in run.context.logs)
