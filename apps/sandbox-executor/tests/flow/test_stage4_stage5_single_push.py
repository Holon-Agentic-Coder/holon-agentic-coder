from __future__ import annotations

import contextlib
import dataclasses
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.calibrate_rebuild import CalibrationSyncError
from sandbox_executor.flow.calibrate_sync import prepare_calibrated_branch, publish_calibration, sync_execution_ref
from sandbox_executor.flow.context import FlowStage, StageResult, StageStatus
from sandbox_executor.flow.git_refs import _append_ledger_row
from sandbox_executor.flow.host_remote import HostRemoteError
from sandbox_executor.flow.review import ledger_commit
from sandbox_executor.flow.review.cli import run_review_loop_cli
from sandbox_executor.flow.review.conflict_gate import _gate_conflicting_head, _GateMerge, _stage5_conflict_gate
from sandbox_executor.flow.review.loop_iteration import _run_iteration_loop
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.review.merged_head_gate import MergedHeadSeams
from sandbox_executor.flow.review.resolver import (
    ResolverInput,
    ResolverOutcome,
    _invoke_resolver_pass,
    _push_resolver_head,
)
from sandbox_executor.flow.review_restart import _execution_head
from sandbox_executor.flow.stages.calibrate import run_calibrate_stage
from sandbox_executor.flow.stages.review import run_review_stage
from sandbox_executor.ref_names import calibration_branch
from sandbox_executor.review_report import FindingDisposition, FindingRow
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

    def origin_tip(self) -> str:
        return _git(self.origin, "rev-parse", f"refs/heads/{EXEC_TARGET}")

    def local_tip(self) -> str:
        return _git(self.work, "rev-parse", f"refs/heads/{EXEC_TARGET}")

    def context(self, **kwargs) -> FlowContext:
        return FlowContext(repo_dir=str(self.work), execution_branch=EXEC_TARGET, **kwargs)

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


def _mergeability(monkeypatch: pytest.MonkeyPatch, probe: dict) -> None:
    monkeypatch.setattr("sandbox_executor.flow.stage_conflicts.check_pr_mergeability", lambda *_a, **_kw: probe)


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
    _mergeability(monkeypatch, MERGEABLE)
    flow.defer_rows("terminal")
    approved = StageResult(stage=FlowStage.REVIEW, status=StageStatus.APPROVED)
    _review_stage_returning(monkeypatch, approved)
    context = flow.context()

    assert run_review_stage(context) is approved
    append_row(flow.work, {"execution_id": "E-before-stage-5"})
    assert _stage5_conflict_gate(context) is None

    assert flow.pushes() == []
    assert flow.origin_tip() == flow.approved
    assert _execution_head(context, MergedHeadSeams()) == flow.approved
    start = sync_execution_ref(context)
    assert start == flow.local_tip()
    assert prepare_calibrated_branch(context, start)
    _commit_calibration(flow, context)
    assert publish_calibration(context)

    assert flow.pushes() == [flow.origin_tip()]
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
        (StageResult(stage=FlowStage.REVIEW, status=StageStatus.FAILED), {}),
        (StageResult(stage=FlowStage.REVIEW, status=StageStatus.HALTED_FOR_HUMAN), {}),
        (RuntimeError("review loop crashed"), {}),
        (StageResult(stage=FlowStage.REVIEW, status=StageStatus.APPROVED), {"skip_calibrate": True}),
        (StageResult(stage=FlowStage.REVIEW, status=StageStatus.APPROVED), {"auto_calibrate": False}),
    ],
    ids=["failed", "halted", "exception", "approved-skip-calibrate", "approved-no-auto-calibrate"],
)
def test_stage4_without_a_following_stage5_pushes_its_rows_at_exit(flow, monkeypatch, outcome, context_kwargs):
    flow.defer_rows("terminal")
    _review_stage_returning(monkeypatch, outcome)

    if isinstance(outcome, Exception):
        with pytest.raises(RuntimeError):
            run_review_stage(flow.context(**context_kwargs))
    else:
        run_review_stage(flow.context(**context_kwargs))

    assert flow.pushes() == [flow.local_tip()]
    assert flow.origin_tip() == flow.local_tip() != flow.approved


