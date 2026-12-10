from __future__ import annotations

import dataclasses
import functools
import inspect
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.calibrate_sync import _MERGED_FOLLOW_UP_ATTR
from sandbox_executor.flow.calibrate_target_sync import (
    _CalibrateRestartRequired,
    make_calibrate_retry_sync,
)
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
from sandbox_executor.flow.target_sync_result import SyncResult

from tests.flow.helpers import _git
from tests.flow.sync_boundary_repos import CLEAN_TARGET_MOVE, CODE_BASE, FLOW_CODE
from tests.flow_repo_templates import flow_history_copy
from tests.ledger_conflict_repos import FLOW_BRANCH

BRANCH = "I-1-x/P-1-A/E-1-A/_"
APPROVED = "a" * 40
MERGED = "b" * 40
FINAL = "c" * 40
SECOND_MERGED = "d" * 40
FINGERPRINT = "pf2:" + "f" * 40
OTHER_FINGERPRINT = "pf2:" + "e" * 40
CARRY_OVER = {"approved_head": APPROVED, "merged_head": MERGED, "approval_fingerprint": FINGERPRINT}
ALREADY_PUSHED = "the calibration commits are already pushed"
NOT_PUSHED = "no calibration commit was pushed to the execution branch"
NOTHING_PUSHED = "nothing was calibrated or pushed"
NO_COMMIT_ON_HEAD = "No calibration commit was pushed for this head."
COMMITS_ON_HEAD = "This head carries the pushed calibration commits."
FINGERPRINT_READER = "sandbox_executor.flow.review.approval_coverage.approval_fingerprint_of"
CHECK_STATES = {"passed": ("completed", "success"), "failed": ("completed", "failure"), "pending": ("in_progress", "")}
LEFT_BY_AN_EARLIER_RUN = {"state": "deferred", "head_sha": MERGED}
NOTHING_TO_DEFER = {
    "approved commit": (APPROVED, {}, FINGERPRINT, "stage4"),
    "dry run": (MERGED, {"dry_run": True}, FINGERPRINT, "skipped"),
    "skipped push": (MERGED, {"skip_push": True}, FINGERPRINT, "skipped"),
    "changed fingerprint": (MERGED, {}, OTHER_FINGERPRINT, "failed"),
}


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
    monkeypatch.setattr(FINGERPRINT_READER, lambda _repo_dir, _head, _base: head_fingerprint)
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
    seams = ci.seams() if with_seams else None
    settled = _settle_deferred_head(ctx, seams, pushed=True)
    assert settled == (None, None)
    assert ci.probed == [] and ci.sleeps == []
    assert ctx.logs == logs


def test_a_green_final_head_settles_the_deferred_wait_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, ci = _deferred(tmp_path, monkeypatch, "pending", "passed")
    stopped, record = _settle_deferred_head(ctx, ci.seams(), pushed=True)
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
    stopped, record = _settle_deferred_head(ctx, ci.seams(), pushed=True)
    assert stopped is None and record is not None
    assert (record["state"], record["head_sha"]) == ("passed", MERGED)
    assert ci.probed == [MERGED]


def _comparable(payload: dict[str, Any]) -> dict[str, Any]:
    plain = json.loads(json.dumps(payload).replace(FINAL, MERGED))
    plain["consensus_withdrawal"]["action_id"] = None
    plain.pop("calibration_pushed", None)
    return plain


