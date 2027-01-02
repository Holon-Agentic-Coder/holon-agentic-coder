from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.calibrate_sync import _MERGED_FOLLOW_UP_ATTR
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.review import merged_head_routing, timing_gate_block
from sandbox_executor.flow.review.approval_gates import GREEN, DiffGate, pipeline_gate_of, record_diff_gate
from sandbox_executor.flow.review.ci_failure_routing import _reruns_spent, baseline_block_of
from sandbox_executor.flow.review.consensus_withdrawal import WithdrawalSeams, withdrawn_consensus_of
from sandbox_executor.flow.review.delta_review import delta_state_of
from sandbox_executor.flow.review.main_baseline_guard import BaselineSeams
from sandbox_executor.flow.review.merged_head_gate import MergedHeadSeams
from sandbox_executor.flow.review.merged_head_resume import pending_scoped_restart
from sandbox_executor.flow.review.merged_head_routing import (
    _judge_red_timing_gate,
    refuse_calibration,
    route_merged_head_failure,
)
from sandbox_executor.flow.review.timing_gate_block import _TIMING_STOP_KEY
from sandbox_executor.flow.review_restart import stage5_merged_head_gate
from sandbox_executor.flow.stages.stage5_waiting_ledger import _waiting_ledger_goes_out
from sandbox_executor.ledger import read_merged_rows

from tests.flow.review.test_timing_gate_block import (
    JOB,
    OWN,
    ROLLUP,
    RUN_ID,
    TOUCHING_PATHS,
    TimedRunOnGitHub,
    branch_changing,
    job_log,
    red_job,
    relative_error,
)

BRANCH = "I-1-x/P-1-A/E-1-A/_"
APPROVED, MERGED = "a" * 40, "b" * 40
START = "2026-11-26T00:00:00Z"
TIMING, TEST_STEP = ["CI Timing Gate (fast)"], ["Run tests"]


def _check(conclusion: str) -> dict[str, Any]:
    return {"check_run_id": 1, "name": "unit", "status": "completed", "conclusion": conclusion, "run_id": "11"}


class Fakes:
    def __init__(self, *polls: list[dict[str, Any]], steps: list[str] = TIMING) -> None:
        self.polls, self.steps = list(polls), steps
        self.reruns: list[str] = []
        self.comments: list[str] = []
        self.now = 0.0

    def probe(self, _sha: str) -> list[dict[str, Any]]:
        return self.polls.pop(0) if len(self.polls) > 1 else self.polls[0]

    def rerun(self, run_id: str) -> bool:
        self.reruns.append(run_id)
        return True

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def detail(self, check: dict[str, Any]) -> dict[str, Any]:
        gate = all(s.startswith("CI Timing Gate") for s in self.steps)
        return {"name": check["name"], "failed_steps": self.steps, "duration_seconds": 400.0, "timing_gate": gate}

    def seams(self) -> MergedHeadSeams:
        return MergedHeadSeams(
            policy=CiWaitPolicy(60.0, clock=lambda: self.now, sleep=self.sleep),
            probe=self.probe,
            rerun_dispatcher=self.rerun,
            registration_timeout=0,
            head_reader=lambda: MERGED,
            bookkeeping_move=lambda _a, _h: False,
            withdrawal=WithdrawalSeams(
                lambda _pr: list(self.comments), lambda _p, body: self.comments.append(body) or True
            ),
            detail_lookup=self.detail,
            slowest_lookup=lambda _check: [("tests/test_slow.py::test_x", 90.0)],
        )


def _ctx(tmp_path: Path, diff_gate: bool = True) -> FlowContext:
    (tmp_path / "holon-knowledge" / "ledger").mkdir(parents=True, exist_ok=True)
    ctx = FlowContext(repo_dir=str(tmp_path), execution_branch=BRANCH, agent="a", model="m")
    consensus = {"approved": True, "target_commit": APPROVED, "pr_number": 7}
    ctx.stage_results["review"] = StageResult(
        stage=FlowStage.REVIEW, status=StageStatus.APPROVED, payload={"consensus": consensus}
    )
    ctx.review_iterations_done = 4
    delta_state_of(ctx).update(last_critical=False)
    if diff_gate:
        record_diff_gate(ctx, DiffGate(True, MERGED))
    return ctx


def _red(**extra: Any) -> dict[str, Any]:
    run = {"run_id": "11", "check_run_id": 1, "name": "unit", "conclusion": "failure"}
    return {"state": "failed", "head_sha": MERGED, "runs": [run], "reruns": [], "reason": "", **extra}


def _rows(tmp_path: Path, label: str) -> list[dict[str, Any]]:
    rows = read_merged_rows(str(tmp_path / "holon-knowledge" / "ledger" / "executions.jsonl"))
    return [row for row in rows if label in row.get("labels", [])]


