from __future__ import annotations

from unittest.mock import Mock

import pytest
from sandbox_executor.cli.commands.flow import _report_review_outcome
from sandbox_executor.flow import (
    EndOfFlowSeams,
    FlowContext,
    FlowStage,
    PipelineEngine,
    StageResult,
    StageStatus,
    SyncBoundary,
    SyncRequest,
    SyncResult,
    finish_flow,
    load_checkpoint,
    sync_row,
)
from sandbox_executor.flow.end_of_flow_sync import MAX_END_OF_FLOW_REENTRIES, MAX_UNKNOWN_MERGEABILITY_PROBES
from sandbox_executor.flow.github.ci_reverify import approved_head_of
from sandbox_executor.flow.github.mergeability_policy import gh_view_verdict

_CLEAN = {"mergeable": "MERGEABLE", "merge_state_status": "CLEAN", "is_dirty": False}
_DIRTY = {"mergeable": "CONFLICTING", "merge_state_status": "DIRTY", "is_dirty": True}
_UNKNOWN = {"mergeable": "UNKNOWN", "merge_state_status": "UNKNOWN", "is_dirty": False}
_MISSING = {"mergeable": "UNKNOWN", "merge_state_status": "MISSING_REF", "is_dirty": False}
_PR_598_VIEW = {"number": 598, "state": "MERGED", "mergeable": "UNKNOWN", "mergeStateStatus": "UNKNOWN"}


class _CallRecorder:
    def __init__(self, return_value: object = None) -> None:
        self.return_value = return_value
        self.calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def __call__(self, *args: object, **kwargs: object) -> object:
        self.calls.append((args, kwargs))
        return self.return_value


def _approved_review() -> StageResult:
    return StageResult(
        stage=FlowStage.REVIEW,
        status=StageStatus.APPROVED,
        payload={"consensus": {"approved": True, "iterations": 1}, "approved": True},
    )


def _make_context(tmp_path) -> FlowContext:
    return FlowContext(
        repo_dir=str(tmp_path),
        intent_data={"slug": "eof-sync", "goal": "End-of-flow sync", "target_branch": "main"},
        execution_branch="I-1-eof/P-1/E-1/_",
        auto_calibrate=True,
    )


def test_conflicting_pr_syncs_reenters_stages_4_and_5_and_completes(tmp_path, monkeypatch):
    ctx = _make_context(tmp_path)
    cp_path = str(tmp_path / "checkpoint.json")
    verdicts = iter([_DIRTY, _CLEAN])
    requests: list[SyncRequest] = []
    review_calls = 0
    calibrate_calls = 0

    def fake_review(context: FlowContext) -> StageResult:
        nonlocal review_calls
        review_calls += 1
        return _approved_review()

    def fake_calibrate(context: FlowContext) -> StageResult:
        nonlocal calibrate_calls
        calibrate_calls += 1
        return StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SUCCESS, payload={"calibrated_head": "abc123"})

    def fake_sync(req: SyncRequest) -> SyncResult:
        requests.append(req)
        return SyncResult(
            status="merged",
            head_before="aaa",
            head_after="bbb",
            target_sha="ttt",
            code_paths=("src/app.py",),
            changed_paths=("src/app.py",),
            resolver_tier="tier1",
        )

    monkeypatch.setattr("sandbox_executor.flow.pipeline.run_review_stage", fake_review)
    monkeypatch.setattr("sandbox_executor.flow.pipeline.run_calibrate_stage", fake_calibrate)
    monkeypatch.setattr("sandbox_executor.flow.end_of_flow_sync.check_pr_mergeability", lambda *a, **k: next(verdicts))
    monkeypatch.setattr("sandbox_executor.flow.end_of_flow_sync._precheck_sync", lambda *a, **k: None)
    monkeypatch.setattr("sandbox_executor.flow.end_of_flow_sync.sync_with_target", fake_sync)
    engine = PipelineEngine(ctx, from_stage="review", checkpoint_path=cp_path)
    engine.run()

    assert review_calls == 2
    assert calibrate_calls == 2
    assert len(requests) == 1
    assert requests[0].boundary is SyncBoundary.FLOW_END
    assert requests[0].reentry_round == 1
    assert "src/app.py" in ctx.review_scope_paths
    assert ctx.stage_results["calibrate"].status == StageStatus.SUCCESS
    assert any("completed successfully" in line for line in ctx.logs)


