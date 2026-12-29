from __future__ import annotations

import contextlib
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor.flow import FlowContext, git_refs
from sandbox_executor.flow.calibrate_rebuild import CalibrationSyncError
from sandbox_executor.flow.calibrate_sync import prepare_calibrated_branch, publish_calibration, sync_execution_ref
from sandbox_executor.flow.context import FlowStage, StageResult, StageStatus
from sandbox_executor.flow.host_remote import HostRemoteError
from sandbox_executor.flow.review import ledger_commit, resolver, sync_points
from sandbox_executor.flow.review.cli import run_review_loop_cli
from sandbox_executor.flow.review.conflict_gate import _approved_post_gate, _stage5_conflict_gate
from sandbox_executor.flow.review.merged_head_gate import MergedHeadSeams
from sandbox_executor.flow.review_restart import _execution_head
from sandbox_executor.flow.stages.calibrate import run_calibrate_stage
from sandbox_executor.flow.stages.review import run_review_stage
from sandbox_executor.ref_names import calibration_branch
from sandbox_executor.review_report import FindingDisposition
from sandbox_executor.review_target import ReviewTarget

from tests.flow.helpers import _git
from tests.review_flow_repo import append_row, flow_worktree_copy
from tests.review_loop_stubs import EXEC_TARGET

MERGEABLE = {"mergeable": "MERGEABLE", "merge_state_status": "CLEAN", "is_dirty": False}
CONFLICTING = {"mergeable": "CONFLICTING", "merge_state_status": "DIRTY", "is_dirty": True}
CALIBRATION_REPORT = "holon-knowledge/calibration/report.md"
PUSH_COUNTER_HOOK = """#!/bin/sh
while read old new ref; do
  if [ "$ref" = "refs/heads/{branch}" ]; then echo "$new" >> "{log}"; fi
done
"""


class _Flow(SimpleNamespace):
    origin: Path
    work: Path
    push_log: Path
    approved: str

    def pushes(self) -> list[str]:
        return self.push_log.read_text(encoding="utf-8").splitlines() if self.push_log.exists() else []

    def tips(self) -> dict[str, str]:
        ref = f"refs/heads/{EXEC_TARGET}"
        return {"local": _git(self.work, "rev-parse", ref), "origin": _git(self.origin, "rev-parse", ref)}

    def context(self, batching: bool = False, **kwargs) -> FlowContext:
        context = FlowContext(repo_dir=str(self.work), execution_branch=EXEC_TARGET, **kwargs)
        if batching:
            ledger_commit._set_review_push_batching(context, True)
        return context

    def defer_rows(self, reason: str) -> str:
        append_row(self.work, {"execution_id": f"E-{reason}"})
        commit = ledger_commit._commit_pending_ledger_rows(self.context(), 2, reason, push=False)
        assert commit is not None and not commit.pushed
        return commit.sha


@pytest.fixture
def flow(tmp_path, tmp_path_factory) -> _Flow:
    origin, work = flow_worktree_copy(tmp_path_factory, tmp_path)
    push_log = tmp_path / "pushes.log"
    hook = origin / "hooks" / "post-receive"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(PUSH_COUNTER_HOOK.format(branch=EXEC_TARGET, log=push_log.as_posix()), encoding="utf-8")
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR)
    _git(origin, "config", "core.hooksPath", str(hook.parent))
    return _Flow(origin=origin, work=work, push_log=push_log, approved=_git(work, "rev-parse", "HEAD"))


def _review_stage_returning(monkeypatch: pytest.MonkeyPatch, outcome: StageResult | Exception) -> None:
    def body(context, on_branch):
        on_branch.append(EXEC_TARGET)
        append_row(Path(context.target_worktree), {"execution_id": "E-stage-4-exit"})
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr("sandbox_executor.flow.stages.review._run_review_stage_body", body)
    monkeypatch.setattr("sandbox_executor.flow.stages.review.restore_branch", lambda *_a, **_kw: None)


def _commit_calibration(flow: _Flow, context: FlowContext) -> None:
    calibrated = calibration_branch(EXEC_TARGET)
    _git(flow.work, "checkout", "-q", calibrated)
    report = flow.work / CALIBRATION_REPORT
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("calibrated\n", encoding="utf-8")
    _git(flow.work, "add", CALIBRATION_REPORT)
    _git(flow.work, "commit", "-q", "-m", "chore(calibration): record calibration report")
    context.calibrated_branch = calibrated