def test_noise_is_rerun_once_and_a_green_repoll_calibrates_without_a_withdrawal(tmp_path: Path) -> None:
    ctx, fakes = _ctx(tmp_path), Fakes([_check("success")])
    stopped, record = route_merged_head_failure(ctx, START, _red(), fakes.seams())
    assert stopped is None and record["state"] == "passed"
    assert fakes.reruns == ["11"] and fakes.comments == []
    assert _rows(tmp_path, "consensus-withdrawn") == [] and withdrawn_consensus_of(ctx) is None
    gate = pipeline_gate_of(ctx)
    assert gate is not None and gate.state == GREEN and gate.head_sha == MERGED
    assert [r["ci_failure_routing"]["decision"] for r in _rows(tmp_path, "ci-failure-routing")] == ["rerun"]


def test_noise_still_red_after_its_rerun_restarts_stage4_scoped_with_the_timing_finding(tmp_path: Path) -> None:
    ctx, fakes = _ctx(tmp_path), Fakes([_check("failure")])
    stopped, _ = route_merged_head_failure(ctx, START, _red(), fakes.seams())
    assert stopped is not None and stopped.status == StageStatus.SKIPPED
    assert stopped.payload["review_restart"] is True and stopped.payload["scoped_restart"] is True
    assert fakes.reruns == ["11"] and fakes.comments == []
    (finding,) = ctx.carried_review_findings
    assert finding["id"] == "FIND-CI-000" and "tests/test_slow.py::test_x" in finding["summary"]


def test_a_defect_restarts_stage4_scoped_keeping_the_diff_approval(tmp_path: Path) -> None:
    ctx, fakes = _ctx(tmp_path), Fakes([_check("failure")], steps=TEST_STEP)
    stopped, _ = route_merged_head_failure(ctx, START, _red(), fakes.seams())
    assert stopped is not None and stopped.payload["scoped_restart"] is True
    assert fakes.reruns == [] and fakes.comments == [] and _rows(tmp_path, "consensus-withdrawn") == []
    assert withdrawn_consensus_of(ctx) is None
    assert ctx.review_iterations_done == 0
    (finding,) = ctx.carried_review_findings
    assert finding["id"] == "FIND-CI-000" and "unit" in finding["summary"]
    defect = pending_scoped_restart(ctx)
    assert defect is not None and defect["classification"] == "defect" and defect["head_sha"] == MERGED
    assert defect["approved_head"] == APPROVED and stopped.payload["approved_head"] == APPROVED
    assert ctx.stage_results["review"].payload["consensus"]["approved"] is False
    assert delta_state_of(ctx)["anchor_head"] == MERGED and delta_state_of(ctx)["last_reviewed_head"] == MERGED
    pipeline = pipeline_gate_of(ctx)
    assert pipeline is not None and pipeline.classification == "defect"


def test_a_defect_at_the_restart_cap_withdraws_saying_the_flow_stopped(tmp_path: Path) -> None:
    ctx, fakes = _ctx(tmp_path), Fakes([_check("failure")], steps=TEST_STEP)
    ctx.merged_head_restart_allowed = False
    stopped, _ = route_merged_head_failure(ctx, START, _red(), fakes.seams())
    assert stopped is not None and "scoped_restart" not in stopped.payload
    withdrawal = stopped.payload["consensus_withdrawal"]
    assert withdrawal["review_restarted"] is False and withdrawn_consensus_of(ctx) is not None
    assert len(fakes.comments) == 1 and "restart cap was reached" in fakes.comments[0]
    assert len(_rows(tmp_path, "consensus-withdrawn")) == 1 and pending_scoped_restart(ctx) is None


def test_noise_still_red_at_the_restart_cap_withdraws(tmp_path: Path) -> None:
    ctx, fakes = _ctx(tmp_path), Fakes([_check("failure")])
    ctx.merged_head_restart_allowed = False
    stopped, _ = route_merged_head_failure(ctx, START, _red(), fakes.seams())
    assert stopped is not None and stopped.payload["consensus_withdrawal"]["review_restarted"] is False
    assert fakes.reruns == ["11"] and len(fakes.comments) == 1


def test_a_changed_reviewable_diff_still_withdraws(tmp_path: Path) -> None:
    ctx, fakes = _ctx(tmp_path), Fakes([_check("failure")])
    record = {**_red(), "runs": [], "withdrawal_reason": "PR-own change changed since approval"}
    stopped, _ = route_merged_head_failure(ctx, START, record, fakes.seams())
    assert stopped is not None and "consensus_withdrawal" in stopped.payload
    assert "scoped_restart" not in stopped.payload and fakes.reruns == []
    assert withdrawn_consensus_of(ctx) is not None and len(fakes.comments) == 1