def test_reentered_stages_publish_in_flight_checkpoints_before_running(tmp_path, monkeypatch):
    ctx = _make_context(tmp_path)
    for stage in (FlowStage.INTENT, FlowStage.PLAN, FlowStage.EXECUTE):
        ctx.stage_results[stage.value] = StageResult(stage=stage, status=StageStatus.SUCCESS)
    cp_path = str(tmp_path / "checkpoint.json")
    verdicts = iter([_DIRTY, _CLEAN])
    reentered_review: tuple = ()
    reentered_calibrate: tuple = ()
    review_calls = 0
    calibrate_calls = 0

    def fake_review(context: FlowContext) -> StageResult:
        nonlocal review_calls, reentered_review
        review_calls += 1
        if review_calls == 2:
            cp = load_checkpoint(cp_path)
            reentered_review = (
                cp.current_stage,
                cp.completed_stages,
                any(line.split("] ", 1)[-1].startswith("End-of-flow sync round 1/3") for line in context.logs),
            )
        return _approved_review()

    def fake_calibrate(context: FlowContext) -> StageResult:
        nonlocal calibrate_calls, reentered_calibrate
        calibrate_calls += 1
        if calibrate_calls == 2:
            cp = load_checkpoint(cp_path)
            reentered_calibrate = (cp.current_stage, cp.completed_stages)
        return StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SUCCESS, payload={"calibrated_head": "abc123"})

    def fake_sync(req: SyncRequest) -> SyncResult:
        return SyncResult(
            status="merged",
            head_before="aaa",
            head_after="bbb",
            target_sha="ttt",
            code_paths=("src/app.py",),
            changed_paths=("src/app.py",),
            resolver_tier="tier1",
        )

    monkeypatch.setattr("sandbox_executor.flow.pipeline.run_review_stage", fake_review)
    monkeypatch.setattr("sandbox_executor.flow.pipeline.run_calibrate_stage", fake_calibrate)
    monkeypatch.setattr("sandbox_executor.flow.end_of_flow_sync.check_pr_mergeability", lambda *a, **k: next(verdicts))
    monkeypatch.setattr("sandbox_executor.flow.end_of_flow_sync._precheck_sync", lambda *a, **k: None)
    monkeypatch.setattr("sandbox_executor.flow.end_of_flow_sync.sync_with_target", fake_sync)
    engine = PipelineEngine(ctx, from_stage="review", checkpoint_path=cp_path)
    engine.run()

    assert review_calls == 2
    assert calibrate_calls == 2
    assert reentered_review[0] == FlowStage.REVIEW
    assert reentered_review[1] == ["intent", "plan", "execute"]
    assert "review" not in reentered_review[1] and "calibrate" not in reentered_review[1]
    assert reentered_review[2] is True
    assert reentered_calibrate[0] == FlowStage.CALIBRATE
    assert reentered_calibrate[1][-1] == "review"
    assert load_checkpoint(cp_path).current_stage == FlowStage.COMPLETED