def test_a_red_final_head_is_routed_as_the_red_merged_head_is(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, ci = _deferred(tmp_path / "deferred", monkeypatch, "failed")
    stopped, record = _settle_deferred_head(ctx, ci.seams(), pushed=True)
    direct_ctx, direct_ci = _approved_ctx(tmp_path / "direct", monkeypatch), ScriptedCi("failed")
    direct, _ = stage5_merged_head_gate(direct_ctx, direct_ci.seams())

    assert stopped is not None and direct is not None and record is not None
    assert stopped.status == direct.status == StageStatus.SKIPPED
    assert stopped.payload["review_restart"] is True
    assert (record["state"], record["head_sha"]) == ("failed", FINAL)
    assert stopped.payload["merged_head_ci"]["head_sha"] == FINAL
    assert direct.payload["merged_head_ci"]["head_sha"] == MERGED
    assert _comparable(stopped.payload) == _comparable(direct.payload)
    assert stopped.payload["calibration_pushed"] is True and "calibration_pushed" not in direct.payload
    assert ci.probed == [FINAL] and len(ci.posted) == len(direct_ci.posted) == 1
    assert COMMITS_ON_HEAD in ci.posted[0] and NO_COMMIT_ON_HEAD not in ci.posted[0]
    assert NO_COMMIT_ON_HEAD in direct_ci.posted[0]
    assert ctx.stage_results["review"].payload["consensus"]["approved"] is False


def test_a_red_head_without_a_calibration_push_keeps_the_comment_and_marks_the_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, ci = _deferred(tmp_path, monkeypatch, "failed")
    ci.head = MERGED
    stopped, record = _settle_deferred_head(ctx, ci.seams(), pushed=False)
    assert stopped is not None and stopped.payload["review_restart"] is True
    assert record is not None and record["head_sha"] == MERGED
    assert stopped.payload["calibration_pushed"] is False
    assert len(ci.posted) == 1 and NO_COMMIT_ON_HEAD in ci.posted[0] and COMMITS_ON_HEAD not in ci.posted[0]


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

    _git(work, "checkout", FLOW_BRANCH)
    _git(work, "merge", "--no-edit", "origin/main")
    _git(work, "push", "origin", FLOW_BRANCH)
    stopped, _ = stage5_merged_head_gate(ctx, defer_ci_wait=True)
    assert stopped is None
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
    stopped, record = _settle_deferred_head(ctx, seams, pushed=True)

    assert record is not None and record["head_sha"] == pushed and ci.probed == [pushed]
    assert approval_fingerprint_of(str(work), pushed, "main") == fingerprint
    assert stopped is not None and stopped.status == StageStatus.SKIPPED
    assert stopped.payload["review_restart"] is True and stopped.payload["scoped_restart"] is True
    assert withdrawals == []


@pytest.mark.parametrize(("outcome", "state"), [("pending", "pending"), ("unreadable", "unknown")])
@pytest.mark.parametrize("pushed", [True, False])
def test_an_unsettled_final_head_fails_closed_and_says_whether_the_commits_are_pushed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str, state: str, pushed: bool
) -> None:
    ctx, ci = _deferred(tmp_path, monkeypatch, outcome)
    stopped, record = _settle_deferred_head(ctx, ci.seams(budget=10.0), pushed=pushed)
    assert stopped is not None and stopped.status == StageStatus.FAILED
    assert record is not None and (record["state"], record["head_sha"]) == (state, FINAL)
    claim, other = (ALREADY_PUSHED, NOT_PUSHED) if pushed else (NOT_PUSHED, ALREADY_PUSHED)
    assert claim in str(stopped.error) and other not in str(stopped.error)
    assert NOTHING_PUSHED not in str(stopped.error)
    assert stopped.payload["calibration_pushed"] is pushed
    assert ctx.stage_results["calibrate"] is stopped
    assert ctx.logs[-1].endswith(str(stopped.error))
    assert set(ci.probed) == {FINAL}
    assert ci.sleeps and ci.now == sum(ci.sleeps) >= 10.0
    assert "deferred_merged_head" not in ctx.review_state


def test_a_deferred_wait_survives_a_checkpoint_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, ci = _deferred(tmp_path, monkeypatch, "passed")
    restored = FlowContext.from_dict(json.loads(json.dumps(ctx.to_dict())))
    assert restored.review_state["deferred_merged_head"] == ctx.review_state["deferred_merged_head"]
    stopped, record = _settle_deferred_head(restored, ci.seams(), pushed=True)
    assert stopped is None and record is not None
    assert (record["state"], record["head_sha"]) == ("passed", FINAL)
    assert record["approval_carry_over"] == CARRY_OVER
    assert ci.probed == [FINAL]
    assert "deferred_merged_head" not in restored.review_state


def test_a_damaged_deferred_record_still_waits_without_the_carry_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, ci = _approved_ctx(tmp_path, monkeypatch), ScriptedCi("passed", head=FINAL)
    ctx.review_state["deferred_merged_head"] = "damaged"
    stopped, record = _settle_deferred_head(ctx, ci.seams(), pushed=True)
    assert stopped is None and record is not None
    assert (record["state"], record["head_sha"]) == ("passed", FINAL)
    assert "approval_carry_over" not in record
    assert ci.probed == [FINAL]
    assert "deferred_merged_head" not in ctx.review_state