def test_a_diff_gate_that_does_not_hold_withdraws(tmp_path: Path) -> None:
    ctx, fakes = _ctx(tmp_path, diff_gate=False), Fakes([_check("failure")])
    stopped, _ = route_merged_head_failure(ctx, START, _red(), fakes.seams())
    assert stopped is not None and stopped.payload["consensus_withdrawal"]["merged_head"] == MERGED
    assert fakes.reruns == [] and len(_rows(tmp_path, "consensus-withdrawn")) == 1


def test_the_rerun_budget_survives_a_checkpoint_round_trip(tmp_path: Path) -> None:
    ctx, fakes = _ctx(tmp_path), Fakes([_check("success")])
    route_merged_head_failure(ctx, START, _red(), fakes.seams())
    restored = FlowContext.from_dict(ctx.to_dict())
    assert _reruns_spent(restored, MERGED, "11") == 1
    stopped, _ = route_merged_head_failure(restored, START, _red(), Fakes([_check("failure")]).seams())
    assert stopped is not None and stopped.payload["scoped_restart"] is True


def test_a_partial_rerun_dispatch_is_counted_only_after_the_resolve_routing_is_recorded(tmp_path: Path) -> None:
    ctx, fakes = _ctx(tmp_path), Fakes([_check("failure")])
    fakes.rerun = lambda run_id: fakes.reruns.append(run_id) or run_id == "11"  # type: ignore[method-assign]
    second = {"run_id": "12", "check_run_id": 2, "name": "lint", "conclusion": "failure"}
    record = {**_red(), "runs": [*_red()["runs"], second]}
    stopped, retried = route_merged_head_failure(ctx, START, record, fakes.seams())
    assert stopped is not None and stopped.payload["scoped_restart"] is True and retried["state"] == "failed"
    assert fakes.reruns == ["11", "12"]
    (row,) = _rows(tmp_path, "ci-failure-routing")
    assert row["ci_failure_routing"]["decision"] == "resolve" and row["ci_failure_routing"]["reruns"] == 0
    assert _reruns_spent(ctx, MERGED, "11") == 1 and _reruns_spent(ctx, MERGED, "12") == 0


def test_an_unsettled_repoll_after_the_rerun_fails_stage5_closed(tmp_path: Path) -> None:
    ctx, fakes = _ctx(tmp_path), Fakes([{**_check(""), "status": "in_progress"}])
    stopped, record = route_merged_head_failure(ctx, START, _red(), fakes.seams())
    assert stopped is not None and stopped.status == StageStatus.FAILED and record["state"] == "pending"
    assert withdrawn_consensus_of(ctx) is None and pending_scoped_restart(ctx) is None


def test_a_resumed_stage5_restarts_the_pending_scoped_restart(tmp_path: Path) -> None:
    ctx, fakes = _ctx(tmp_path), Fakes([_check("failure")], steps=TEST_STEP)
    route_merged_head_failure(ctx, START, _red(), fakes.seams())
    restored = FlowContext.from_dict(ctx.to_dict())
    stopped, record = stage5_merged_head_gate(restored, fakes.seams())
    assert stopped is not None and stopped.payload["scoped_restart"] is True and record["head_sha"] == MERGED
    assert fakes.reruns == [] and fakes.comments == []
    assert stopped.payload["approved_head"] == APPROVED


def _baseline(conclusion: str = "failure", pr_paths: tuple[str, ...] = ("pkg/own_change.py",)) -> BaselineSeams:
    target = [{"name": "unit", "status": "completed", "conclusion": conclusion, "run_id": "21"}]
    return BaselineSeams(
        target_head=lambda: "c" * 40,
        probe=lambda _sha: target,
        failing_paths=lambda _run_id: ("pkg/tests/test_sample.py",),
        changed_paths=lambda _target, _head: pr_paths,
    )


def _baseline_never_read(*_args: Any) -> None:
    raise AssertionError("the baseline was read although the failure was not about to reach the resolver")


NEVER_READ = BaselineSeams(
    target_head=_baseline_never_read,
    probe=_baseline_never_read,
    failing_paths=_baseline_never_read,
    changed_paths=_baseline_never_read,
)
PR_OWNED = ("pkg/own_change.py", "pkg/tests/test_sample.py")