def test_conflicting_sync_blocked_never_logs_completed_successfully_and_saves_checkpoint(tmp_path, monkeypatch):
    ctx = _make_context(tmp_path)
    cp_path = str(tmp_path / "checkpoint.json")
    blocked_sync = SyncResult(
        status="blocked",
        head_before="aaa",
        head_after="aaa",
        target_sha="ttt",
        code_paths=("src/conflict.py",),
        conflicted_paths=("src/conflict.py",),
        error="resolver could not resolve conflict",
    )

    monkeypatch.setattr("sandbox_executor.flow.pipeline.run_review_stage", lambda *a, **k: _approved_review())
    monkeypatch.setattr(
        "sandbox_executor.flow.pipeline.run_calibrate_stage",
        lambda *a, **k: StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SUCCESS),
    )
    monkeypatch.setattr("sandbox_executor.flow.end_of_flow_sync.check_pr_mergeability", lambda *a, **k: _DIRTY)
    monkeypatch.setattr("sandbox_executor.flow.end_of_flow_sync._precheck_sync", lambda *a, **k: None)
    monkeypatch.setattr("sandbox_executor.flow.end_of_flow_sync.sync_with_target", lambda *a, **k: blocked_sync)
    engine = PipelineEngine(ctx, from_stage="review", checkpoint_path=cp_path)
    engine.run()

    assert not any("completed successfully" in line for line in ctx.logs)
    assert any("Pipeline blocked at end-of-flow sync" in line for line in ctx.logs)
    cal = ctx.stage_results["calibrate"]
    assert cal.status == StageStatus.FAILED
    assert cal.payload["end_of_flow_sync"]["blocked"] is True
    assert cal.payload["end_of_flow_sync"]["rounds"] == 1
    loaded = load_checkpoint(cp_path)
    assert loaded.context.stage_results["calibrate"].status == StageStatus.FAILED


def test_reentered_review_not_approved_blocks_without_completed_successfully(tmp_path, monkeypatch):
    ctx = _make_context(tmp_path)
    cp_path = str(tmp_path / "checkpoint.json")
    reviews = iter(
        [
            _approved_review(),
            StageResult(stage=FlowStage.REVIEW, status=StageStatus.HALTED_FOR_HUMAN, error="needs human review"),
        ]
    )
    merged = SyncResult(status="merged", head_before="a", head_after="b", target_sha="t")

    monkeypatch.setattr("sandbox_executor.flow.pipeline.run_review_stage", lambda _: next(reviews))
    monkeypatch.setattr(
        "sandbox_executor.flow.pipeline.run_calibrate_stage",
        lambda *a, **k: StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SUCCESS),
    )
    monkeypatch.setattr("sandbox_executor.flow.end_of_flow_sync.check_pr_mergeability", lambda *a, **k: _DIRTY)
    monkeypatch.setattr("sandbox_executor.flow.end_of_flow_sync._precheck_sync", lambda *a, **k: None)
    monkeypatch.setattr("sandbox_executor.flow.end_of_flow_sync.sync_with_target", lambda *a, **k: merged)
    engine = PipelineEngine(ctx, from_stage="review", checkpoint_path=cp_path)
    engine.run()

    assert not any("completed successfully" in line for line in ctx.logs)
    assert ctx.stage_results["calibrate"].status == StageStatus.FAILED
    assert load_checkpoint(cp_path).context.stage_results["calibrate"].status == StageStatus.FAILED


def test_reentry_cap_exhausted_blocks_after_three_rounds(tmp_path, monkeypatch):
    ctx = _make_context(tmp_path)
    cp_path = str(tmp_path / "checkpoint.json")
    rounds_seen: list[int] = []

    def fake_sync(req: SyncRequest) -> SyncResult:
        rounds_seen.append(req.reentry_round)
        return SyncResult(status="merged", head_before="a", head_after="b", target_sha="t")

    monkeypatch.setattr("sandbox_executor.flow.pipeline.run_review_stage", lambda *a, **k: _approved_review())
    monkeypatch.setattr(
        "sandbox_executor.flow.pipeline.run_calibrate_stage",
        lambda *a, **k: StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SUCCESS),
    )
    monkeypatch.setattr("sandbox_executor.flow.end_of_flow_sync.check_pr_mergeability", lambda *a, **k: _DIRTY)
    monkeypatch.setattr("sandbox_executor.flow.end_of_flow_sync._precheck_sync", lambda *a, **k: None)
    monkeypatch.setattr("sandbox_executor.flow.end_of_flow_sync.sync_with_target", fake_sync)
    engine = PipelineEngine(ctx, from_stage="review", checkpoint_path=cp_path)
    engine.run()

    assert rounds_seen == [1, 2, 3]
    assert len(rounds_seen) == MAX_END_OF_FLOW_REENTRIES
    assert not any("completed successfully" in line for line in ctx.logs)
    assert any("Pipeline blocked at end-of-flow sync" in line for line in ctx.logs)
    cal = ctx.stage_results["calibrate"]
    assert cal.status == StageStatus.FAILED
    assert cal.payload["end_of_flow_sync"]["rounds"] == MAX_END_OF_FLOW_REENTRIES
    assert load_checkpoint(cp_path).context.stage_results["calibrate"].status == StageStatus.FAILED