def _refused(monkeypatch):
    refusal = StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.FAILED, error="refused")
    monkeypatch.setattr("sandbox_executor.flow.stages.calibrate._stage5_conflict_gate", lambda _ctx: refusal)


def _gate_stopped(monkeypatch):
    stop = StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.FAILED, error="merged head red")
    monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.stage5_merged_head_gate", lambda _ctx: (stop, {}))


def _review_restarted(monkeypatch):
    restart = StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.FAILED, payload={"review_restart": True})
    monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.stage5_merged_head_gate", lambda _ctx: (restart, {}))


def _calibration_raises(monkeypatch):
    monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.stage5_merged_head_gate", lambda _ctx: (None, {}))

    def crash(*_a, **_kw):
        raise RuntimeError("calibration crashed")

    monkeypatch.setattr("sandbox_executor.flow.stages.calibrate._calibrate_execution_branch", crash)


@pytest.mark.parametrize("stage5_exit", [_refused, _gate_stopped, _review_restarted, _calibration_raises])
def test_stage5_returning_without_publishing_pushes_the_deferred_rows(flow, monkeypatch, stage5_exit):
    _mergeability(monkeypatch, MERGEABLE)
    flow.defer_rows("stage 4 exit")
    append_row(flow.work, {"execution_id": "E-before-stage-5"})
    stage5_exit(monkeypatch)

    with contextlib.suppress(RuntimeError):
        run_calibrate_stage(flow.context())

    assert flow.pushes() == [flow.local_tip()]
    assert flow.origin_tip() == flow.local_tip() != flow.approved


def test_a_conflicting_stage5_head_pushes_the_deferred_rows_before_the_merge(flow, monkeypatch):
    _mergeability(monkeypatch, CONFLICTING)
    deferred = flow.defer_rows("stage 4 exit")
    origin_at_merge: list[str] = []

    def sync_review_head(*_a, **_kw):
        origin_at_merge.append(flow.origin_tip())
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
    assert flow.origin_tip() == flow.approved


@pytest.mark.parametrize("context_kwargs", [{"dry_run": True}, {"skip_push": True}], ids=["dry-run", "skip-push"])
def test_dry_run_and_skip_push_push_nothing(flow, context_kwargs):
    flow.defer_rows("stage 4 exit")

    assert ledger_commit._push_deferred_ledger_commits(flow.context(**context_kwargs)) is False

    assert flow.pushes() == []
    assert flow.origin_tip() == flow.approved


def test_the_standalone_review_command_pushes_the_deferred_rows(flow, monkeypatch):
    def review_loop(context, **_kw):
        append_row(flow.work, {"execution_id": "E-terminal"})
        ledger_commit._commit_pending_ledger_rows(context, 1, push=False)
        return {"consensus": {"status": "approved"}}

    monkeypatch.setattr("sandbox_executor.flow.review.cli.run_review_loop", review_loop)

    run_review_loop_cli(SimpleNamespace(target_worktree=str(flow.work), target=EXEC_TARGET, json=True))

    assert flow.pushes() == [flow.local_tip()]
    assert flow.origin_tip() == flow.local_tip() != flow.approved