def _never_withdrawn(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
    raise AssertionError("the consensus was withdrawn for a failure inherited from the target branch")


def _route_under_baseline(ctx: FlowContext, fakes: Fakes, baseline: BaselineSeams, **withdraw: Any) -> Any:
    seams = replace(fakes.seams(), baseline=baseline)
    stopped, record = route_merged_head_failure(ctx, START, _red(), seams, **withdraw)
    assert (stopped is None) == (record["state"] == "passed")
    assert stopped is None or stopped.payload["merged_head_ci"] == record
    return stopped, record


def _routings(tmp_path: Path) -> list[tuple[str, str]]:
    routings = [row["ci_failure_routing"] for row in _rows(tmp_path, "ci-failure-routing")]
    return [(routing["classification"], routing["decision"]) for routing in routings]


@pytest.mark.parametrize("restart_allowed", [True, False], ids=["restart allowed", "at the restart cap"])
def test_an_inherited_defect_refuses_calibration_and_keeps_the_consensus(tmp_path: Path, restart_allowed: bool) -> None:
    ctx, fakes = _ctx(tmp_path), Fakes([_check("failure")], steps=TEST_STEP)
    ctx.merged_head_restart_allowed = restart_allowed
    stopped, record = _route_under_baseline(ctx, fakes, _baseline(), withdraw=_never_withdrawn)

    assert stopped is not None and stopped.status == StageStatus.FAILED
    assert record["blocked_on"] == "main-baseline-failing"
    assert record["main_baseline"]["failing_paths"] == ["pkg/tests/test_sample.py"]
    assert record["main_baseline"]["target_sha"] == "c" * 40
    assert record["reason"] == record["main_baseline"]["reason"] and record["reason"] in stopped.error
    assert "nothing was calibrated or pushed" in stopped.error
    assert _routings(tmp_path) == [("main-baseline-failing", "block")]
    assert fakes.reruns == [] and fakes.comments == [] and _rows(tmp_path, "consensus-withdrawn") == []
    assert withdrawn_consensus_of(ctx) is None and pending_scoped_restart(ctx) is None
    assert ctx.review_iterations_done == 4 and not ctx.carried_review_findings
    assert ctx.stage_results["review"].payload["consensus"]["approved"] is True
    gate = pipeline_gate_of(ctx)
    assert gate is not None and (gate.state, gate.head_sha) == ("red", MERGED)
    assert gate.classification == "main-baseline-failing"


def test_noise_still_red_after_its_rerun_is_blocked_when_the_target_has_the_same_failure(tmp_path: Path) -> None:
    ctx, fakes = _ctx(tmp_path), Fakes([_check("failure")])
    stopped, record = _route_under_baseline(ctx, fakes, _baseline(), withdraw=_never_withdrawn)
    assert stopped is not None and stopped.status == StageStatus.FAILED
    assert record["blocked_on"] == "main-baseline-failing" and record["state"] == "failed"
    assert fakes.reruns == ["11"] and fakes.comments == [] and pending_scoped_restart(ctx) is None
    assert [decision for _, decision in _routings(tmp_path)] == ["rerun", "block"]
    assert _reruns_spent(ctx, MERGED, "11") == 1


def test_a_noise_rerun_that_turns_green_never_reads_the_baseline(tmp_path: Path) -> None:
    ctx, fakes = _ctx(tmp_path), Fakes([_check("success")])
    stopped, record = _route_under_baseline(ctx, fakes, NEVER_READ)
    assert stopped is None and record["state"] == "passed" and "blocked_on" not in record


def test_a_failure_at_a_path_of_the_pr_diff_keeps_the_scoped_restart(tmp_path: Path) -> None:
    ctx, fakes = _ctx(tmp_path), Fakes([_check("failure")], steps=TEST_STEP)
    stopped, record = _route_under_baseline(ctx, fakes, _baseline(pr_paths=PR_OWNED))
    assert stopped is not None and stopped.payload["scoped_restart"] is True and "blocked_on" not in record
    assert _routings(tmp_path) == [("defect", "resolve")]
    (finding,) = ctx.carried_review_findings
    assert finding["id"] == "FIND-CI-000"


def test_a_failure_on_a_green_target_keeps_the_scoped_restart(tmp_path: Path) -> None:
    ctx, fakes = _ctx(tmp_path), Fakes([_check("failure")], steps=TEST_STEP)
    stopped, record = _route_under_baseline(ctx, fakes, _baseline("success", pr_paths=PR_OWNED))
    assert stopped is not None and stopped.payload["scoped_restart"] is True and "blocked_on" not in record
    assert _routings(tmp_path) == [("defect", "resolve")]


def test_stage5_calibrates_without_a_restart_when_the_off_slice_flake_is_green_after_its_rerun(tmp_path: Path) -> None:
    ctx, fakes = _ctx(tmp_path), Fakes([_check("success")], steps=TEST_STEP)
    stopped, record = _route_under_baseline(ctx, fakes, _baseline("success"), withdraw=_never_withdrawn)
    assert stopped is None and record["state"] == "passed"
    assert fakes.reruns == ["11"] and fakes.comments == [] and pending_scoped_restart(ctx) is None
    assert _routings(tmp_path) == [("noise_off_slice", "rerun")]
    assert _reruns_spent(ctx, MERGED, "11") == 1
    assert any("off-slice flake" in line and "pkg/tests/test_sample.py" in line for line in ctx.logs)
    gate = pipeline_gate_of(ctx)
    assert gate is not None and gate.state == GREEN and gate.head_sha == MERGED


def test_stage5_restarts_review_when_the_off_slice_flake_is_still_red_after_its_rerun(tmp_path: Path) -> None:
    ctx, fakes = _ctx(tmp_path), Fakes([_check("failure")], steps=TEST_STEP)
    stopped, record = _route_under_baseline(ctx, fakes, _baseline("success"))
    assert stopped is not None and stopped.payload["scoped_restart"] is True and "blocked_on" not in record
    assert fakes.reruns == ["11"] and _reruns_spent(ctx, MERGED, "11") == 1
    assert _routings(tmp_path) == [("noise_off_slice", "rerun"), ("noise_off_slice", "resolve")]
    (finding,) = ctx.carried_review_findings
    assert finding["id"] == "FIND-CI-000" and "unit" in finding["summary"]


def test_a_block_is_judged_anew_so_a_later_pr_owned_failure_at_the_cap_withdraws(tmp_path: Path) -> None:
    ctx, fakes = _ctx(tmp_path), Fakes([_check("failure")], steps=TEST_STEP)
    ctx.merged_head_restart_allowed = False
    blocked, _ = _route_under_baseline(ctx, fakes, _baseline(), withdraw=_never_withdrawn)
    assert blocked is not None and blocked.status == StageStatus.FAILED and withdrawn_consensus_of(ctx) is None

    stopped, _ = _route_under_baseline(ctx, fakes, _baseline(pr_paths=PR_OWNED))
    assert stopped is not None and stopped.payload["consensus_withdrawal"]["review_restarted"] is False
    assert withdrawn_consensus_of(ctx) is not None and len(fakes.comments) == 1
    assert len(_rows(tmp_path, "consensus-withdrawn")) == 1


def test_a_diff_gate_that_does_not_hold_withdraws_without_reading_the_baseline(tmp_path: Path) -> None:
    ctx, fakes = _ctx(tmp_path, diff_gate=False), Fakes([_check("failure")], steps=TEST_STEP)
    stopped, _ = _route_under_baseline(ctx, fakes, NEVER_READ)
    assert stopped is not None and stopped.payload["consensus_withdrawal"]["merged_head"] == MERGED
    assert len(_rows(tmp_path, "consensus-withdrawn")) == 1 and _routings(tmp_path) == []


def _kept(_context: FlowContext, record: dict[str, Any], *_args: Any, **_kwargs: Any) -> dict[str, Any]:
    kept = {"merged_head": record["head_sha"], "approved_head": APPROVED, "review_restarted": False}
    return {**kept, "withdrawn": False, "reason": "main-baseline-failing"}


def _kept_consensus_refuses_calibration(ctx: FlowContext, stopped: Any, record: dict[str, Any]) -> None:
    assert (
        stopped is not None
        and stopped.status == StageStatus.FAILED
        and not (stopped.stage == FlowStage.CALIBRATE and stopped.payload.get("review_restart"))
    )
    assert "review_restart" not in stopped.payload
    assert record["blocked_on"] == "main-baseline-failing" and record["consensus_withdrawal"]["withdrawn"] is False
    assert "the consensus was kept: main-baseline-failing" in stopped.error
    assert "nothing was calibrated or pushed" in stopped.error
    assert withdrawn_consensus_of(ctx) is None and pending_scoped_restart(ctx) is None
    assert ctx.review_iterations_done == 4


def test_a_consensus_the_withdrawal_keeps_at_the_restart_cap_refuses_calibration_without_a_restart(
    tmp_path: Path,
) -> None:
    ctx, fakes = _ctx(tmp_path), Fakes([_check("failure")], steps=TEST_STEP)
    ctx.merged_head_restart_allowed = False
    stopped, record = _route_under_baseline(ctx, fakes, _baseline(pr_paths=PR_OWNED), withdraw=_kept)
    _kept_consensus_refuses_calibration(ctx, stopped, record)


def test_a_consensus_the_withdrawal_keeps_for_an_unheld_diff_gate_refuses_calibration_without_a_restart(
    tmp_path: Path,
) -> None:
    ctx, fakes = _ctx(tmp_path, diff_gate=False), Fakes([_check("failure")], steps=TEST_STEP)
    stopped, record = _route_under_baseline(ctx, fakes, NEVER_READ, withdraw=_kept)
    _kept_consensus_refuses_calibration(ctx, stopped, record)


DOCS = "docs (ubuntu-latest)"
STEPS_BY_NAME = {JOB: TIMING, ROLLUP: TIMING, DOCS: TEST_STEP}


class _MergedHead:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *changed: str) -> None:
        _, self.head = branch_changing(tmp_path, OWN, *changed)
        self.ctx = _ctx(tmp_path)
        record_diff_gate(self.ctx, DiffGate(True, self.head))
        self.github = TimedRunOnGitHub()
        monkeypatch.setattr(timing_gate_block, "_gh_reader", lambda *_args: self.github)
        self.fakes = Fakes([])
        self.unread_after_rerun = 0
        self.baseline = BaselineSeams(target_head=lambda: None)

    def _check(self, name: str) -> dict[str, Any]:
        run_id = "78" if name == DOCS else RUN_ID
        return {**_check("failure"), "name": name, "check_run_id": len(name), "run_id": run_id}

    def _detail(self, check: dict[str, Any]) -> dict[str, Any] | None:
        if self.unread_after_rerun and self.fakes.reruns:
            self.unread_after_rerun -= 1
            return None
        steps = STEPS_BY_NAME[check["name"]]
        return {"name": check["name"], "failed_steps": steps, "duration_seconds": 1.0, "timing_gate": steps == TIMING}

    def judge(self, *red: str, after: tuple[str, ...] | None = None, **withdraw: Any) -> tuple[Any, dict[str, Any]]:
        self.fakes.polls = [[self._check(name) for name in after or red]]
        seams = replace(self.fakes.seams(), baseline=self.baseline, detail_lookup=self._detail)
        record = _red(head_sha=self.head, runs=[self._check(name) for name in red])
        return route_merged_head_failure(self.ctx, START, record, seams, **withdraw)

    def finding(self) -> str:
        (finding,) = self.ctx.carried_review_findings
        return finding["summary"]


