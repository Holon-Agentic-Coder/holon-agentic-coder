from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor.calibration import parse_evaluated_commit_sha
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus, run_review_loop
from sandbox_executor.flow import pipeline as pipeline_module
from sandbox_executor.flow.calibrate_rerun import (
    HeadMoveCheck,
    post_stale_signal,
    report_staleness,
    rerun_calibration,
    review_calibration_freshness,
)
from sandbox_executor.flow.calibrate_stale_warning import (
    STALE_MARKER,
    SUPERSEDED_MARKER_PREFIX,
    StaleRange,
    WarningSeams,
    resolve_stale,
    stale_body,
)
from sandbox_executor.flow.pipeline import PipelineEngine
from sandbox_executor.flow.review import loop_finalize
from sandbox_executor.flow.stages import calibrate as calibrate_stage
from sandbox_executor.flow.stages.calibrate import _supersede_stale_warning, run_calibrate_stage

from tests.calibrate_scenarios import CAL_REPORT_REL, FakeThread
from tests.test_calibrate_rerun import (
    approve_pr,
    calibrated,
    calibrated_flow,
    calibrated_moved,
    calibrated_moved_template,
    calibrated_outran,
    calibrated_outran_template,
    calibrated_repos_template,
    calibrated_rerun,
    calibrated_rerun_template,
    move_head,
    pr258_repos,
    pr258_repos_template,
    push_bookkeeping,
    realistic_calibrate,
    recording_seams,
    recording_thread,
    refreshed_notes,
    stage5_resolve_stale,
    stage_runner,
    stale_warnings,
    standalone_context,
)
from tests.test_calibrate_sync import EXEC, git

MOVE_REASON = "non-calibration commits landed"

__all__ = [
    "calibrated",
    "calibrated_moved",
    "calibrated_moved_template",
    "calibrated_outran",
    "calibrated_outran_template",
    "calibrated_repos_template",
    "calibrated_rerun",
    "calibrated_rerun_template",
    "pr258_repos",
    "pr258_repos_template",
]


def test_the_stale_signal_is_superseded_by_the_rerun_and_no_second_comment_is_posted(
    calibrated_moved: SimpleNamespace,
) -> None:
    # why: Stage 5 here cannot reach the thread (its own edit goes nowhere), so the trigger's explicit number supersedes
    ctx, result, _, run = calibrated_flow(calibrated_moved)
    approve_pr(ctx)
    thread = FakeThread(stale_body(StaleRange("a" * 40, "b" * 40, "an earlier flow")))
    seams = thread.seams
    refreshed = rerun_calibration(ctx, result, run, seams=seams)
    assert refreshed.status == StageStatus.SUCCESS
    assert refreshed.payload["stale_warning"] == {"posted": False, "edited": 0, "reason": "no open stale warning"}
    assert thread.posted == []
    (warning,) = (record.body for record in thread.records)
    assert "superseded" in warning and "Calibration report is stale" not in warning
    assert f"{SUPERSEDED_MARKER_PREFIX}{refreshed.payload['calibrated_head']} -->" in warning
    assert rerun_calibration(ctx, refreshed, run, seams=seams) is refreshed
    assert (len(thread.posted), len(thread.edits)) == (0, 1)