def test_unknown_mergeability_reprobes_and_succeeds_without_sync(tmp_path):
    ctx = _make_context(tmp_path)
    verdicts = iter([_UNKNOWN, _UNKNOWN, _CLEAN])
    sleeps: list[float] = []
    sync_called = False

    def fake_sync(_req: SyncRequest) -> SyncResult:
        nonlocal sync_called
        sync_called = True
        return SyncResult(status="unchanged", head_before="", head_after="", target_sha="")

    seams = EndOfFlowSeams(
        mergeability_probe=lambda *_: next(verdicts),
        sync_runner=fake_sync,
        sleep=sleeps.append,
    )
    res = finish_flow(ctx, lambda _: _approved_review(), lambda *_: None, seams=seams)

    assert res.clean is True
    assert res.blocked is False
    assert res.rounds == 0
    assert sync_called is False
    assert sleeps == [2, 4]


def test_persistent_unknown_mergeability_fails_closed(tmp_path):
    ctx = _make_context(tmp_path)
    probe_count = 0
    sleeps: list[float] = []
    sync_called = False

    def fake_probe(*_):
        nonlocal probe_count
        probe_count += 1
        return _UNKNOWN

    def fake_sync(_req: SyncRequest) -> SyncResult:
        nonlocal sync_called
        sync_called = True
        return SyncResult(status="unchanged", head_before="", head_after="", target_sha="")

    seams = EndOfFlowSeams(mergeability_probe=fake_probe, sync_runner=fake_sync, sleep=sleeps.append)
    res = finish_flow(ctx, lambda _: _approved_review(), lambda *_: None, seams=seams)

    assert probe_count == MAX_UNKNOWN_MERGEABILITY_PROBES
    assert sleeps == [2, 4]
    assert sync_called is False
    assert res.clean is False
    assert res.blocked is True
    assert "UNKNOWN" in res.reason
    assert f"after {MAX_UNKNOWN_MERGEABILITY_PROBES} probes" in res.reason


def _counting_probe(view: dict) -> tuple[list[dict], object]:
    probes: list[dict] = []

    def probe(*_):
        verdict, _computing = gh_view_verdict(view)
        probes.append(verdict)
        return verdict

    return probes, probe


def _finish_without_reentry(ctx: FlowContext, probe: object, sleep: object):
    forbidden_sync = Mock(
        side_effect=pytest.fail.Exception("a merged or closed PR must never run an end-of-flow sync round")
    )
    forbidden_stage = Mock(side_effect=pytest.fail.Exception("a merged or closed PR must never re-enter a stage"))
    seams = EndOfFlowSeams(mergeability_probe=probe, sync_runner=forbidden_sync, sleep=sleep)
    return finish_flow(ctx, forbidden_stage, forbidden_stage, seams=seams)


def test_merged_pr_finishes_clean_after_one_probe_without_sync(tmp_path):
    ctx = _make_context(tmp_path)
    probes, probe = _counting_probe(_PR_598_VIEW)
    sleeps: list[float] = []

    res = _finish_without_reentry(ctx, probe, sleeps.append)

    assert (res.clean, res.merged, res.blocked) == (True, True, False)
    assert res.reason == "PR already merged"
    assert (res.mergeable, res.merge_state_status) == ("UNKNOWN", "UNKNOWN")
    assert len(probes) == 1
    assert sleeps == []