@pytest.mark.parametrize("restart_allowed", [True, False], ids=["restart allowed", "at the restart cap"])
def test_an_untouched_timing_gate_still_red_refuses_calibration_and_keeps_the_consensus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restart_allowed: bool
) -> None:
    merged = _MergedHead(tmp_path, monkeypatch)
    merged.ctx.merged_head_restart_allowed = restart_allowed
    stopped, record = merged.judge(JOB, withdraw=_never_withdrawn)
    assert stopped is not None and stopped.status == StageStatus.FAILED and stopped.payload["merged_head_ci"] == record
    assert f"{JOB} (last two runs 1380 s and 1328 s, limit 1200 s)" in record["reason"]
    assert "--from-stage calibrate`" in record["reason"] and f"`gh run rerun {RUN_ID} --failed`" in record["reason"]
    assert record["blocked_on"] == record["reason"] and record["reason"] in stopped.error
    assert "nothing was calibrated or pushed" in stopped.error
    assert merged.fakes.reruns == [RUN_ID] and _routings(tmp_path) == [
        ("noise_timing", "rerun"),
        ("noise_timing", "block"),
    ]
    assert withdrawn_consensus_of(merged.ctx) is None and pending_scoped_restart(merged.ctx) is None
    assert merged.ctx.review_iterations_done == 4 and not merged.ctx.carried_review_findings
    assert merged.ctx.stage_results["review"].payload["consensus"]["approved"] is True
    routing = _rows(tmp_path, "ci-failure-routing")[-1]["ci_failure_routing"]
    assert routing["reason"] == record["reason"] and baseline_block_of(merged.ctx, merged.head) is None