def test_approved_stage4_then_stage5_pushes_the_execution_branch_once(flow, monkeypatch):
    monkeypatch.setattr("sandbox_executor.flow.stage_conflicts.check_pr_mergeability", lambda *_a, **_kw: MERGEABLE)
    flow.defer_rows("terminal")
    approved = StageResult(stage=FlowStage.REVIEW, status=StageStatus.APPROVED)
    _review_stage_returning(monkeypatch, approved)
    context = flow.context()

    assert run_review_stage(context) is approved
    append_row(flow.work, {"execution_id": "E-before-stage-5"})
    assert _stage5_conflict_gate(context) is None

    assert flow.pushes() == []
    assert flow.tips()["origin"] == flow.approved
    assert _execution_head(context, MergedHeadSeams()) == flow.approved
    start = sync_execution_ref(context)
    assert start == flow.tips()["local"]
    assert prepare_calibrated_branch(context, start)
    _commit_calibration(flow, context)
    assert publish_calibration(context)

    assert flow.pushes() == [flow.tips()["origin"]]
    subjects = _git(flow.origin, "log", "--reverse", "--format=%s", f"{flow.approved}..refs/heads/{EXEC_TARGET}")
    assert subjects.splitlines() == [
        "chore(review): record review ledger rows (terminal)",
        "chore(review): record review ledger rows (stage 4 exit)",
        "chore(review): record review ledger rows (before Stage 5)",
        "chore(calibration): record calibration report",
    ]


@pytest.mark.parametrize(
    ("outcome", "context_kwargs"),
    [
        (StageResult(stage=FlowStage.REVIEW, status=StageStatus.HALTED_FOR_HUMAN), {}),
        (RuntimeError("review loop crashed"), {}),
        (StageResult(stage=FlowStage.REVIEW, status=StageStatus.APPROVED), {"skip_calibrate": True}),
        (StageResult(stage=FlowStage.REVIEW, status=StageStatus.APPROVED), {"auto_calibrate": False}),
    ],
    ids=["halted", "exception", "approved-skip-calibrate", "approved-no-auto-calibrate"],
)
def test_stage4_without_a_following_stage5_pushes_its_rows_at_exit(flow, monkeypatch, outcome, context_kwargs):
    flow.defer_rows("terminal")
    _review_stage_returning(monkeypatch, outcome)

    if isinstance(outcome, Exception):
        with pytest.raises(RuntimeError):
            run_review_stage(flow.context(**context_kwargs))
    else:
        run_review_stage(flow.context(**context_kwargs))

    tips = flow.tips()
    assert flow.pushes() == [tips["local"]]
    assert tips["origin"] == tips["local"] != flow.approved


def test_failed_stage4_keeps_its_rows_local_until_the_next_push(flow, monkeypatch):
    flow.defer_rows("terminal")
    _review_stage_returning(monkeypatch, StageResult(stage=FlowStage.REVIEW, status=StageStatus.FAILED))
    context = flow.context()

    run_review_stage(context)

    assert flow.pushes() == []
    tips = flow.tips()
    assert tips["origin"] == flow.approved
    assert tips["local"] != flow.approved
    assert _git(flow.work, "log", "-1", "--format=%s") == "chore(review): record review ledger rows (stage 4 exit)"
    assert any("Ledger rows stay local after a failed Stage 4" in line for line in context.logs)


def _refused(monkeypatch):
    refusal = StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.FAILED, error="refused")
    monkeypatch.setattr("sandbox_executor.flow.stages.calibrate._stage5_conflict_gate", lambda _ctx: refusal)


def _gate_stopped(monkeypatch):
    stop = StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.FAILED, error="merged head red")
    monkeypatch.setattr(
        "sandbox_executor.flow.stages.calibrate.stage5_merged_head_gate", lambda _ctx, **_keywords: (stop, {})
    )


def _review_restarted(monkeypatch):
    restart = StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.FAILED, payload={"review_restart": True})
    monkeypatch.setattr(
        "sandbox_executor.flow.stages.calibrate.stage5_merged_head_gate", lambda _ctx, **_keywords: (restart, {})
    )


def _calibration_raises(monkeypatch):
    monkeypatch.setattr(
        "sandbox_executor.flow.stages.calibrate.stage5_merged_head_gate", lambda _ctx, **_keywords: (None, {})
    )

    def crash(*_a, **_kw):
        raise RuntimeError("calibration crashed")

    monkeypatch.setattr("sandbox_executor.flow.stages.calibrate._calibrate_execution_branch", crash)