def test_stage5_supersedes_the_warning_right_after_the_push_and_before_the_final_head_ci_check(
    calibrated_moved: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    thread = FakeThread()
    ctx, _, _, _ = calibrated_flow(calibrated_moved, thread)
    approve_pr(ctx)
    new_head = calibrated_moved.new_head
    post_stale_signal(ctx, report_staleness(ctx), thread.seams, pr_number="7")
    assert len(stale_warnings(thread.stale_bodies())) == 1
    seen_at_ci_check: list[str] = []

    def final_head_ci(context: FlowContext, repo_dir: str, branch: str) -> dict[str, str]:
        del context, repo_dir, branch
        (warning,) = thread.stale_bodies()
        seen_at_ci_check.append(warning)
        assert "Stale calibration warning superseded" in warning and "Calibration report is stale" not in warning
        assert f"{SUPERSEDED_MARKER_PREFIX}{new_head} -->" in warning and f"`{new_head[:7]}`" in warning
        assert parse_evaluated_commit_sha(git(calibrated_moved.origin, "show", f"{EXEC}:{CAL_REPORT_REL}")) == new_head
        return {"state": "success"}

    monkeypatch.setattr(calibrate_stage, "_stage5_conflict_gate", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(calibrate_stage, "sync_before_calibration", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(calibrate_stage, "run_calibrate", realistic_calibrate)
    monkeypatch.setattr(calibrate_stage, "resolve_stale", stage5_resolve_stale(thread))
    monkeypatch.setattr(calibrate_stage, "check_final_head_ci", final_head_ci)
    result = run_calibrate_stage(ctx)

    assert (result.status, len(seen_at_ci_check)) == (StageStatus.SUCCESS, 1)
    assert result.payload["stale_warning"] == {"posted": False, "edited": 1, "reason": "superseded"}
    assert (len(thread.records), len(thread.posted), len(thread.edits)) == (1, 1, 1)
    assert thread.records[0].body == seen_at_ci_check[0]


def test_a_failed_publish_leaves_the_warning_open_and_records_no_supersession(
    calibrated_moved: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    thread = FakeThread()
    ctx, _, _, _ = calibrated_flow(calibrated_moved, thread)
    approve_pr(ctx)
    post_stale_signal(ctx, report_staleness(ctx), thread.seams, pr_number="7")
    hook_calls: list[tuple[object, ...]] = []
    ci_calls: list[tuple[object, ...]] = []
    real_resolve = stage5_resolve_stale(thread)

    def record_resolve(*args: object, **kwargs: object) -> object:
        hook_calls.append(args)
        return real_resolve(*args, **kwargs)

    def record_ci(*args: object, **kwargs: object) -> dict[str, str]:
        del kwargs
        ci_calls.append(args)
        return {"state": "success"}

    monkeypatch.setattr(calibrate_stage, "_stage5_conflict_gate", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(calibrate_stage, "sync_before_calibration", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(calibrate_stage, "run_calibrate", realistic_calibrate)
    monkeypatch.setattr(calibrate_stage, "publish_calibration", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(calibrate_stage, "resolve_stale", record_resolve)
    monkeypatch.setattr(calibrate_stage, "check_final_head_ci", record_ci)
    result = run_calibrate_stage(ctx)

    assert (result.payload["stale_warning"], result.payload["calibrated_head"]) == (None, None)
    assert hook_calls == []
    assert ci_calls == []
    (warning,) = thread.stale_bodies()
    assert "Calibration report is stale" in warning and thread.edits == []


def test_a_rerun_adds_the_refreshed_note_only_when_no_warning_was_superseded(calibrated_rerun: SimpleNamespace) -> None:
    ctx, first, calls, thread = (
        calibrated_rerun.ctx,
        calibrated_rerun.refreshed,
        calibrated_rerun.calls,
        calibrated_rerun.thread,
    )
    run = stage_runner(calls, thread)
    assert first.payload["stale_warning"]["edited"] == 0
    (note,) = thread.posted
    assert "Calibration refreshed" in note and calibrated_rerun.new_head[:7] in note

    second_head = move_head(calibrated_rerun, "second-fix.txt")
    approve_pr(ctx)
    post_stale_signal(ctx, report_staleness(ctx), thread.seams, pr_number="7")
    second = rerun_calibration(ctx, first, run, seams=thread.seams)
    assert (len(calls), second.payload["calibrated_head"]) == (3, second_head)
    assert second.payload["stale_warning"] == {"posted": False, "edited": 1, "reason": "superseded"}
    (warning,) = thread.stale_bodies()
    assert f"{SUPERSEDED_MARKER_PREFIX}{second_head} -->" in warning
    assert refreshed_notes(thread.posted) == [note]
    assert len(thread.records) == 2


@pytest.mark.parametrize(
    ("review_payload", "pr_number"),
    [
        ({"consensus": {"approved": True, "pr_number": 7}, "pr": {"pr_number": 9}}, "7"),
        ({"consensus": {"approved": False}, "pr": {"pr_number": 9}}, "9"),
        ({"consensus": "approved", "pr": ["9"]}, None),
        (None, None),
    ],
)
def test_stage5_supersedes_on_the_reviewed_pull_request_approved_or_not(
    tmp_path: Path,
    review_payload: dict | None,
    pr_number: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = FlowContext(target_worktree=str(tmp_path), execution_branch=EXEC, agent="a", model="m")
    if review_payload is not None:
        ctx.stage_results["review"] = StageResult(
            stage=FlowStage.REVIEW, status=StageStatus.HALTED_FOR_HUMAN, payload=review_payload
        )
    record = {"posted": False, "edited": 0, "reason": "no open stale warning"}
    hook_calls: list[tuple[object, ...]] = []

    def record_resolve(*args: object) -> dict[str, object]:
        hook_calls.append(args)
        return record

    monkeypatch.setattr(calibrate_stage, "resolve_stale", record_resolve)
    assert _supersede_stale_warning(ctx, "c" * 40) is record
    assert hook_calls == [(ctx, pr_number, "c" * 40)]


def test_a_successful_rerun_on_a_code_push_posts_no_stale_warning(calibrated_rerun: SimpleNamespace) -> None:
    thread = calibrated_rerun.thread
    assert (len(calibrated_rerun.calls), calibrated_rerun.refreshed.status) == (2, StageStatus.SUCCESS)
    assert thread.stale_bodies() == [] and thread.edits == []
    (note,) = thread.posted
    assert "Calibration refreshed" in note and calibrated_rerun.new_head[:7] in note


def test_a_still_stale_head_never_duplicates_the_stale_comment(calibrated_outran: SimpleNamespace) -> None:
    ctx, result, thread = calibrated_outran.ctx, calibrated_outran.result, calibrated_outran.thread
    assert calibrated_outran.posted_at_attempt == [0, 0]
    (warning,) = thread.stale_bodies()
    assert "Calibration report is stale" in warning and calibrated_outran.new_head[:7] in warning
    rerun_calibration(ctx, result, lambda context: result, seams=thread.seams)
    assert (len(thread.posted), len(thread.edits)) == (1, 0)


def test_a_failed_stage5_result_with_a_stale_old_report_posts_the_warning_once(
    calibrated_moved: SimpleNamespace,
) -> None:
    ctx, _, calls, run = calibrated_flow(calibrated_moved)
    approve_pr(ctx)
    seams, thread = recording_thread()
    new_head = calibrated_moved.new_head
    failed = StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.FAILED, error="calibrate blew up")
    assert rerun_calibration(ctx, failed, run, seams=seams) is failed
    assert rerun_calibration(ctx, failed, run, seams=seams) is failed
    assert len(calls) == 1
    (warning,) = thread.stale_bodies()
    assert "Calibration report is stale" in warning and new_head[:7] in warning
    assert (len(thread.posted), len(thread.edits)) == (1, 0)


def test_a_failed_stage5_result_with_a_current_report_or_a_dry_run_posts_nothing(
    calibrated: SimpleNamespace, calibrated_moved: SimpleNamespace
) -> None:
    ctx, _, calls, run = calibrated_flow(calibrated)
    approve_pr(ctx)
    seams, thread = recording_thread()
    failed = StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.FAILED, error="calibrate blew up")
    assert rerun_calibration(ctx, failed, run, seams=seams) is failed
    moved_ctx, _, moved_calls, moved_run = calibrated_flow(calibrated_moved)
    approve_pr(moved_ctx)
    moved_ctx.dry_run = True
    assert rerun_calibration(moved_ctx, failed, moved_run, seams=seams) is failed
    assert (thread.posted, thread.edits, len(calls), len(moved_calls)) == ([], [], 1, 1)


def test_a_stale_warning_followed_by_a_fresh_calibration_is_superseded_naming_the_evaluated_sha(
    tmp_path: Path,
) -> None:
    ctx, thread = FlowContext(target_worktree=str(tmp_path), execution_branch=EXEC, agent="a", model="m"), FakeThread()
    post_stale_signal(ctx, HeadMoveCheck(True, "a" * 40, "b" * 40, MOVE_REASON), thread.seams, pr_number="7")
    fresh = "c" * 40

    seams = WarningSeams(comments=thread.comments, poster=thread.poster, editor=thread.editor)
    resolved = resolve_stale(ctx, "7", fresh, seams)

    assert resolved == {"posted": False, "edited": 1, "reason": "superseded"}
    (warning,) = thread.stale_bodies()
    assert "superseded by the fresh calibration report" in warning and f"`{fresh[:7]}`" in warning
    assert STALE_MARKER in warning and f"{SUPERSEDED_MARKER_PREFIX}{fresh} -->" in warning
    assert "do not merge" not in warning
    assert resolve_stale(ctx, "7", fresh, seams)["edited"] == 0
    assert (len(thread.posted), len(thread.edits)) == (1, 1)


def test_a_stale_warning_followed_by_more_commits_leaves_exactly_one_updated_warning(tmp_path: Path) -> None:
    ctx, thread = FlowContext(target_worktree=str(tmp_path), execution_branch=EXEC, agent="a", model="m"), FakeThread()
    first = post_stale_signal(ctx, HeadMoveCheck(True, "a" * 40, "b" * 40, MOVE_REASON), thread.seams, pr_number="7")
    second = post_stale_signal(ctx, HeadMoveCheck(True, "a" * 40, "d" * 40, MOVE_REASON), thread.seams, pr_number="7")
    third = post_stale_signal(ctx, HeadMoveCheck(True, "a" * 40, "d" * 40, MOVE_REASON), thread.seams, pr_number="7")

    assert (first["posted"], second["edited"], third["edited"]) == (True, 1, 0)
    (warning,) = thread.stale_bodies()
    assert "`ddddddd`" in warning and "`bbbbbbb`" not in warning
    assert "The flow reruns Stage 5 for this head on its next run" in warning
    assert (len(thread.posted), len(thread.edits)) == (1, 1)


def test_a_legacy_per_pair_warning_is_edited_in_place_not_duplicated(tmp_path: Path) -> None:
    legacy = f"## ⚠️ Calibration report is stale\n\nold\n\n<!-- holon-calibration-stale:{'a' * 40}:{'b' * 40} -->"
    ctx, thread = (
        FlowContext(target_worktree=str(tmp_path), execution_branch=EXEC, agent="a", model="m"),
        FakeThread("unrelated review comment", legacy),
    )

    signal = post_stale_signal(ctx, HeadMoveCheck(True, "a" * 40, "e" * 40, MOVE_REASON), thread.seams, pr_number="7")

    assert (signal["posted"], signal["edited"]) == (False, 1)
    assert thread.posted == []
    assert [record.id for record in thread.records if STALE_MARKER in record.body] == ["IC_1"]
    assert thread.records[0].body == "unrelated review comment"


def test_a_current_report_posts_no_warning(calibrated: SimpleNamespace) -> None:
    ctx, result, calls, run = calibrated_flow(calibrated)
    approve_pr(ctx)
    seams, thread = recording_thread()
    assert rerun_calibration(ctx, result, run, seams=seams) is result
    assert review_calibration_freshness(ctx, "7", run_stage=run, seams=seams) is None
    assert (thread.posted, thread.edits, len(calls)) == ([], [], 1)


def test_a_current_report_supersedes_a_leftover_warning(calibrated: SimpleNamespace) -> None:
    ctx, _, _, run = calibrated_flow(calibrated)
    thread = FakeThread(stale_body(StaleRange("a" * 40, "b" * 40, "an earlier flow")))
    evaluated = report_staleness(ctx).evaluated_sha

    assert review_calibration_freshness(ctx, "7", run_stage=run, seams=thread.seams) is None

    (warning,) = thread.stale_bodies()
    assert f"{SUPERSEDED_MARKER_PREFIX}{evaluated} -->" in warning
    assert thread.posted == []


@pytest.mark.parametrize("trigger_site", ["review gate", "pipeline rerun"])
def test_a_leftover_warning_on_a_covered_pr258_shaped_head_is_superseded_and_nothing_is_posted(
    pr258_repos: SimpleNamespace, trigger_site: str
) -> None:
    history = pr258_repos.history
    ctx = standalone_context(pr258_repos)
    thread = FakeThread(stale_body(StaleRange(history.evaluated, history.merge, "an earlier flow")))
    if trigger_site == "review gate":
        assert review_calibration_freshness(ctx, "7", seams=thread.seams) is None
    else:
        calibrated_result = StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SUCCESS)
        calls: list[str] = []
        assert (
            rerun_calibration(ctx, calibrated_result, stage_runner(calls), thread.seams, pr_number="7")
            is calibrated_result
        )
        assert calls == []
    (warning,) = thread.stale_bodies()
    assert "Stale calibration warning superseded" in warning
    assert f"{SUPERSEDED_MARKER_PREFIX}{history.evaluated} -->" in warning
    assert (thread.posted, len(thread.edits)) == ([], 1)


def test_a_standalone_gate_on_a_code_push_warns_once_and_a_second_pass_does_not_post_again(
    calibrated_moved: SimpleNamespace,
) -> None:
    calibrated_flow(calibrated_moved)
    standalone = standalone_context(calibrated_moved)
    seams, thread = recording_thread()
    new_head = calibrated_moved.new_head
    first = review_calibration_freshness(standalone, "7", seams=seams)
    second = review_calibration_freshness(standalone, "7", seams=seams)
    assert (first["moved"], first["signal"]["posted"], first["rerun"]) == (True, True, False)
    assert "1 commit(s) after the evaluated commit changed the pull request's own change" in first["reason"]
    assert second["signal"] == {"posted": False, "edited": 0, "reason": "already current"}
    (warning,) = thread.stale_bodies()
    assert "Calibration report is stale" in warning and new_head[:7] in warning
    assert (len(thread.posted), len(thread.edits)) == (1, 0)


def test_the_gate_with_skip_calibrate_and_an_unfinished_stage5_result_still_warns(
    calibrated_moved: SimpleNamespace,
) -> None:
    calibrated_flow(calibrated_moved)
    ctx = standalone_context(calibrated_moved)
    # why: no Stage 5 may replace the report in this run
    ctx.skip_calibrate = True
    ctx.stage_results["calibrate"] = StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SKIPPED)
    seams, thread = recording_thread()
    record = review_calibration_freshness(ctx, "7", seams=seams)
    assert (record["signal"]["posted"], record["rerun"], len(stale_warnings(thread.posted))) == (True, False, 1)


def test_the_gate_on_a_pr258_shaped_head_posts_nothing(pr258_repos: SimpleNamespace) -> None:
    seams, thread = recording_thread()
    assert review_calibration_freshness(standalone_context(pr258_repos), "7", seams=seams) is None
    assert (thread.posted, thread.edits) == ([], [])


def test_the_gate_after_review_ledger_row_and_calibration_commits_posts_nothing(calibrated: SimpleNamespace) -> None:
    ctx, result, calls, run = calibrated_flow(calibrated)
    approve_pr(ctx)
    seams, thread = recording_thread()
    head = push_bookkeeping(calibrated)
    assert report_staleness(ctx).current_head == head
    assert review_calibration_freshness(ctx, "7", run_stage=run, seams=seams) is None
    assert review_calibration_freshness(standalone_context(calibrated), "7", seams=seams) is None
    assert rerun_calibration(ctx, result, run, seams=seams) is result
    assert (thread.posted, thread.edits, len(calls)) == ([], [], 1)


def test_the_gate_defers_to_the_stage5_still_ahead_in_this_run_and_posts_nothing(
    calibrated_moved: SimpleNamespace,
) -> None:
    _, _, calls, run = calibrated_flow(calibrated_moved)
    ctx = standalone_context(calibrated_moved)
    ctx.stage_results["calibrate"] = StageResult(
        stage=FlowStage.CALIBRATE, status=StageStatus.SKIPPED, payload={"review_restart": True}
    )
    seams, thread = recording_thread()
    record = review_calibration_freshness(ctx, "7", run_stage=run, seams=seams)
    assert (record["moved"], record["rerun"]) == (True, False)
    assert record["signal"] == {"posted": False, "edited": 0, "reason": "deferred to Stage 5 of this run"}
    assert (thread.posted, thread.edits, len(calls)) == ([], [], 1)


def test_posting_gate_reports_calibration_freshness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_review_loop import _green_loop_patches, _loop_ctx

    sentinel = {"moved": True, "rerun": False}
    gate_calls: list[tuple[object, ...]] = []

    def fake_gate(*args: object, **kwargs: object) -> dict[str, bool]:
        del kwargs
        gate_calls.append(args)
        return sentinel

    stack, _, _ = _green_loop_patches()
    monkeypatch.setattr(loop_finalize, "review_calibration_freshness", fake_gate)
    with stack:
        res = run_review_loop(_loop_ctx(tmp_path, dry_run=True), target="feature/x", dry_run=True, max_iterations=1)

    assert len(gate_calls) == 1
    assert gate_calls[0][1] is None
    assert res["calibration_freshness"] is sentinel


def test_the_pipeline_passes_the_stage5_result_through_the_rerun_trigger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = FlowContext(target_worktree=str(tmp_path), execution_branch=EXEC, agent="a", model="m")
    stage_result = StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SUCCESS)
    refreshed = StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SUCCESS, payload={"refreshed": True})
    engine = PipelineEngine(ctx, from_stage="calibrate")
    trigger_calls: list[tuple[object, ...]] = []

    def fake_trigger(*args: object, **kwargs: object) -> StageResult:
        del kwargs
        trigger_calls.append(args)
        return refreshed

    monkeypatch.setattr(engine, "execute_stage", lambda *_args, **_kwargs: stage_result)
    monkeypatch.setattr(pipeline_module, "rerun_calibration", fake_trigger)
    monkeypatch.setattr(pipeline_module, "pre_run_guard_error", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(engine, "save_checkpoint", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pipeline_module, "validate_stage_ledger", lambda *_args, **_kwargs: None)
    engine.run()

    assert len(trigger_calls) == 1
    assert trigger_calls[0][1] is stage_result
    assert ctx.stage_results["calibrate"] is refreshed


def test_marked_comment_never_raises_on_a_malformed_review_payload(tmp_path: Path) -> None:
    ctx = FlowContext(target_worktree=str(tmp_path), execution_branch=EXEC, agent="a", model="m")
    # why: a non-dict consensus makes approval_pr_number raise AttributeError
    ctx.stage_results["review"] = StageResult(
        stage=FlowStage.REVIEW, status=StageStatus.HALTED_FOR_HUMAN, payload={"consensus": "approved"}
    )
    seams, posted = recording_seams()

    signal = post_stale_signal(ctx, HeadMoveCheck(True, "a" * 40, "b" * 40, "moved"), seams, pr_number=None)

    assert signal == {"posted": False, "edited": 0, "reason": "comment posting failed"}
    assert posted == []