def test_batched_resolver_fix_and_iteration_ledger_rows_push_once(flow):
    context = flow.context()
    ledger_commit._batch_state(context).enabled = True
    target = ReviewTarget(raw=EXEC_TARGET, head_branch=EXEC_TARGET, head_sha=flow.approved)
    (flow.work / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
    _git(flow.work, "commit", "-q", "-am", "fix(review): address finding")
    fix_sha = flow.local_tip()

    pushed, err = _push_resolver_head(context, target, fix_sha, None)

    assert pushed is True and err is None
    assert flow.pushes() == []
    assert flow.origin_tip() == flow.approved

    append_row(flow.work, {"execution_id": "E-iter-1"})
    commit = ledger_commit._commit_pending_ledger_rows(context, 1)

    assert commit is not None and commit.pushed
    assert flow.pushes() == [flow.local_tip()]
    assert flow.origin_tip() == flow.local_tip()
    subjects = _git(flow.origin, "log", "--reverse", "--format=%s", f"{flow.approved}..refs/heads/{EXEC_TARGET}")
    assert subjects.splitlines() == [
        "fix(review): address finding",
        "chore(review): record review ledger rows (iteration 1)",
    ]


def test_batched_conflict_gate_merge_and_ledger_rows_push_once(flow):
    _git(flow.work, "checkout", "-q", "main")
    (flow.work / "docs_note.md").write_text("target update\n", encoding="utf-8")
    _git(flow.work, "add", "docs_note.md")
    _git(flow.work, "commit", "-q", "-m", "docs: advance main")
    _git(flow.work, "push", "-q", "origin", "main")
    _git(flow.work, "checkout", "-q", EXEC_TARGET)
    context = flow.context()
    ledger_commit._batch_state(context).enabled = True
    append_row(flow.work, {"execution_id": "E-before-merge"})

    gate = _gate_conflicting_head(context, EXEC_TARGET, "main", CONFLICTING, _GateMerge("", iteration=1))

    assert gate.merged is True
    assert flow.pushes() == [flow.local_tip()]
    assert flow.origin_tip() == flow.local_tip()
    subjects = _git(
        flow.origin, "log", "--first-parent", "--reverse", "--format=%s", f"{flow.approved}..refs/heads/{EXEC_TARGET}"
    ).splitlines()
    assert subjects[0] == "chore(review): record review ledger rows (before conflict merge)"
    assert len(subjects) == 2 and "merge" in subjects[1].lower()


def test_rejected_resolver_commit_is_dropped_and_never_pushed_in_batch_mode(flow, monkeypatch):
    context = flow.context()
    ledger_commit._batch_state(context).enabled = True
    target = ReviewTarget(raw=EXEC_TARGET, head_branch=EXEC_TARGET, head_sha=flow.approved)
    append_row(flow.work, {"execution_id": "E-iter-uncommitted"})
    (flow.work / "src" / "app.py").write_text("x = 99\n", encoding="utf-8")
    (flow.work / "src" / "out_of_scope.py").write_text("bad = True\n", encoding="utf-8")
    _git(flow.work, "add", "src/app.py", "src/out_of_scope.py")
    _git(flow.work, "commit", "-q", "-m", "fix(review): out of scope")
    bad_sha = flow.local_tip()
    monkeypatch.setattr(
        "sandbox_executor.flow.review.resolver._resolver_touch_set_refusal",
        lambda *_a, **_kw: "src/out_of_scope.py is outside touch set",
    )

    pushed, err = _push_resolver_head(context, target, bad_sha, None)

    assert pushed is False and err is not None
    assert flow.local_tip() == flow.approved
    assert not (flow.work / "src" / "out_of_scope.py").exists()
    assert flow.pushes() == []

    commit = ledger_commit._commit_pending_ledger_rows(context, 1)

    assert commit is not None and commit.pushed
    assert flow.pushes() == [commit.sha]
    assert flow.origin_tip() == commit.sha
    changed = _git(flow.origin, "diff-tree", "--no-commit-id", "--name-only", "-r", commit.sha).splitlines()
    assert changed == ["holon-knowledge/ledger/executions.jsonl"]


def _batched_widening_resolver(flow: _Flow, context: FlowContext, target: ReviewTarget):
    finding = FindingRow(
        id="F-1",
        severity="important",
        path="src/other.py",
        line=1,
        summary="needs edit",
        reviewers=("R1",),
        recommendation="edit src/other.py",
    )
    disp = FindingDisposition(
        id="F-1",
        severity="important",
        path="src/other.py",
        line=1,
        summary="needs edit",
        disposition="open",
        evidence="requires out-of-touch-set edit: src/other.py",
    )

    def run_resolver(**_kw):
        (flow.work / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
        _git(flow.work, "commit", "-q", "-am", "fix(review): address in-scope finding")
        fix_sha = flow.local_tip()
        pushed, err = _push_resolver_head(context, target, fix_sha, None)
        assert pushed is True and err is None
        return ResolverOutcome(dispositions=(disp,), head_sha=fix_sha, pushed=True)

    return ResolverInput(findings=[finding]), run_resolver


def test_batched_resolver_fix_flushes_before_touch_set_widening_without_diverging(flow):
    context = flow.context()
    ledger_commit._batch_state(context).enabled = True
    target = ReviewTarget(raw=EXEC_TARGET, head_branch=EXEC_TARGET, head_sha=flow.approved)
    resolver_input, run_resolver = _batched_widening_resolver(flow, context, target)

    outcome = _invoke_resolver_pass(context, target, 1, resolver_input, run_resolver)

    assert outcome.error is None and outcome.pushed is True
    assert flow.origin_tip() == outcome.head_sha == flow.local_tip()
    assert ledger_commit._approved_unpushed_head_for(context, EXEC_TARGET) == ""

    plan_row = {
        "plan_id": "P-200-widen-1",
        "plan_branch": "I-100-intent/P-200-plan/_",
        "ledger_revision": 2,
        "touch_set": ["src/app.py", "src/other.py"],
    }
    err = _append_ledger_row(context, EXEC_TARGET, "plans.jsonl", plan_row, "review: widen touch set for F-1")

    assert err is None
    assert flow.local_tip() == flow.origin_tip() != outcome.head_sha
    subjects = _git(flow.origin, "log", "--reverse", "--format=%s", f"{flow.approved}..refs/heads/{EXEC_TARGET}")
    assert subjects.splitlines() == [
        "fix(review): address in-scope finding",
        "review: widen touch set for F-1",
    ]


def test_batched_resolver_widening_flush_failure_returns_push_error(flow, monkeypatch):
    context = flow.context()
    ledger_commit._batch_state(context).enabled = True
    target = ReviewTarget(raw=EXEC_TARGET, head_branch=EXEC_TARGET, head_sha=flow.approved)
    resolver_input, run_resolver = _batched_widening_resolver(flow, context, target)

    def fail_push(*_args, **_kwargs):
        raise HostRemoteError("push", EXEC_TARGET, "origin", "remote rejected")

    monkeypatch.setattr(ledger_commit, "push_commit", fail_push)

    outcome = _invoke_resolver_pass(context, target, 1, resolver_input, run_resolver)

    assert outcome.pushed is False
    assert outcome.dispositions == ()
    assert outcome.error is not None and "Resolver push failed:" in outcome.error
    assert ledger_commit._approved_unpushed_head_for(context, EXEC_TARGET) == ""
    assert flow.origin_tip() == flow.approved


def test_failed_batched_push_at_iteration_boundary_halts_review_loop(flow, monkeypatch):
    context = flow.context()
    target = ReviewTarget(raw=EXEC_TARGET, head_branch=EXEC_TARGET, head_sha=flow.approved)
    (flow.work / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
    _git(flow.work, "commit", "-q", "-am", "fix(review): batched fix")
    fix_sha = flow.local_tip()
    ledger_commit._batch_state(context).enabled = True
    ledger_commit._approve_unpushed_head(context, EXEC_TARGET, fix_sha)
    append_row(flow.work, {"execution_id": "E-iter-1"})

    def fail_push(*_args, **_kwargs):
        raise HostRemoteError("push", EXEC_TARGET, "origin", "remote rejected")

    monkeypatch.setattr(ledger_commit, "push_commit", fail_push)
    review_called = False

    def fail_if_reviewed(*_args, **_kwargs):
        nonlocal review_called
        review_called = True
        raise AssertionError("reviewers must not run on an unpushed batched commit")

    monkeypatch.setattr("sandbox_executor.flow.review.loop_iteration._sync_and_review_iteration", fail_if_reviewed)
    state = _ReviewLoopState.create(1, 2, False, review_target=EXEC_TARGET)
    state.resolved_target = dataclasses.replace(target, head_sha=fix_sha)
    rt = SimpleNamespace(
        context=context,
        effective_dry_run=False,
        review_target=EXEC_TARGET,
        test_gate=SimpleNamespace(advance_ledger_head=lambda *_a: None),
    )

    _run_iteration_loop(rt, state)  # type: ignore[arg-type]

    assert review_called is False
    assert state.iteration == 0
    assert state.resolver_error is not None and "Resolver push failed:" in state.resolver_error
    assert flow.origin_tip() == flow.approved
