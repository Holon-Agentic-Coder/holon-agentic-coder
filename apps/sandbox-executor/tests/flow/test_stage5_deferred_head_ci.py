from __future__ import annotations

import dataclasses
import functools
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.calibrate_target_sync import sync_before_calibration
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.review.approval_fingerprint import approval_fingerprint_of
from sandbox_executor.flow.review.approval_gates import DiffGate, record_diff_gate
from sandbox_executor.flow.review.consensus_withdrawal import WithdrawalSeams
from sandbox_executor.flow.review.main_baseline_guard import BaselineSeams
from sandbox_executor.flow.review.merged_head_gate import MergedHeadSeams
from sandbox_executor.flow.review_restart import (
    _settle_deferred_head,
    calibrate_with_review_restart,
    stage5_merged_head_gate,
)
from sandbox_executor.flow.stages.calibrate import run_calibrate_stage

from tests.flow.helpers import _git
from tests.flow.sync_boundary_repos import CLEAN_TARGET_MOVE, CODE_BASE, FLOW_CODE
from tests.flow_repo_templates import flow_history_copy
from tests.ledger_conflict_repos import FLOW_BRANCH

BRANCH = "I-1-x/P-1-A/E-1-A/_"
APPROVED = "a" * 40
MERGED = "b" * 40
FINAL = "c" * 40
FINGERPRINT = "pf2:" + "f" * 40
OTHER_FINGERPRINT = "pf2:" + "e" * 40
START = "2026-12-08T00:00:00Z"
CARRY_OVER = {"approved_head": APPROVED, "merged_head": MERGED, "approval_fingerprint": FINGERPRINT}
ALREADY_PUSHED = "the calibration commits are already pushed"
NOTHING_PUSHED = "nothing was calibrated or pushed"
CHECK_STATES = {"passed": ("completed", "success"), "failed": ("completed", "failure"), "pending": ("in_progress", "")}


class ScriptedCi:
    def __init__(self, *outcomes: str, head: str | None = MERGED) -> None:
        self.outcomes = list(outcomes)
        self.head = head
        self.probed: list[str] = []
        self.sleeps: list[float] = []
        self.events: list[str] = []
        self.posted: list[str] = []
        self.now = 0.0

    def probe(self, sha: str) -> list[dict[str, Any]] | None:
        self.probed.append(sha)
        self.events.append(f"probe:{sha}")
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if outcome == "unreadable":
            return None
        status, conclusion = CHECK_STATES[outcome]
        check = {"check_run_id": 1, "check_suite_id": 0, "name": "unit", "status": status, "conclusion": conclusion}
        return [{**check, "head_sha": sha, "run_id": "11"}]

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def seams(self, budget: float = 600.0, bookkeeping: bool = False) -> MergedHeadSeams:
        return MergedHeadSeams(
            policy=CiWaitPolicy(budget, clock=lambda: self.now, sleep=self.sleep),
            probe=self.probe,
            rerun_dispatcher=lambda _run_id: True,
            registration_timeout=0.0,
            head_reader=lambda: self.head,
            bookkeeping_move=lambda _approved, _head: bookkeeping,
            withdrawal=WithdrawalSeams(lambda _pr: [], lambda _target, body: self.posted.append(body) or True),
        )


def _review(consensus: dict[str, Any]) -> StageResult:
    checks = {"checks": [{"name": "unit", "bucket": "pass", "link": "https://x/actions/runs/5/job/1"}]}
    payload = {"consensus": consensus, "posting": {"dual_posted": True}, "ci_checks": checks}
    return StageResult(stage=FlowStage.REVIEW, status=StageStatus.APPROVED, payload=payload)


def _approved_ctx(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, head_fingerprint: str = FINGERPRINT, **flags: bool
) -> FlowContext:
    (tmp_path / "holon-knowledge" / "ledger").mkdir(parents=True, exist_ok=True)
    ctx = FlowContext(target_worktree=str(tmp_path), execution_branch=BRANCH, agent="a", model="m", **flags)
    consensus = {"approved": True, "target_commit": APPROVED, "pr_number": 7}
    ctx.stage_results["review"] = _review({**consensus, "approval_fingerprint": FINGERPRINT, "base_branch": "main"})
    monkeypatch.setattr(
        "sandbox_executor.flow.review.approval_coverage.approval_fingerprint_of",
        lambda _repo_dir, _head, _base: head_fingerprint,
    )
    return ctx