def test_closed_unmerged_pr_stays_blocked_after_three_probes(tmp_path):
    ctx = _make_context(tmp_path)
    probes, probe = _counting_probe({**_PR_598_VIEW, "state": "CLOSED"})

    res = _finish_without_reentry(ctx, probe, lambda _: None)

    assert len(probes) == MAX_UNKNOWN_MERGEABILITY_PROBES
    assert (res.clean, res.merged, res.blocked) == (False, False, True)
    assert res.reason == "PR mergeability unresolved (UNKNOWN/UNKNOWN) after 3 probes"


def test_missing_ref_fails_closed_immediately_without_reprobe(tmp_path):
    ctx = _make_context(tmp_path)
    probe_count = 0
    sleeps: list[float] = []

    def fake_probe(*_):
        nonlocal probe_count
        probe_count += 1
        return _MISSING

    seams = EndOfFlowSeams(mergeability_probe=fake_probe, sleep=sleeps.append)
    res = finish_flow(ctx, lambda _: _approved_review(), lambda *_: None, seams=seams)

    assert probe_count == 1
    assert sleeps == []
    assert res.clean is False
    assert res.blocked is True
    assert res.merge_state_status == "MISSING_REF"
    assert "probes" not in res.reason


def test_sync_row_records_reentry_round_for_flow_end_only(tmp_path):
    result = SyncResult(status="merged", head_before="aaa", head_after="bbb", target_sha="ttt")
    for round_num in (1, 2, 3):
        req = SyncRequest(
            worktree=str(tmp_path),
            branch="I-1/P-1/E-1/_",
            target_branch="main",
            stage="calibrate",
            boundary=SyncBoundary.FLOW_END,
            ledger_path=str(tmp_path / "executions.jsonl"),
            execution_id="E-1",
            reentry_round=round_num,
        )
        row = sync_row(req, result, "")
        assert row["boundary"] == "flow_end"
        assert row["reentry_round"] == round_num

    non_end_req = SyncRequest(
        worktree=str(tmp_path),
        branch="I-1/P-1/E-1/_",
        target_branch="main",
        stage="execute",
        boundary=SyncBoundary.STAGE_END,
        ledger_path=str(tmp_path / "executions.jsonl"),
        execution_id="E-1",
    )
    assert "reentry_round" not in sync_row(non_end_req, result, "")


def test_resumed_calibrate_stage_also_runs_finish_flow(tmp_path, monkeypatch):
    ctx = _make_context(tmp_path)
    ctx.stage_results["execute"] = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS)
    review_of_approved_commit = _approved_review()
    review_of_approved_commit.payload["consensus"]["target_commit"] = "a" * 40
    ctx.stage_results["review"] = review_of_approved_commit
    cp_path = str(tmp_path / "checkpoint.json")
    blocked_sync = SyncResult(status="blocked", head_before="a", head_after="a", target_sha="t", error="conflict")

    monkeypatch.setattr(
        "sandbox_executor.flow.pipeline.run_calibrate_stage",
        lambda *a, **k: StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SUCCESS),
    )
    monkeypatch.setattr("sandbox_executor.flow.end_of_flow_sync.check_pr_mergeability", lambda *a, **k: _DIRTY)
    monkeypatch.setattr("sandbox_executor.flow.end_of_flow_sync._precheck_sync", lambda *a, **k: None)
    monkeypatch.setattr("sandbox_executor.flow.end_of_flow_sync.sync_with_target", lambda *a, **k: blocked_sync)
    engine = PipelineEngine(ctx, from_stage="calibrate", checkpoint_path=cp_path)
    engine.run()

    assert not any("completed successfully" in line for line in ctx.logs)
    assert ctx.stage_results["calibrate"].status == StageStatus.FAILED
    assert ctx.stage_results["calibrate"].payload["end_of_flow_sync"]["blocked"] is True


def test_cli_report_review_outcome_suppresses_approved_banner_on_failure(capsys):
    approved = _approved_review()
    _report_review_outcome(approved, has_failure=True)
    assert capsys.readouterr().out == ""

    _report_review_outcome(approved, has_failure=False)
    assert "[REVIEW APPROVED]" in capsys.readouterr().out