STAYS_LOCAL = "ledger commits not pushed yet stay local until the next push"


def test_only_a_stop_on_an_untouched_timing_gate_keeps_the_waiting_ledger_commits_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    merged = _MergedHead(tmp_path / "untouched", monkeypatch)
    stopped, record = merged.judge(JOB)
    assert record[_TIMING_STOP_KEY] is True
    assert _waiting_ledger_goes_out(merged.ctx, stopped) is False
    assert STAYS_LOCAL in merged.ctx.logs[-1]

    of_target, ctx = _baseline(), _ctx(tmp_path / "target")
    stopped, record = _route_under_baseline(ctx, Fakes([_check("failure")], steps=TEST_STEP), of_target)
    assert record["blocked_on"] == "main-baseline-failing" and _TIMING_STOP_KEY not in record
    assert _waiting_ledger_goes_out(ctx, stopped) is True

    touched = _MergedHead(tmp_path / "touched", monkeypatch, TOUCHING_PATHS["conftest"])
    stopped, _ = touched.judge(JOB)
    assert stopped.payload["review_restart"] is True
    assert _waiting_ledger_goes_out(touched.ctx, stopped) is True


@pytest.mark.parametrize(
    "result",
    [
        None,
        StageResult(FlowStage.CALIBRATE, StageStatus.FAILED, error="the target branch conflicts"),
        StageResult(FlowStage.CALIBRATE, StageStatus.SUCCESS, payload={"merged_head_ci": {"state": "passed"}}),
        StageResult(FlowStage.CALIBRATE, StageStatus.SUCCESS, payload={"merged_head_ci": None}),
        StageResult(FlowStage.CALIBRATE, StageStatus.FAILED, payload={"merged_head_ci": "damaged"}),
    ],
    ids=["raised", "conflict", "success", "no-record", "record-of-another-shape"],
)
def test_every_other_end_of_stage5_lets_the_waiting_ledger_commits_out(
    tmp_path: Path, result: StageResult | None
) -> None:
    ctx = _ctx(tmp_path)
    assert _waiting_ledger_goes_out(ctx, result) is True and ctx.logs == []
    setattr(ctx, _MERGED_FOLLOW_UP_ATTR, {"pr_number": 7})
    assert _waiting_ledger_goes_out(ctx, result) is False and ctx.logs == []