def _deferred(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *outcomes: str) -> tuple[FlowContext, ScriptedCi]:
    ctx, ci = _approved_ctx(tmp_path, monkeypatch), ScriptedCi(*outcomes)
    stopped, _ = stage5_merged_head_gate(ctx, ci.seams(), defer_ci_wait=True)
    assert stopped is None and "deferred_merged_head" in ctx.review_state
    ci.head = FINAL
    return ctx, ci


def test_a_moved_head_with_an_unchanged_fingerprint_defers_its_ci_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, ci = _approved_ctx(tmp_path, monkeypatch), ScriptedCi("failed")
    stopped, record = stage5_merged_head_gate(ctx, ci.seams(), defer_ci_wait=True)
    assert stopped is None
    assert (record["state"], record["head_sha"]) == ("deferred", MERGED)
    assert record["approval_carry_over"] == CARRY_OVER
    assert ci.probed == [] and ci.sleeps == []
    assert ctx.review_state["deferred_merged_head"] == record


def test_the_same_head_without_the_keyword_still_waits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, ci = _approved_ctx(tmp_path, monkeypatch), ScriptedCi("passed")
    stopped, record = stage5_merged_head_gate(ctx, ci.seams())
    assert stopped is None
    assert (record["state"], record["head_sha"]) == ("passed", MERGED)
    assert ci.probed == [MERGED]
    assert "deferred_merged_head" not in ctx.review_state


@pytest.mark.parametrize(("head", "bookkeeping"), [(APPROVED, False), (MERGED, True)])
def test_a_head_covered_by_stage4_ci_defers_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, head: str, bookkeeping: bool
) -> None:
    ctx, ci = _approved_ctx(tmp_path, monkeypatch), ScriptedCi("failed", head=head)
    stopped, record = stage5_merged_head_gate(ctx, ci.seams(bookkeeping=bookkeeping), defer_ci_wait=True)
    assert stopped is None
    assert (record["state"], record["head_sha"]) == ("stage4", head)
    assert ci.probed == [] and ci.sleeps == []
    assert "deferred_merged_head" not in ctx.review_state


@pytest.mark.parametrize("change", ["scope", "fingerprint"])
def test_a_changed_pr_own_change_restarts_review_at_once_and_defers_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    head_fingerprint = OTHER_FINGERPRINT if change == "fingerprint" else FINGERPRINT
    ctx, ci = _approved_ctx(tmp_path, monkeypatch, head_fingerprint), ScriptedCi("passed")
    if change == "scope":
        ctx.review_scope_paths = ["src/app.py"]
    stopped, record = stage5_merged_head_gate(ctx, ci.seams(), defer_ci_wait=True)
    assert stopped is not None and stopped.payload["review_restart"] is True
    assert record["withdrawal_reason"]
    assert ci.probed == [] and ci.sleeps == []
    assert "deferred_merged_head" not in ctx.review_state


@pytest.mark.parametrize("flags", [{"dry_run": True}, {"skip_push": True}])
def test_a_dry_run_and_a_skipped_push_defer_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: dict[str, bool]
) -> None:
    ctx, ci = _approved_ctx(tmp_path, monkeypatch, **flags), ScriptedCi("failed")
    stopped, record = stage5_merged_head_gate(ctx, ci.seams(), defer_ci_wait=True)
    assert stopped is None and record["state"] == "skipped"
    assert ci.probed == []
    assert "deferred_merged_head" not in ctx.review_state


@pytest.mark.parametrize("with_seams", [True, False])
def test_settling_without_a_deferred_wait_does_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_seams: bool
) -> None:
    ctx, ci = _approved_ctx(tmp_path, monkeypatch), ScriptedCi("failed", head=FINAL)
    ctx.log("before")
    logs = list(ctx.logs)
    settled = _settle_deferred_head(ctx, ci.seams()) if with_seams else _settle_deferred_head(ctx)
    assert settled == (None, None)
    assert ci.probed == [] and ci.sleeps == []
    assert ctx.logs == logs