def test_reentry_resets_exhausted_review_budget_and_carried_findings(tmp_path):
    ctx = _make_context(tmp_path)
    ctx.review_iterations_done = ctx.max_review_iterations
    ctx.carried_review_findings = [{"id": "F-1", "summary": "stale finding"}]
    verdicts = iter([_DIRTY, _CLEAN])
    observed: list[tuple[int, list]] = []

    def fake_run_stage(stage: FlowStage) -> StageResult:
        if stage is FlowStage.REVIEW:
            observed.append((ctx.review_iterations_done, list(ctx.carried_review_findings)))
            return _approved_review()
        return StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SUCCESS)

    seams = EndOfFlowSeams(
        mergeability_probe=lambda *_: next(verdicts),
        sync_runner=lambda _: SyncResult(status="merged", head_before="a", head_after="b", target_sha="t"),
    )
    res = finish_flow(ctx, fake_run_stage, lambda *_: None, seams=seams)

    assert res.clean is True
    assert observed == [(0, [])]


def test_flow_end_sync_fails_closed_for_protected_or_unresolvable_branch(tmp_path):
    for branch, can_sync, resolved, expected_err in [
        ("main", True, "refs/heads/main", "protected branch"),
        ("I-1/P-1/E-1/_", False, "refs/heads/I-1/P-1/E-1/_", "fetching 'main'"),
        ("I-1/P-1/E-1/_", True, None, "could not be resolved"),
    ]:
        ctx = _make_context(tmp_path)
        ctx.execution_branch = branch
        checkout_recorder = _CallRecorder()
        sync_recorder = _CallRecorder()
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(
                "sandbox_executor.flow.end_of_flow_sync._hooks._rev_sha",
                _CallRecorder(return_value="a" * 40 if can_sync else ""),
            )
            mp.setattr(
                "sandbox_executor.flow.end_of_flow_sync._resolve_branch_ref", _CallRecorder(return_value=resolved)
            )
            mp.setattr("sandbox_executor.flow.end_of_flow_sync._hooks._checkout_active_branch", checkout_recorder)
            mp.setattr("sandbox_executor.flow.end_of_flow_sync.sync_with_target", sync_recorder)
            seams = EndOfFlowSeams(mergeability_probe=lambda *_: _DIRTY)
            res = finish_flow(ctx, lambda _: _approved_review(), lambda *_: None, seams=seams)

        assert res.blocked is True
        assert expected_err in res.reason
        assert checkout_recorder.calls == []
        assert sync_recorder.calls == []


def test_probe_mergeability_forwards_review_proxy_env(tmp_path, monkeypatch):
    ctx = _make_context(tmp_path)
    expected_proxy = {"HTTP_PROXY": "http://127.0.0.1:8888"}
    probe_recorder = _CallRecorder(return_value=_CLEAN)
    monkeypatch.setattr("sandbox_executor.flow.end_of_flow_sync.review_proxy_env", lambda *a, **k: expected_proxy)
    monkeypatch.setattr("sandbox_executor.flow.end_of_flow_sync.check_pr_mergeability", probe_recorder)
    res = finish_flow(ctx, lambda _: _approved_review(), lambda *_: None)

    assert res.clean is True
    assert probe_recorder.calls == [
        ((ctx.target_worktree, str(ctx.execution_branch), "main"), {"proxy_env": expected_proxy})
    ]


def _recording_stage_driver(tmp_path, results_by_stage):
    ctx = _make_context(tmp_path)
    observed_keys: dict[str, list[set[str]]] = {}

    def run_stage(stage: FlowStage) -> StageResult:
        observed_keys.setdefault(stage.value, []).append(set(ctx.stage_results))
        return results_by_stage[stage.value](ctx)

    def record(stage: FlowStage, result: StageResult) -> None:
        ctx.stage_results[stage.value] = result

    return ctx, run_stage, record, observed_keys