@pytest.mark.parametrize(
    ("flag", "state", "probed"), [(None, "passed", [FINAL]), ("dry_run", "skipped", []), ("skip_push", "skipped", [])]
)
def test_the_first_gate_of_a_later_run_drops_an_unsettled_deferral(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str | None, state: str, probed: list[str]
) -> None:
    ctx, ci = _deferred(tmp_path, monkeypatch, "passed")
    if flag:
        setattr(ctx, flag, True)
    stopped, record = stage5_merged_head_gate(ctx, ci.seams())
    assert stopped is None and record["state"] == state
    assert "deferred_merged_head" not in ctx.review_state
    assert _settle_deferred_head(ctx, ci.seams(), pushed=True) == (None, None)
    assert ci.probed == probed


@pytest.mark.parametrize("situation", sorted(NOTHING_TO_DEFER))
def test_the_first_gate_of_a_stage_run_with_nothing_to_defer_decides_as_before_and_drops_an_earlier_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, situation: str
) -> None:
    head, flags, head_fingerprint, state = NOTHING_TO_DEFER[situation]
    ctx, ci = _approved_ctx(tmp_path, monkeypatch, head_fingerprint, **flags), ScriptedCi("failed", head=head)
    ctx.review_state["deferred_merged_head"] = dict(LEFT_BY_AN_EARLIER_RUN)
    stopped, record = stage5_merged_head_gate(ctx, ci.seams(), defer_ci_wait=True, starts_stage_run=True)
    assert record["state"] == state
    restarts_review = stopped is not None and stopped.payload["review_restart"] is True
    assert restarts_review is (situation == "changed fingerprint")
    assert ci.probed == [] and ci.sleeps == []
    assert "deferred_merged_head" not in ctx.review_state
    assert _settle_deferred_head(ctx, ci.seams(), pushed=True) == (None, None)
    assert ci.probed == []


@pytest.mark.parametrize(("sync_head", "deferred_head"), [(APPROVED, MERGED), (SECOND_MERGED, SECOND_MERGED)])
def test_the_target_sync_gate_keeps_the_record_of_the_first_gate_or_replaces_it_with_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sync_head: str, deferred_head: str
) -> None:
    ctx, ci = _approved_ctx(tmp_path, monkeypatch), ScriptedCi("passed")
    first_stopped, _ = stage5_merged_head_gate(ctx, ci.seams(), defer_ci_wait=True, starts_stage_run=True)
    ci.head = sync_head
    sync_stopped, _ = stage5_merged_head_gate(ctx, ci.seams(), defer_ci_wait=True)
    assert first_stopped is None and sync_stopped is None
    assert ctx.review_state["deferred_merged_head"]["head_sha"] == deferred_head
    assert ci.probed == []

    ci.head = FINAL
    stopped, record = _settle_deferred_head(ctx, ci.seams(), pushed=True)
    assert stopped is None and record is not None
    assert (record["state"], record["head_sha"]) == ("passed", FINAL)
    assert record["approval_carry_over"] == {**CARRY_OVER, "merged_head": deferred_head}
    assert ci.probed == [FINAL] and ci.sleeps == []


@pytest.mark.parametrize(
    ("head", "outcome", "state"),
    [(APPROVED, "failed", "stage4"), (MERGED, "passed", "passed"), (MERGED, "failed", "failed")],
)
def test_a_gate_call_without_the_new_keywords_decides_waits_and_drops_the_record_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, head: str, outcome: str, state: str
) -> None:
    keywords_of_each_call: list[dict[str, bool]] = [{}, {"defer_ci_wait": False, "starts_stage_run": False}]
    for call, keywords in enumerate(keywords_of_each_call):
        ctx, ci = _approved_ctx(tmp_path / f"call {call}", monkeypatch), ScriptedCi(outcome, head=head)
        ctx.review_state["deferred_merged_head"] = dict(LEFT_BY_AN_EARLIER_RUN)
        stopped, record = stage5_merged_head_gate(ctx, ci.seams(), **keywords)
        assert (record["state"], record["head_sha"]) == (state, head)
        restarts_review = stopped is not None and stopped.payload["review_restart"] is True
        assert restarts_review is (state == "failed")
        assert ci.probed == ([] if head == APPROVED else [MERGED]) and ci.sleeps == []
        assert "deferred_merged_head" not in ctx.review_state