@pytest.mark.parametrize("stage5_exit", [_refused, _gate_stopped, _review_restarted, _calibration_raises])
def test_stage5_returning_without_publishing_pushes_the_deferred_rows(flow, monkeypatch, stage5_exit):
    monkeypatch.setattr("sandbox_executor.flow.stage_conflicts.check_pr_mergeability", lambda *_a, **_kw: MERGEABLE)
    flow.defer_rows("stage 4 exit")
    append_row(flow.work, {"execution_id": "E-before-stage-5"})
    stage5_exit(monkeypatch)

    with contextlib.suppress(RuntimeError):
        run_calibrate_stage(flow.context())

    tips = flow.tips()
    assert flow.pushes() == [tips["local"]]
    assert tips["origin"] == tips["local"] != flow.approved


def test_a_conflicting_stage5_head_pushes_the_deferred_rows_before_the_merge(flow, monkeypatch):
    monkeypatch.setattr("sandbox_executor.flow.stage_conflicts.check_pr_mergeability", lambda *_a, **_kw: CONFLICTING)
    deferred = flow.defer_rows("stage 4 exit")
    origin_at_merge: list[str] = []

    def sync_review_head(*_a, **_kw):
        origin_at_merge.append(flow.tips()["origin"])
        return SimpleNamespace(status="unchanged", probe=None)

    monkeypatch.setattr("sandbox_executor.flow.review.sync_points.sync_review_head", sync_review_head)

    refused = _stage5_conflict_gate(flow.context())

    assert refused is not None and refused.status == StageStatus.FAILED
    assert origin_at_merge == [deferred]
    assert flow.pushes() == [deferred]