def test_a_green_final_head_settles_the_deferred_wait_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, ci = _deferred(tmp_path, monkeypatch, "pending", "passed")
    stopped, record = _settle_deferred_head(ctx, ci.seams())
    assert stopped is None and record is not None
    assert (record["state"], record["head_sha"]) == ("passed", FINAL)
    assert record["approval_carry_over"] == CARRY_OVER
    assert ci.probed == [FINAL, FINAL]
    assert len(ci.sleeps) == 1 and ci.now == sum(ci.sleeps)
    assert "deferred_merged_head" not in ctx.review_state
    assert any(f"waits once for CI on final head {FINAL} (deferred merged head {MERGED})" in line for line in ctx.logs)


def test_an_unreadable_final_head_falls_back_to_the_deferred_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, ci = _deferred(tmp_path, monkeypatch, "passed")
    ci.head = None
    stopped, record = _settle_deferred_head(ctx, ci.seams())
    assert stopped is None and record is not None
    assert (record["state"], record["head_sha"]) == ("passed", MERGED)
    assert ci.probed == [MERGED]


def _comparable(payload: dict[str, Any]) -> dict[str, Any]:
    plain = json.loads(json.dumps(payload).replace(FINAL, MERGED))
    plain["consensus_withdrawal"]["action_id"] = None
    return plain