def test_starts_stage_run_is_a_keyword_only_parameter_that_defaults_to_false() -> None:
    parameter = inspect.signature(stage5_merged_head_gate).parameters["starts_stage_run"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY and parameter.default is False


def test_a_retry_sync_that_changes_the_pr_own_change_raises_the_restart_and_drops_the_deferral(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, ci = _deferred(tmp_path, monkeypatch, "passed")
    merged = SyncResult("merged", MERGED, FINAL, "d" * 40)
    monkeypatch.setattr(FINGERPRINT_READER, lambda _repo_dir, _head, _base: OTHER_FINGERPRINT)
    monkeypatch.setattr("sandbox_executor.flow.calibrate_target_sync._leave_calibrated_branch", lambda _context: None)
    monkeypatch.setattr("sandbox_executor.flow.calibrate_target_sync._run_calibrate_sync", lambda _c: (merged, "main"))
    monkeypatch.setattr(
        "sandbox_executor.flow.review_restart.stage5_merged_head_gate",
        functools.partial(stage5_merged_head_gate, seams=ci.seams()),
    )
    updated: list[str] = []
    with pytest.raises(_CalibrateRestartRequired) as raised:
        make_calibrate_retry_sync(ctx, on_head_updated=updated.append)(1)
    stopped = raised.value.result
    assert stopped.status == StageStatus.SKIPPED and stopped.payload["review_restart"] is True
    assert stopped.payload["merged_head_ci"]["withdrawal_reason"]
    assert "calibration_pushed" not in stopped.payload
    assert len(ci.posted) == 1 and NO_COMMIT_ON_HEAD in ci.posted[0]
    assert ci.probed == [] and ci.sleeps == [] and updated == []
    assert "deferred_merged_head" not in ctx.review_state
    assert _settle_deferred_head(ctx, ci.seams(), pushed=True) == (None, None)


def _run_stage(
    ctx: FlowContext,
    ci: ScriptedCi,
    monkeypatch: pytest.MonkeyPatch,
    *,
    sync_merges: bool,
    calibration: str = "pushed",
) -> tuple[StageResult, list[str]]:
    seams = ci.seams(budget=10.0)
    final_head_checks: list[str] = []
    report = SimpleNamespace(calibrated_branch=BRANCH + "calibrated", to_dict=lambda: {})
    ok = SimpleNamespace(returncode=0, stdout="", stderr="")

    def calibrate(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
        if calibration == "agent stopped":
            raise RuntimeError("the calibration agent stopped")
        return report

    def sync(context: FlowContext, _start: str) -> StageResult | None:
        if not sync_merges:
            return None
        ci.head = MERGED
        stopped, _ = stage5_merged_head_gate(context, seams, defer_ci_wait=True)
        return stopped

    def publish(context: FlowContext) -> bool:
        ci.events.append("publish")
        if calibration == "pushed":
            ci.head = FINAL
        if calibration == "pull request merged":
            setattr(context, _MERGED_FOLLOW_UP_ATTR, {"pr_number": 7})
        return calibration != "push failed"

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
        mp.setattr("sandbox_executor.flow.stages.calibrate.run_calibrate", calibrate)
        mp.setattr("sandbox_executor.flow.stages.calibrate._leave_calibrated_branch", lambda _context: None)
        mp.setattr("sandbox_executor.flow.stages.calibrate.record_calibration_action", lambda *_a, **_kw: None)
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


@pytest.mark.parametrize("calibration", ["push failed", "pull request merged"])
def test_the_stage_says_no_commit_was_pushed_when_the_execution_branch_was_not_pushed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, calibration: str
) -> None:
    ctx, ci = _approved_ctx(tmp_path, monkeypatch), ScriptedCi("pending", head=APPROVED)
    result, final_head_checks = _run_stage(ctx, ci, monkeypatch, sync_merges=True, calibration=calibration)
    assert ci.events[0] == "publish" and set(ci.events[1:]) == {f"probe:{MERGED}"}
    assert result.status == StageStatus.FAILED and result.payload["calibration_pushed"] is False
    assert NOT_PUSHED in str(result.error)
    assert ALREADY_PUSHED not in str(result.error) and NOTHING_PUSHED not in str(result.error)
    assert final_head_checks == []


@pytest.mark.parametrize(
    ("first_head", "probed", "state_head_and_carry_over"),
    [(APPROVED, [], ("stage4", APPROVED, None)), (MERGED, [FINAL], ("passed", FINAL, CARRY_OVER))],
)
def test_the_stage_records_the_first_gate_record_or_the_settled_record_of_its_deferral(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    first_head: str,
    probed: list[str],
    state_head_and_carry_over: tuple,
) -> None:
    ctx, ci = _approved_ctx(tmp_path, monkeypatch), ScriptedCi("passed", head=first_head)
    result, final_head_checks = _run_stage(ctx, ci, monkeypatch, sync_merges=False)
    assert result.status == StageStatus.SUCCESS
    assert ci.probed == probed and ci.sleeps == []
    record = result.payload["merged_head_ci"]
    assert (record["state"], record["head_sha"], record.get("approval_carry_over")) == state_head_and_carry_over
    assert final_head_checks == [BRANCH]
    assert "deferred_merged_head" not in ctx.review_state


def test_a_deferral_left_by_a_failed_calibration_is_not_settled_after_a_new_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, ci = _approved_ctx(tmp_path, monkeypatch), ScriptedCi("failed", head=APPROVED)
    failed, _ = _run_stage(ctx, ci, monkeypatch, sync_merges=True, calibration="agent stopped")
    assert failed.status == StageStatus.FAILED and "the calibration agent stopped" in str(failed.error)
    assert ci.events == []

    consensus = {"approved": True, "target_commit": FINAL, "pr_number": 7, "base_branch": "main"}
    ctx.stage_results["review"] = _review({**consensus, "approval_fingerprint": FINGERPRINT})
    ci.head = FINAL
    result, final_head_checks = _run_stage(ctx, ci, monkeypatch, sync_merges=False)
    assert result.status == StageStatus.SUCCESS
    record = result.payload["merged_head_ci"]
    assert (record["state"], record["head_sha"]) == ("stage4", FINAL)
    assert "approval_carry_over" not in record
    assert ci.events == ["publish"] and ci.sleeps == []
    assert final_head_checks == [BRANCH]
    assert "deferred_merged_head" not in ctx.review_state


def test_the_first_gate_on_a_moved_head_publishes_before_any_probe_and_waits_once_on_the_final_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, ci = _approved_ctx(tmp_path, monkeypatch), ScriptedCi("pending", "passed", head=MERGED)
    result, final_head_checks = _run_stage(ctx, ci, monkeypatch, sync_merges=False)
    assert ci.events == ["publish", f"probe:{FINAL}", f"probe:{FINAL}"]
    assert MERGED not in ci.probed
    assert result.status == StageStatus.SUCCESS
    record = result.payload["merged_head_ci"]
    assert (record["state"], record["head_sha"]) == ("passed", FINAL)
    assert record["approval_carry_over"] == CARRY_OVER
    assert len(ci.sleeps) == 1 and ci.now == sum(ci.sleeps)
    assert final_head_checks == [BRANCH]
    assert "deferred_merged_head" not in ctx.review_state


@pytest.mark.parametrize("outcome", ["failed", "pending"])
def test_a_red_or_unsettled_final_head_after_the_first_gate_is_routed_as_after_the_target_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    gate_ctx, gate_ci = _approved_ctx(tmp_path / "first gate", monkeypatch), ScriptedCi(outcome, head=MERGED)
    gated, gate_checks = _run_stage(gate_ctx, gate_ci, monkeypatch, sync_merges=False)
    sync_ctx, sync_ci = _approved_ctx(tmp_path / "target sync", monkeypatch), ScriptedCi(outcome, head=APPROVED)
    synced, sync_checks = _run_stage(sync_ctx, sync_ci, monkeypatch, sync_merges=True)

    assert gated.status == synced.status and gated.error == synced.error
    assert bool(gated.payload.get("review_restart")) is bool(synced.payload.get("review_restart"))
    assert gated.payload["merged_head_ci"] == synced.payload["merged_head_ci"]
    assert gated.payload["calibration_pushed"] is True and synced.payload["calibration_pushed"] is True
    for ci in (gate_ci, sync_ci):
        assert ci.events[0] == "publish" and set(ci.events[1:]) == {f"probe:{FINAL}"}
    assert gate_checks == sync_checks == []
    if outcome == "pending":
        assert gated.status == StageStatus.FAILED
        assert ALREADY_PUSHED in str(gated.error) and NOTHING_PUSHED not in str(gated.error)
    else:
        assert gated.status == StageStatus.SKIPPED and gated.payload["review_restart"] is True
        assert len(gate_ci.posted) == len(sync_ci.posted) == 1
        assert COMMITS_ON_HEAD in gate_ci.posted[0] and COMMITS_ON_HEAD in sync_ci.posted[0]


def test_a_changed_pr_own_change_at_the_first_gate_restarts_review_before_anything_is_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, ci = _approved_ctx(tmp_path, monkeypatch, OTHER_FINGERPRINT), ScriptedCi("passed", head=MERGED)
    result, final_head_checks = _run_stage(ctx, ci, monkeypatch, sync_merges=False)
    assert result.status == StageStatus.SKIPPED and result.payload["review_restart"] is True
    assert ci.events == [] and ci.sleeps == []
    assert "calibration_pushed" not in result.payload
    assert final_head_checks == []
    assert "deferred_merged_head" not in ctx.review_state


def test_a_deferral_of_the_first_gate_left_by_a_failed_calibration_is_dropped_by_the_next_stage_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, ci = _approved_ctx(tmp_path, monkeypatch), ScriptedCi("failed", head=MERGED)
    failed, _ = _run_stage(ctx, ci, monkeypatch, sync_merges=False, calibration="agent stopped")
    assert failed.status == StageStatus.FAILED and "the calibration agent stopped" in str(failed.error)
    assert ci.events == []
    assert ctx.review_state["deferred_merged_head"]["head_sha"] == MERGED

    consensus = {"approved": True, "target_commit": FINAL, "pr_number": 7, "base_branch": "main"}
    ctx.stage_results["review"] = _review({**consensus, "approval_fingerprint": FINGERPRINT})
    ci.head = FINAL
    result, final_head_checks = _run_stage(ctx, ci, monkeypatch, sync_merges=False)
    assert result.status == StageStatus.SUCCESS
    record = result.payload["merged_head_ci"]
    assert (record["state"], record["head_sha"]) == ("stage4", FINAL)
    assert "approval_carry_over" not in record
    assert ci.events == ["publish"] and ci.sleeps == []
    assert final_head_checks == [BRANCH]
    assert "deferred_merged_head" not in ctx.review_state


def test_a_restart_from_the_settled_wait_reruns_review_and_then_calibrates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, ci = _deferred(tmp_path, monkeypatch, "failed")
    restart, _ = _settle_deferred_head(ctx, ci.seams(), pushed=True)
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


@pytest.mark.parametrize(
    ("pushed", "outcome"), [(True, ALREADY_PUSHED), (False, NOT_PUSHED), (None, "nothing calibrated")]
)
def test_the_restart_cap_error_says_what_was_calibrated_and_pushed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pushed: bool | None, outcome: str
) -> None:
    ctx, ci = _deferred(tmp_path, monkeypatch, "failed")
    if pushed is None:
        restart, _ = stage5_merged_head_gate(ctx, ci.seams())
    else:
        restart, _ = _settle_deferred_head(ctx, ci.seams(), pushed=pushed)
    assert restart is not None and restart.payload["review_restart"] is True
    review = StageResult(stage=FlowStage.REVIEW, status=StageStatus.APPROVED)
    recorded: list[StageResult] = []

    result = calibrate_with_review_restart(
        ctx,
        lambda stage: restart if stage == FlowStage.CALIBRATE else review,
        lambda _stage, stage_result: recorded.append(stage_result),
    )
    assert result.status == StageStatus.FAILED and result is recorded[-1]
    assert result.payload["review_restart"] is False
    assert str(result.error).endswith(f"review restarts (last head {FINAL}); {outcome}.")
    assert ("nothing calibrated" in str(result.error)) is (pushed is None)


def _posted_comments(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    posted: list[str] = []

    def poster(_repo_dir: str) -> Any:
        return lambda _pr_target, body: posted.append(body) or True

    monkeypatch.setattr("sandbox_executor.flow.review.consensus_withdrawal.gh_comment_lister", lambda _r: lambda _p: [])
    monkeypatch.setattr("sandbox_executor.flow.review.consensus_withdrawal.gh_comment_poster", poster)
    monkeypatch.setattr("sandbox_executor.flow.review_restart.gh_comment_poster", poster)
    return posted


@pytest.mark.parametrize(("pushed", "sentence"), [(True, COMMITS_ON_HEAD), (False, NO_COMMIT_ON_HEAD)])
def test_a_rejected_fix_review_withdraws_with_a_comment_that_is_true_for_the_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pushed: bool, sentence: str
) -> None:
    ctx, posted = _approved_ctx(tmp_path, monkeypatch), _posted_comments(monkeypatch)
    gate = {"state": "failed", "head_sha": FINAL, "runs": [], "reruns": [], "reason": "unit failed"}
    payload = {"review_restart": True, "scoped_restart": True, "merged_head_ci": gate, "approved_head": APPROVED}
    restart = StageResult(FlowStage.CALIBRATE, StageStatus.SKIPPED, payload={**payload, "calibration_pushed": pushed})
    rejected = StageResult(stage=FlowStage.REVIEW, status=StageStatus.HALTED_FOR_HUMAN)

    result = calibrate_with_review_restart(
        ctx, lambda stage: restart if stage == FlowStage.CALIBRATE else rejected, lambda _stage, _result: None
    )
    assert result is rejected
    assert len(posted) == 1 and sentence in posted[0]
    assert ({COMMITS_ON_HEAD, NO_COMMIT_ON_HEAD} - {sentence}).pop() not in posted[0]


def _resumed_stop(ctx: FlowContext, stopped: StageResult, ci: ScriptedCi) -> tuple[FlowContext, StageResult]:
    ctx.stage_results["calibrate"] = stopped
    restored = FlowContext.from_dict(json.loads(json.dumps(ctx.to_dict())))
    resumed, record = stage5_merged_head_gate(restored, ci.seams())
    assert resumed is not None and resumed.payload["review_restart"] is True
    assert record["head_sha"] == FINAL and ci.probed == [FINAL]
    return restored, resumed


@pytest.mark.parametrize(("pushed", "sentence"), [(True, COMMITS_ON_HEAD), (False, NO_COMMIT_ON_HEAD)])
def test_a_fix_review_rejected_after_a_resume_withdraws_with_a_comment_that_is_true_for_the_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pushed: bool, sentence: str
) -> None:
    ctx, ci = _deferred(tmp_path, monkeypatch, "failed")
    record_diff_gate(ctx, DiffGate(True, APPROVED, FINGERPRINT, "main"))
    failed_step = {"failed_steps": ["Run tests"], "duration_seconds": 40.0, "timing_gate": False}
    seams = dataclasses.replace(
        ci.seams(),
        detail_lookup=lambda check: {"name": check["name"], **failed_step},
        baseline=BaselineSeams(target_head=lambda: None),
    )
    stopped, _ = _settle_deferred_head(ctx, seams, pushed=pushed)
    assert stopped is not None and stopped.payload["scoped_restart"] is True and ci.posted == []

    restored, resumed = _resumed_stop(ctx, stopped, ci)
    assert resumed.payload["scoped_restart"] is True and resumed.payload["calibration_pushed"] is pushed
    posted = _posted_comments(monkeypatch)
    rejected = StageResult(stage=FlowStage.REVIEW, status=StageStatus.HALTED_FOR_HUMAN)
    result = calibrate_with_review_restart(
        restored, lambda stage: resumed if stage == FlowStage.CALIBRATE else rejected, lambda _stage, _result: None
    )
    assert result is rejected
    assert len(posted) == 1 and sentence in posted[0]
    assert ({COMMITS_ON_HEAD, NO_COMMIT_ON_HEAD} - {sentence}).pop() not in posted[0]


@pytest.mark.parametrize(("recorded_head", "outcome"), [(FINAL, ALREADY_PUSHED), (MERGED, "nothing calibrated")])
def test_a_resumed_restart_takes_the_pushed_mark_only_from_the_calibrate_result_of_its_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorded_head: str, outcome: str
) -> None:
    ctx, ci = _deferred(tmp_path, monkeypatch, "failed")
    stopped, _ = _settle_deferred_head(ctx, ci.seams(), pushed=True)
    assert stopped is not None and stopped.payload["consensus_withdrawal"]["merged_head"] == FINAL
    stopped.payload["merged_head_ci"] = {**stopped.payload["merged_head_ci"], "head_sha": recorded_head}

    restored, resumed = _resumed_stop(ctx, stopped, ci)
    assert resumed.payload.get("calibration_pushed") is (True if recorded_head == FINAL else None)
    review = StageResult(stage=FlowStage.REVIEW, status=StageStatus.APPROVED)
    result = calibrate_with_review_restart(
        restored, lambda stage: resumed if stage == FlowStage.CALIBRATE else review, lambda _stage, _result: None
    )
    assert result.status == StageStatus.FAILED
    assert str(result.error).endswith(f"review restarts (last head {FINAL}); {outcome}.")