def test_a_touched_timing_gate_still_red_restarts_the_review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    merged = _MergedHead(tmp_path, monkeypatch, TOUCHING_PATHS["imported-module"])
    stopped, record = merged.judge(JOB)
    assert stopped is not None and stopped.payload["scoped_restart"] is True and "blocked_on" not in record
    assert JOB in merged.finding() and "timing gate" in merged.finding()


def test_only_the_touched_of_two_red_gates_is_carried_into_the_restarted_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    merged = _MergedHead(tmp_path, monkeypatch, "pkg/tests/test_other.py")
    grown = job_log(relative_error(1328, "`tests.test_other::test_y` new -> 300.0 s"))
    merged.github.jobs = {n: [red_job(job_id=n), red_job(ROLLUP, 10 + n)] for n in (1, 2)}
    merged.github.logs |= {"11": grown, "12": grown}
    stopped, record = merged.judge(JOB, ROLLUP)
    assert stopped is not None and stopped.payload["scoped_restart"] is True
    assert ROLLUP in merged.finding() and JOB not in merged.finding() and "timing gate" in merged.finding()
    assert [run["name"] for run in record["runs"]] == [JOB, ROLLUP]
    assert _routings(tmp_path)[-1] == ("noise_timing", "resolve")


@pytest.mark.parametrize("before", [(JOB, DOCS), (JOB,)], ids=["from-the-start", "only-after-the-rerun"])
def test_only_the_real_failure_beside_an_untouched_gate_is_carried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before: tuple[str, ...]
) -> None:
    merged = _MergedHead(tmp_path, monkeypatch)
    stopped, record = merged.judge(*before, after=(JOB, DOCS))
    assert stopped is not None and stopped.payload["scoped_restart"] is True
    assert DOCS in merged.finding() and JOB not in merged.finding()
    assert {run["name"] for run in record["runs"]} == {JOB, DOCS}
    routing = _rows(tmp_path, "ci-failure-routing")[-1]["ci_failure_routing"]
    assert (routing["classification"], routing["decision"], routing["run_ids"]) == ("defect", "resolve", ["78"])


def test_an_unreadable_gate_output_restarts_the_review_and_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    merged = _MergedHead(tmp_path, monkeypatch)
    merged.github.failing["log"] = 99
    stopped, _ = merged.judge(JOB)
    assert stopped is not None and stopped.payload["scoped_restart"] is True and JOB in merged.finding()
    assert any("the gate output could not be read" in line for line in merged.ctx.logs)


@pytest.mark.parametrize("unread", [1, 2], ids=["once", "twice"])
def test_a_test_result_that_is_not_there_after_the_rerun_is_read_once_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unread: int
) -> None:
    merged = _MergedHead(tmp_path, monkeypatch)
    merged.unread_after_rerun = unread
    stopped, record = merged.judge(JOB)
    assert stopped is not None and merged.fakes.reruns == [RUN_ID]
    logged = [line for line in merged.ctx.logs if "could not be read" in line]
    if unread == 1:
        assert stopped.status == StageStatus.FAILED and JOB in record["blocked_on"] and logged == []
    else:
        assert stopped.payload["scoped_restart"] is True and JOB in merged.finding() and len(logged) == 1
        assert f"the test result of {JOB} could not be read" in logged[0]