def test_a_red_final_head_is_routed_as_the_red_merged_head_is(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, ci = _deferred(tmp_path / "deferred", monkeypatch, "failed")
    stopped, record = _settle_deferred_head(ctx, ci.seams())
    direct_ctx, direct_ci = _approved_ctx(tmp_path / "direct", monkeypatch), ScriptedCi("failed")
    direct, _ = stage5_merged_head_gate(direct_ctx, direct_ci.seams())

    assert stopped is not None and direct is not None and record is not None
    assert stopped.status == direct.status == StageStatus.SKIPPED
    assert stopped.payload["review_restart"] is True
    assert (record["state"], record["head_sha"]) == ("failed", FINAL)
    assert stopped.payload["merged_head_ci"]["head_sha"] == FINAL
    assert direct.payload["merged_head_ci"]["head_sha"] == MERGED
    assert _comparable(stopped.payload) == _comparable(direct.payload)
    assert ci.probed == [FINAL] and len(ci.posted) == len(direct_ci.posted) == 1
    assert ctx.stage_results["review"].payload["consensus"]["approved"] is False


def test_a_red_final_head_on_a_real_repository_keeps_the_approval_over_the_calibration_commit(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    repos = flow_history_copy(tmp_path_factory, tmp_path, CODE_BASE, (CLEAN_TARGET_MOVE, FLOW_CODE))
    work, approved = repos.work, repos.shas[1]
    fingerprint = approval_fingerprint_of(str(work), approved, "main")
    assert fingerprint is not None
    ctx = FlowContext(
        target_worktree=str(work),
        intent_data={"intent_id": "I-1", "slug": "x", "target_branch": "main"},
        execution_branch=FLOW_BRANCH,
        agent="claude-agent",
        model="claude-opus-5-5",
        token_reduce=False,
    )
    consensus = {"approved": True, "base_branch": "main", "target_commit": approved}
    ctx.stage_results["review"] = _review({**consensus, "approval_fingerprint": fingerprint})
    withdrawals: list[tuple] = []
    monkeypatch.setattr(
        "sandbox_executor.flow.review_restart.withdraw_consensus",
        lambda *args, **_kwargs: withdrawals.append(args) or {"withdrawn": True},
    )

    assert sync_before_calibration(ctx, START) is None
    deferred = ctx.review_state["deferred_merged_head"]
    merged = _git(work, "rev-parse", f"origin/{FLOW_BRANCH}")
    assert (deferred["state"], deferred["head_sha"]) == ("deferred", merged)
    assert deferred["approval_carry_over"]["approval_fingerprint"] == fingerprint

    _git(work, "checkout", FLOW_BRANCH)
    report = work / "plans" / "P-1_calibration.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("# Calibration\n", encoding="utf-8")
    _git(work, "add", "plans")
    _git(work, "commit", "-m", "calibration report")
    _git(work, "push", "origin", FLOW_BRANCH)
    pushed = _git(work, "rev-parse", f"origin/{FLOW_BRANCH}")
    assert pushed != merged and _git(work, "rev-parse", f"{pushed}^") == merged

    # why: only the recorded fingerprint lets the diff gate hold on the pushed head, so a scoped restart proves it.
    record_diff_gate(ctx, DiffGate(True, approved, fingerprint, "main"))
    ci = ScriptedCi("failed")
    failed_step = {"failed_steps": ["Run tests"], "duration_seconds": 40.0, "timing_gate": False}
    seams = dataclasses.replace(
        ci.seams(),
        head_reader=None,
        detail_lookup=lambda check: {"name": check["name"], **failed_step},
        baseline=BaselineSeams(target_head=lambda: None),
    )
    stopped, record = _settle_deferred_head(ctx, seams)

    assert record is not None and record["head_sha"] == pushed and ci.probed == [pushed]
    assert approval_fingerprint_of(str(work), pushed, "main") == fingerprint
    assert stopped is not None and stopped.status == StageStatus.SKIPPED
    assert stopped.payload["review_restart"] is True and stopped.payload["scoped_restart"] is True
    assert withdrawals == []


@pytest.mark.parametrize(("outcome", "state"), [("pending", "pending"), ("unreadable", "unknown")])
def test_an_unsettled_final_head_fails_closed_and_says_the_commits_are_pushed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str, state: str
) -> None:
    ctx, ci = _deferred(tmp_path, monkeypatch, outcome)
    stopped, record = _settle_deferred_head(ctx, ci.seams(budget=10.0))
    assert stopped is not None and stopped.status == StageStatus.FAILED
    assert record is not None and (record["state"], record["head_sha"]) == (state, FINAL)
    assert ALREADY_PUSHED in str(stopped.error) and NOTHING_PUSHED not in str(stopped.error)
    assert ctx.stage_results["calibrate"] is stopped
    assert ctx.logs[-1].endswith(str(stopped.error))
    assert set(ci.probed) == {FINAL}
    assert ci.sleeps and ci.now == sum(ci.sleeps) >= 10.0
    assert "deferred_merged_head" not in ctx.review_state


def test_a_deferred_wait_survives_a_checkpoint_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, ci = _deferred(tmp_path, monkeypatch, "passed")
    restored = FlowContext.from_dict(json.loads(json.dumps(ctx.to_dict())))
    assert restored.review_state["deferred_merged_head"] == ctx.review_state["deferred_merged_head"]
    stopped, record = _settle_deferred_head(restored, ci.seams())
    assert stopped is None and record is not None
    assert (record["state"], record["head_sha"]) == ("passed", FINAL)
    assert record["approval_carry_over"] == CARRY_OVER
    assert ci.probed == [FINAL]
    assert "deferred_merged_head" not in restored.review_state


def _run_stage(
    ctx: FlowContext, ci: ScriptedCi, monkeypatch: pytest.MonkeyPatch, *, sync_merges: bool
) -> tuple[StageResult, list[str]]:
    seams = ci.seams(budget=10.0)
    final_head_checks: list[str] = []
    report = SimpleNamespace(calibrated_branch=BRANCH + "calibrated", to_dict=lambda: {})
    ok = SimpleNamespace(returncode=0, stdout="", stderr="")

    def sync(context: FlowContext, _start: str) -> StageResult | None:
        if not sync_merges:
            return None
        ci.head = MERGED
        stopped, _ = stage5_merged_head_gate(context, seams, defer_ci_wait=True)
        return stopped

    def publish(_context: FlowContext) -> bool:
        ci.events.append("publish")
        ci.head = FINAL
        return True

    def final_head_ci(_context: FlowContext, _repo_dir: str, branch: str) -> dict[str, Any]:
        final_head_checks.append(branch)
        return {"state": "success", "failed_checks": [], "ci_wait": None}

    with monkeypatch.context() as mp:
        mp.setattr("sandbox_executor.flow.stages.calibrate._stage5_conflict_gate", lambda *_a, **_kw: None)
        mp.setattr(
            "sandbox_executor.flow.stages.calibrate.stage5_merged_head_gate",
            functools.partial(stage5_merged_head_gate, seams=seams),
        )
        mp.setattr(
            "sandbox_executor.flow.stages.calibrate._settle_deferred_head",
            functools.partial(_settle_deferred_head, seams=seams),
        )
        mp.setattr("sandbox_executor.flow.stages.calibrate._checkout_execution_branch", lambda *_a, **_kw: None)
        mp.setattr("sandbox_executor.flow.stages.calibrate.sync_before_calibration", sync)
        mp.setattr("sandbox_executor.flow.stages.calibrate.run_calibrate", lambda *_a, **_kw: report)
        mp.setattr("sandbox_executor.flow.stages.calibrate.run_git", lambda *_a, **_kw: ok)
        mp.setattr("sandbox_executor.flow.calibrate_sync.run_git", lambda *_a, **_kw: ok)
        mp.setattr("sandbox_executor.flow.stages.calibrate.publish_calibration", publish)
        mp.setattr("sandbox_executor.flow.stages.calibrate.check_final_head_ci", final_head_ci)
        mp.setattr(
            "sandbox_executor.flow.stages.calibrate.reverify_and_report", lambda *_a, **_kw: {"verdict": "green"}
        )
        result = run_calibrate_stage(ctx)
    return result, final_head_checks


def test_the_stage_waits_for_ci_once_on_the_published_head(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, ci = _approved_ctx(tmp_path, monkeypatch), ScriptedCi("pending", "passed", head=APPROVED)
    result, final_head_checks = _run_stage(ctx, ci, monkeypatch, sync_merges=True)
    assert ci.events == ["publish", f"probe:{FINAL}", f"probe:{FINAL}"]
    assert result.status == StageStatus.SUCCESS
    record = result.payload["merged_head_ci"]
    assert (record["state"], record["head_sha"]) == ("passed", FINAL)
    assert record["approval_carry_over"] == CARRY_OVER
    assert final_head_checks == [BRANCH]
    assert ci.now == sum(ci.sleeps)
    assert "deferred_merged_head" not in ctx.review_state


@pytest.mark.parametrize(
    ("outcome", "status", "restart"),
    [("failed", StageStatus.SKIPPED, True), ("pending", StageStatus.FAILED, False)],
)
def test_the_stage_never_succeeds_on_a_red_or_unsettled_published_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str, status: StageStatus, restart: bool
) -> None:
    ctx, ci = _approved_ctx(tmp_path, monkeypatch), ScriptedCi(outcome, head=APPROVED)
    result, final_head_checks = _run_stage(ctx, ci, monkeypatch, sync_merges=True)
    assert ci.events[0] == "publish" and set(ci.events[1:]) == {f"probe:{FINAL}"}
    assert result.status == status
    assert bool(result.payload.get("review_restart")) is restart
    assert result.payload["merged_head_ci"]["head_sha"] == FINAL
    assert final_head_checks == []
    if not restart:
        assert ALREADY_PUSHED in str(result.error) and NOTHING_PUSHED not in str(result.error)


@pytest.mark.parametrize(("first_head", "probed", "state"), [(APPROVED, [], "stage4"), (MERGED, [MERGED], "passed")])
def test_the_stage_without_a_deferred_wait_keeps_the_record_of_the_first_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_head: str, probed: list[str], state: str
) -> None:
    ctx, ci = _approved_ctx(tmp_path, monkeypatch), ScriptedCi("passed", head=first_head)
    result, final_head_checks = _run_stage(ctx, ci, monkeypatch, sync_merges=False)
    assert result.status == StageStatus.SUCCESS
    assert ci.probed == probed and ci.sleeps == []
    record = result.payload["merged_head_ci"]
    assert (record["state"], record["head_sha"]) == (state, first_head)
    assert final_head_checks == [BRANCH]


def test_a_restart_from_the_settled_wait_reruns_review_and_then_calibrates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, ci = _deferred(tmp_path, monkeypatch, "failed")
    restart, _ = _settle_deferred_head(ctx, ci.seams())
    assert restart is not None and restart.payload["review_restart"] is True
    review = StageResult(stage=FlowStage.REVIEW, status=StageStatus.APPROVED)
    calibrated = StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SUCCESS)
    scripts = {FlowStage.CALIBRATE: [restart, calibrated], FlowStage.REVIEW: [review]}
    ran: list[FlowStage] = []

    def run_stage(stage: FlowStage) -> StageResult:
        ran.append(stage)
        return scripts[stage].pop(0)

    result = calibrate_with_review_restart(ctx, run_stage, lambda _stage, _result: None)
    assert ran == [FlowStage.CALIBRATE, FlowStage.REVIEW, FlowStage.CALIBRATE]
    assert result is calibrated