def test_a_non_ledger_commit_ahead_raises_and_is_never_pushed(flow):
    (flow.work / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
    _git(flow.work, "commit", "-q", "-am", "unreviewed change")
    flow.defer_rows("stage 4 exit")
    context = flow.context()

    with pytest.raises(CalibrationSyncError):
        sync_execution_ref(context)
    assert ledger_commit._push_deferred_ledger_commits(context) is False

    assert flow.pushes() == []
    assert flow.tips()["origin"] == flow.approved


@pytest.mark.parametrize("context_kwargs", [{"dry_run": True}, {"skip_push": True}], ids=["dry-run", "skip-push"])
def test_dry_run_and_skip_push_push_nothing(flow, context_kwargs):
    flow.defer_rows("stage 4 exit")

    assert ledger_commit._push_deferred_ledger_commits(flow.context(**context_kwargs)) is False

    assert flow.pushes() == []
    assert flow.tips()["origin"] == flow.approved


def test_the_standalone_review_command_pushes_the_deferred_rows(flow, monkeypatch):
    def review_loop(context, **_kw):
        append_row(flow.work, {"execution_id": "E-terminal"})
        ledger_commit._commit_pending_ledger_rows(context, 1, push=False)
        return {"consensus": {"status": "approved"}}

    monkeypatch.setattr("sandbox_executor.flow.review.cli.run_review_loop", review_loop)

    run_review_loop_cli(SimpleNamespace(target_worktree=str(flow.work), target=EXEC_TARGET, json=True))

    tips = flow.tips()
    assert flow.pushes() == [tips["local"]]
    assert tips["origin"] == tips["local"] != flow.approved


def test_resolver_fix_and_iteration_ledger_rows_push_once(flow):
    context = flow.context(batching=True)
    target = ReviewTarget(raw=EXEC_TARGET, head_branch=EXEC_TARGET, head_sha=flow.approved)
    (flow.work / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
    _git(flow.work, "commit", "-q", "-am", "fix(review): resolve finding")
    fix_sha = _git(flow.work, "rev-parse", "HEAD")

    pushed, err = resolver._push_resolver_head(context, target, fix_sha, None)

    assert pushed is True and err is None
    assert flow.pushes() == []
    assert flow.tips()["origin"] == flow.approved

    append_row(flow.work, {"execution_id": "E-iter-1"})
    commit = ledger_commit._commit_pending_ledger_rows(context, 1)

    assert commit is not None and commit.pushed
    assert flow.pushes() == [commit.sha]
    assert flow.tips()["origin"] == commit.sha
    subjects = _git(flow.origin, "log", "--reverse", "--format=%s", f"{flow.approved}..refs/heads/{EXEC_TARGET}")
    assert subjects.splitlines() == [
        "fix(review): resolve finding",
        "chore(review): record review ledger rows (iteration 1)",
    ]


def _advance_origin_main(flow: _Flow) -> None:
    _git(flow.work, "checkout", "-q", "main")
    (flow.work / "docs").mkdir(exist_ok=True)
    (flow.work / "docs" / "from-main.md").write_text("main moved\n", encoding="utf-8")
    _git(flow.work, "add", "docs/from-main.md")
    _git(flow.work, "commit", "-q", "-m", "docs: advance main")
    _git(flow.work, "push", "-q", "origin", "main")
    _git(flow.work, "checkout", "-q", EXEC_TARGET)


def test_stage4_conflict_gate_merge_and_ledger_rows_push_once(flow, tmp_path, monkeypatch):
    _advance_origin_main(flow)
    context = flow.context(batching=True)
    append_row(flow.work, {"execution_id": "E-pre-merge"})
    request = SimpleNamespace(review_target=EXEC_TARGET, consensus_data={"base_branch": "main"}, iteration=1)
    monkeypatch.setattr("sandbox_executor.flow.review.conflict_gate.carry_approval_over", lambda *_a, **_kw: True)

    blocked = _approved_post_gate(context, str(tmp_path / "exec.jsonl"), request, lambda **_kw: dict(CONFLICTING))

    assert blocked is None
    assert flow.pushes() == []
    assert flow.tips()["origin"] == flow.approved
    assert not any("has diverged from origin" in line for line in context.logs)

    append_row(flow.work, {"execution_id": "E-stage-4-exit"})
    approved = StageResult(stage=FlowStage.REVIEW, status=StageStatus.APPROVED)
    ledger_commit._close_review_stage(context, [EXEC_TARGET], lambda *_a, **_kw: None, review_result=approved)

    tips = flow.tips()
    assert flow.pushes() == [tips["local"]]
    assert tips["origin"] == tips["local"] != flow.approved
    subjects = _git(
        flow.origin,
        "log",
        "--first-parent",
        "--reverse",
        "--format=%s",
        f"{flow.approved}..refs/heads/{EXEC_TARGET}",
    ).splitlines()
    assert subjects[0] == "chore(review): record review ledger rows (before conflict merge)"
    assert subjects[1].startswith("sync: merge target origin/main")
    assert subjects[2] == "chore(review): record review ledger rows (stage 4 exit)"


def test_rejected_resolver_change_under_batching_stays_unpushed(flow, monkeypatch):
    context = flow.context(batching=True)
    target = ReviewTarget(raw=EXEC_TARGET, head_branch=EXEC_TARGET, head_sha=flow.approved)
    (flow.work / "src" / "app.py").write_text("x = 9\n", encoding="utf-8")
    _git(flow.work, "commit", "-q", "-am", "fix(review): out of scope edit")
    bad_sha = _git(flow.work, "rev-parse", "HEAD")
    monkeypatch.setattr(resolver, "_resolver_touch_set_refusal", lambda *_a, **_kw: "touches out-of-scope file")

    pushed, err = resolver._push_resolver_head(context, target, bad_sha, None)

    assert pushed is False and err is not None and "out-of-scope" in err
    append_row(flow.work, {"execution_id": "E-after-reject"})
    commit = ledger_commit._commit_pending_ledger_rows(context, 1)
    assert commit is not None and not commit.pushed

    ledger_commit._close_review_stage(context, [EXEC_TARGET], lambda *_a, **_kw: None)

    assert flow.pushes() == []
    assert flow.tips()["origin"] == flow.approved


def test_multi_commit_resolver_pass_batches_all_first_parent_commits(flow):
    context = flow.context(batching=True)
    target = ReviewTarget(raw=EXEC_TARGET, head_branch=EXEC_TARGET, head_sha=flow.approved)
    (flow.work / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
    _git(flow.work, "commit", "-q", "-am", "fix(review): first resolver commit")
    c1_sha = _git(flow.work, "rev-parse", "HEAD")
    (flow.work / "src" / "app.py").write_text("x = 3\n", encoding="utf-8")
    _git(flow.work, "commit", "-q", "-am", "fix(review): second resolver commit")
    c2_sha = _git(flow.work, "rev-parse", "HEAD")

    pushed, err = resolver._push_resolver_head(context, target, c2_sha, None)

    assert pushed is True and err is None
    assert flow.pushes() == []
    assert ledger_commit._approved_unpushed_heads(context) == frozenset({c1_sha, c2_sha})

    append_row(flow.work, {"execution_id": "E-multi-commit"})
    commit = ledger_commit._commit_pending_ledger_rows(context, 1)

    assert commit is not None and commit.pushed
    assert flow.pushes() == [commit.sha]
    assert flow.tips()["origin"] == commit.sha
    subjects = _git(flow.origin, "log", "--reverse", "--format=%s", f"{flow.approved}..refs/heads/{EXEC_TARGET}")
    assert subjects.splitlines() == [
        "fix(review): first resolver commit",
        "fix(review): second resolver commit",
        "chore(review): record review ledger rows (iteration 1)",
    ]


@pytest.mark.parametrize("exec_branch", [None, "other-branch"], ids=["no-exec-branch", "different-exec-branch"])
def test_resolver_push_is_not_deferred_when_ledger_branch_differs(flow, exec_branch):
    context = FlowContext(repo_dir=str(flow.work), execution_branch=exec_branch)
    ledger_commit._set_review_push_batching(context, True)
    target = ReviewTarget(raw=EXEC_TARGET, head_branch=EXEC_TARGET, head_sha=flow.approved)
    (flow.work / "src" / "app.py").write_text("x = 7\n", encoding="utf-8")
    _git(flow.work, "commit", "-q", "-am", "fix(review): mismatched branch fix")
    fix_sha = _git(flow.work, "rev-parse", "HEAD")

    assert ledger_commit._can_batch_branch_push(context, EXEC_TARGET) is False
    pushed, err = resolver._push_resolver_head(context, target, fix_sha, None)

    assert pushed is True and err is None
    assert flow.pushes() == [fix_sha]
    assert flow.tips()["origin"] == fix_sha
    assert ledger_commit._approved_unpushed_heads(context) == frozenset()


def _out_of_touch_set_outcome(head_sha: str) -> resolver.ResolverOutcome:
    disp = FindingDisposition(
        id="R1-F1",
        severity="important",
        path="src/other.py",
        line=1,
        summary="needs edit outside touch set",
        disposition="open",
        evidence="requires out-of-touch-set edit: src/other.py",
    )
    return resolver.ResolverOutcome(dispositions=(disp,), head_sha=head_sha, pushed=True)


def test_finalize_resolver_turn_flushes_deferred_commits_before_touch_set_widening(flow):
    context = flow.context(batching=True)
    target = ReviewTarget(raw=EXEC_TARGET, head_branch=EXEC_TARGET, head_sha=flow.approved)
    (flow.work / "src" / "app.py").write_text("x = 8\n", encoding="utf-8")
    _git(flow.work, "commit", "-q", "-am", "fix(review): partial fix before widen")
    fix_sha = _git(flow.work, "rev-parse", "HEAD")

    pushed, err = resolver._push_resolver_head(context, target, fix_sha, None)
    assert pushed is True and err is None
    assert flow.pushes() == []

    outcome = sync_points.finalize_resolver_turn(context, target, 1, _out_of_touch_set_outcome(fix_sha))

    assert outcome.error is None
    assert flow.pushes() == [fix_sha]
    assert flow.tips()["origin"] == fix_sha
    assert ledger_commit._approved_unpushed_heads(context) == frozenset()

    write_err = git_refs._append_ledger_row(
        context, EXEC_TARGET, "plans.jsonl", {"plan_id": "P-widen", "ledger_revision": 2}, "review: widen touch set"
    )
    assert write_err is None
    tips = flow.tips()
    assert tips["local"] == tips["origin"]
    assert _git(flow.origin, "rev-parse", f"refs/heads/{EXEC_TARGET}^1") == fix_sha


def test_finalize_resolver_turn_reports_error_when_flush_before_widening_fails(flow, monkeypatch):
    context = flow.context(batching=True)
    target = ReviewTarget(raw=EXEC_TARGET, head_branch=EXEC_TARGET, head_sha=flow.approved)
    (flow.work / "src" / "app.py").write_text("x = 8\n", encoding="utf-8")
    _git(flow.work, "commit", "-q", "-am", "fix(review): partial fix before failed widen flush")
    fix_sha = _git(flow.work, "rev-parse", "HEAD")

    pushed, err = resolver._push_resolver_head(context, target, fix_sha, None)
    assert pushed is True and err is None

    def refuse_push(*_a, **_kw):
        raise HostRemoteError("push", EXEC_TARGET, "origin", "rejected")

    monkeypatch.setattr(ledger_commit, "push_commit", refuse_push)

    outcome = sync_points.finalize_resolver_turn(context, target, 1, _out_of_touch_set_outcome(fix_sha))

    assert outcome.error is not None and "Resolver push failed:" in outcome.error
    assert outcome.pushed is False
    assert outcome.dispositions == ()
    assert flow.pushes() == []