def test_a_timing_failure_of_the_target_branch_keeps_its_own_reason_in_stage5(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    merged = _MergedHead(tmp_path, monkeypatch)
    target = [{"name": ROLLUP, "status": "completed", "conclusion": "failure", "run_id": "21"}]
    merged.baseline = replace(_baseline(), probe=lambda _sha: target)
    _, record = merged.judge(ROLLUP, withdraw=_never_withdrawn)
    assert record["blocked_on"] == "main-baseline-failing" and merged.github.calls == []


def test_a_rerun_that_could_not_be_sent_restarts_the_review_without_judging_the_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    merged = _MergedHead(tmp_path, monkeypatch)
    monkeypatch.setattr(merged.fakes, "rerun", lambda _run_id: False)
    stopped, _ = merged.judge(JOB)
    assert stopped is not None and stopped.payload["scoped_restart"] is True and JOB in merged.finding()
    assert merged.github.calls == [] and _reruns_spent(merged.ctx, merged.head, RUN_ID) == 0


@pytest.mark.parametrize(
    ("checks", "steps"),
    [
        ([_check("failure")], TEST_STEP),
        ([_check("failure"), {**_check(""), "name": "slow", "status": "in_progress", "run_id": "12"}], TIMING),
        ([_check("success")], TIMING),
        (None, TIMING),
    ],
    ids=["real-failure", "check-still-running", "green", "unreadable"],
)
def test_the_deferred_wait_stays_unless_the_finished_checks_have_only_red_timing_gates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, checks: list[dict[str, Any]] | None, steps: list[str]
) -> None:
    fakes = Fakes([], steps=steps)
    monkeypatch.setattr(merged_head_routing, "gh_head_checks_probe", lambda *_args: lambda _sha: checks)
    monkeypatch.setattr(merged_head_routing, "gh_detail_lookup", lambda *_args: fakes.detail)
    monkeypatch.setattr(merged_head_routing, "route_merged_head_failure", lambda *_args: pytest.fail("routed"))
    gated = (None, {"state": "deferred", "head_sha": MERGED})
    assert _judge_red_timing_gate(_ctx(tmp_path), gated) is gated


@pytest.mark.parametrize("unread", [1, 2], ids=["once", "twice"])
@pytest.mark.parametrize(
    ("reader", "named"),
    [("gh_head_checks_probe", "the checks of the head"), ("gh_detail_lookup", "the test result of unit")],
    ids=["head-checks", "test-result"],
)
def test_a_failed_read_before_the_calibration_is_tried_once_more_and_then_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reader: str, named: str, unread: int
) -> None:
    ctx, fakes, routed = _ctx(tmp_path), Fakes([_check("failure")]), (object(), _red())
    readers = {"gh_head_checks_probe": fakes.probe, "gh_detail_lookup": fakes.detail}
    failed_reads: list[Any] = []

    def failing_first(asked: Any) -> Any:
        if len(failed_reads) < unread:
            return failed_reads.append(asked)
        return readers[reader](asked)

    for name, read in {**readers, reader: failing_first}.items():
        monkeypatch.setattr(merged_head_routing, name, lambda *_args, read=read: read)
    monkeypatch.setattr(merged_head_routing, "route_merged_head_failure", lambda *_args: routed)
    gated = (None, {"state": "deferred", "head_sha": MERGED})
    assert _judge_red_timing_gate(ctx, gated) == (routed if unread == 1 else gated)
    logged = [line for line in ctx.logs if "could not be read" in line]
    assert len(failed_reads) == unread and len(logged) == unread - 1
    assert all(f"{named} could not be read" in line for line in logged)


def test_refuse_calibration_keeps_already_pushed_wording_for_same_head(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    ctx.stage_results[FlowStage.CALIBRATE.value] = StageResult(
        FlowStage.CALIBRATE,
        StageStatus.FAILED,
        "2026-01-01T00:00:00Z",
        "2026-01-01T00:00:01Z",
        payload={"merged_head_ci": {"head_sha": MERGED}, "calibration_pushed": True},
        error="previous stop",
    )
    stopped = refuse_calibration(ctx, "2026-01-01T00:01:00Z", _red())
    assert stopped.status == StageStatus.FAILED
    assert stopped.payload["calibration_pushed"] is True
    assert "the calibration commits are already pushed" in str(stopped.error)
    assert "nothing was calibrated or pushed" not in str(stopped.error)


@pytest.mark.parametrize(
    "prior_payload",
    [
        None,
        {"merged_head_ci": {"head_sha": MERGED}, "calibration_pushed": False},
        {"merged_head_ci": {"head_sha": MERGED}},
        {"merged_head_ci": {"head_sha": "different-head"}, "calibration_pushed": True},
    ],
    ids=["no-prior-stage", "pushed-false", "pushed-absent", "different-head"],
)
def test_refuse_calibration_keeps_nothing_pushed_when_same_head_was_not_pushed(
    tmp_path: Path, prior_payload: dict[str, Any] | None
) -> None:
    ctx = _ctx(tmp_path)
    if prior_payload is not None:
        ctx.stage_results[FlowStage.CALIBRATE.value] = StageResult(
            FlowStage.CALIBRATE,
            StageStatus.FAILED,
            "2026-01-01T00:00:00Z",
            "2026-01-01T00:00:01Z",
            payload=prior_payload,
            error="previous stop",
        )
    stopped = refuse_calibration(ctx, "2026-01-01T00:01:00Z", _red())
    assert stopped.status == StageStatus.FAILED
    assert "calibration_pushed" not in stopped.payload
    assert "nothing was calibrated or pushed" in str(stopped.error)
    assert "the calibration commits are already pushed" not in str(stopped.error)