def _finish_after_merged_syncs(ctx, run_stage, record, *verdicts):
    remaining = iter(verdicts)
    seams = EndOfFlowSeams(
        mergeability_probe=lambda *_: next(remaining),
        sync_runner=lambda _: SyncResult(status="merged", head_before="a", head_after="b", target_sha="t"),
    )
    return finish_flow(ctx, run_stage, record, seams=seams)


def test_reentry_starts_stage_4_without_stale_stage_results(tmp_path):
    earlier_review = _approved_review()
    earlier_calibrate = StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SUCCESS)
    results = {
        FlowStage.REVIEW.value: lambda _: _approved_review(),
        FlowStage.CALIBRATE.value: lambda _: StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SUCCESS),
    }
    ctx, run_stage, record, observed_keys = _recording_stage_driver(tmp_path, results)
    ctx.stage_results["review"] = earlier_review
    ctx.stage_results["calibrate"] = earlier_calibrate

    res = _finish_after_merged_syncs(ctx, run_stage, record, _DIRTY, _CLEAN)

    assert res.clean is True
    assert list(observed_keys) == ["review", "calibrate"]
    assert observed_keys["review"] == [set()]
    assert observed_keys["calibrate"] == [{"review"}]
    assert ctx.stage_results["review"] is not earlier_review
    assert ctx.stage_results["calibrate"] is not earlier_calibrate


def test_reentry_calibrate_reads_the_new_approved_head(tmp_path):
    earlier_review = _approved_review()
    earlier_review.payload["consensus"]["target_commit"] = "old-head"
    new_review = StageResult(
        stage=FlowStage.REVIEW,
        status=StageStatus.APPROVED,
        payload={"consensus": {"approved": True, "target_commit": "new-head"}, "approved": True},
    )
    heads_seen: list[str | None] = []

    def fake_calibrate(context: FlowContext) -> StageResult:
        heads_seen.append(approved_head_of(context))
        return StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SUCCESS)

    results = {FlowStage.REVIEW.value: lambda _: new_review, FlowStage.CALIBRATE.value: fake_calibrate}
    ctx, run_stage, record, _ = _recording_stage_driver(tmp_path, results)
    ctx.stage_results["review"] = earlier_review

    res = _finish_after_merged_syncs(ctx, run_stage, record, _DIRTY, _CLEAN)

    assert res.clean is True
    assert heads_seen == ["new-head"]


def test_reentry_with_unapproved_review_keeps_the_earlier_calibrate_result(tmp_path):
    earlier_calibrate = StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SUCCESS)
    failed_review = StageResult(stage=FlowStage.REVIEW, status=StageStatus.FAILED, error="re-entered review broke")
    results = {FlowStage.REVIEW.value: lambda _: failed_review}
    ctx, run_stage, record, observed_keys = _recording_stage_driver(tmp_path, results)
    ctx.stage_results["review"] = _approved_review()
    ctx.stage_results["calibrate"] = earlier_calibrate

    res = _finish_after_merged_syncs(ctx, run_stage, record, _DIRTY)

    assert res.blocked is True
    assert list(observed_keys) == ["review"]
    assert ctx.stage_results["review"] is failed_review
    assert ctx.stage_results["calibrate"] is earlier_calibrate


def test_reentry_with_calibration_skipped_keeps_the_earlier_calibrate_result(tmp_path):
    earlier_calibrate = StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SUCCESS)
    results = {FlowStage.REVIEW.value: lambda _: _approved_review()}
    ctx, run_stage, record, observed_keys = _recording_stage_driver(tmp_path, results)
    ctx.stage_results["review"] = _approved_review()
    ctx.stage_results["calibrate"] = earlier_calibrate
    ctx.skip_calibrate = True

    res = _finish_after_merged_syncs(ctx, run_stage, record, _DIRTY, _CLEAN)

    assert res.clean is True
    assert list(observed_keys) == ["review"]
    assert ctx.stage_results["calibrate"] is earlier_calibrate
