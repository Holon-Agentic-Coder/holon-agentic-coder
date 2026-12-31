from __future__ import annotations

import contextlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.budgets import StageTimer
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.github.ci_policy import local_tests_ci_status, summarise_ci_checks
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy, CiWaitResult
from sandbox_executor.flow.review import timing_gate_block
from sandbox_executor.flow.review.approval_fingerprint import is_bookkeeping_only_move
from sandbox_executor.flow.review.ci_failure_routing import (
    BLOCK,
    DEFECT,
    NOISE_CANCELLED,
    NOISE_INFRA,
    NOISE_TIMING,
    RERUN,
    RESOLVE,
    _last_routing,
    _reruns_spent,
    note_rerun,
)
from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs, inspect_ci
from sandbox_executor.flow.review.ci_noise_rerun import defect_check_names, rerun_noise_once
from sandbox_executor.flow.review.ci_outcome import describe_ci_outcome
from sandbox_executor.flow.review.main_baseline_guard import BaselineSeams
from sandbox_executor.ledger import read_merged_rows

from tests.flow.github.fake_github import ci_check_row
from tests.flow.helpers import _git
from tests.flow.review.test_timing_gate_block import (
    JOB,
    OWN,
    RUN_ID,
    TOUCHING_PATHS,
    TimedRunOnGitHub,
    branch_changing,
)

HEAD = "a" * 40
LINK = "https://github.com/o/r/actions/runs/11/job/5"
RED = {
    "source": "github_cli",
    "all_passed": False,
    "passed": 0,
    "failed": 1,
    "pending": 0,
    "total": 1,
    "checks": [{"name": "test", "bucket": "fail", "state": "FAILURE", "link": LINK}],
}
GREEN = {
    "source": "github_cli",
    "all_passed": True,
    "passed": 1,
    "failed": 0,
    "pending": 0,
    "total": 1,
    "checks": [{"name": "test", "bucket": "pass", "state": "SUCCESS", "link": LINK}],
}
STEPS = {"test": ["Run tests"], "timing": ["CI Timing Gate (fast suite)"], "runner": ["Set up job"]}

type FailedSteps = list[str] | dict[str, list[str]]


class _TestGate:
    def __init__(self, tests_failed: bool = False) -> None:
        self.tests_failed = tests_failed

    def evidence(self, ci_status: dict[str, Any], dry_run: bool = False) -> tuple[float, bool]:
        del ci_status, dry_run
        return (0.0 if self.tests_failed else 1.0), self.tests_failed

    def needs_ci_registration(self) -> bool:
        return False


class _Ci:
    def __init__(self, after: dict[str, Any], ok: bool = True) -> None:
        self.after, self.ok, self.reruns = after, ok, []
        self.probe = lambda: dict(self.after if self.reruns and self.ok else RED)

    def rerun(self, run_id: str) -> bool:
        self.reruns.append(run_id)
        return self.ok


def _detail(steps: FailedSteps) -> Any:
    def lookup(check: dict[str, Any]) -> dict[str, Any]:
        failed = steps[check["name"]] if isinstance(steps, dict) else steps
        gate = all(step.startswith("CI Timing Gate") for step in failed)
        return {"name": check["name"], "failed_steps": failed, "duration_seconds": 1.0, "timing_gate": gate}

    return lookup


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _inputs(ci: _Ci, steps: FailedSteps | None = None, **kwargs: Any) -> CiInspectionInputs:
    clock = _Clock()
    base: dict[str, Any] = {
        "repo_dir": "/repo",
        "review_target": "feature",
        "proxy_env": {},
        "github": SimpleNamespace(available=True),
        "test_gate": _TestGate(),
        "ci_policy": CiWaitPolicy(60.0, 1.0, clock=clock, sleep=clock.sleep),
        "probe_ci": ci.probe,
        "wait_registration": lambda *_a, **_kw: None,
        "pr_allowed": True,
        "ci_registration_timeout": 30.0,
        "ci_poll_interval": 1.0,
        "clock": clock,
        "sleep": clock.sleep,
        "detail_lookup": _detail(steps or ["CI Timing Gate (fast suite)"]),
        "rerun_failed": ci.rerun,
    }
    return CiInspectionInputs(**{**base, **kwargs})


def _ctx(tmp_path: Path) -> FlowContext:
    (tmp_path / "holon-knowledge" / "ledger").mkdir(parents=True, exist_ok=True)
    return FlowContext(repo_dir=str(tmp_path), execution_branch="I-1-x/P-1-A/E-1-A/_", agent="a", model="m")


def test_a_timing_failure_after_a_clean_review_is_rerun_once_and_inspected_again(tmp_path: Path) -> None:
    ctx, ci = _ctx(tmp_path), _Ci(GREEN)
    inputs = _inputs(ci)
    after = rerun_noise_once(ctx, inputs, inspect_ci(inputs, ctx), HEAD)
    assert ci.reruns == ["11"]
    assert after.ci_green is True and not after.ci_finding
    assert _reruns_spent(ctx, HEAD, "11") == 1
    assert any("CI noise (timing gate)" in line and "the diff approval stands" in line for line in ctx.logs)


def test_noise_still_red_after_its_rerun_is_returned_red_and_the_budget_is_spent(tmp_path: Path) -> None:
    ctx, ci = _ctx(tmp_path), _Ci(RED)
    inputs = _inputs(ci)
    after = rerun_noise_once(ctx, inputs, inspect_ci(inputs, ctx), HEAD)
    assert ci.reruns == ["11"] and after.ci_green is False and after.ci_finding
    assert _last_routing(ctx) == {**(_last_routing(ctx) or {}), "classification": NOISE_TIMING, "decision": RESOLVE}
    assert any("still red after its rerun" in line for line in ctx.logs)
    again = rerun_noise_once(ctx, inputs, after, HEAD)
    assert ci.reruns == ["11"] and again is after
    assert _last_routing(ctx) == {**(_last_routing(ctx) or {}), "classification": NOISE_TIMING, "decision": RESOLVE}


def test_a_defect_is_never_rerun(tmp_path: Path) -> None:
    ctx, ci = _ctx(tmp_path), _Ci(GREEN)
    inputs = _inputs(ci, ["Run tests"])
    first = inspect_ci(inputs, ctx)
    assert rerun_noise_once(ctx, inputs, first, HEAD) is first
    assert ci.reruns == []
    assert (_last_routing(ctx) or {}).get("classification") == DEFECT


def test_a_reviewer_objection_local_test_failure_or_dry_run_never_reruns(tmp_path: Path) -> None:
    ctx, ci = _ctx(tmp_path), _Ci(GREEN)
    for flags in ({"reviewer_objected": True}, {"test_gate": _TestGate(True)}, {"effective_dry_run": True}):
        inputs = _inputs(ci, ["Run tests"], **flags)
        first = inspect_ci(inputs, ctx)
        assert rerun_noise_once(ctx, inputs, first, HEAD) is first
    assert rerun_noise_once(ctx, _inputs(ci), inspect_ci(_inputs(ci), ctx), None).ci_green is False
    assert ci.reruns == [] and _last_routing(ctx) is None


def test_a_failed_dispatch_falls_back_to_the_resolver(tmp_path: Path) -> None:
    ctx, ci = _ctx(tmp_path), _Ci(GREEN, ok=False)
    inputs = _inputs(ci)
    first = inspect_ci(inputs, ctx)
    assert rerun_noise_once(ctx, inputs, first, HEAD) is first
    assert (_last_routing(ctx) or {}).get("decision") == RESOLVE
    assert any("could not be dispatched" in line for line in ctx.logs)


def test_a_partial_dispatch_failure_records_no_inspected_rerun(tmp_path: Path) -> None:
    ctx, ci = _ctx(tmp_path), _Ci(GREEN)
    second = {
        "name": "lint",
        "bucket": "fail",
        "state": "FAILURE",
        "link": "https://github.com/o/r/actions/runs/12/job/6",
    }
    two_red = {**RED, "failed": 2, "total": 2, "checks": [*RED["checks"], second]}
    dispatched: list[str] = []

    def rerun(run_id: str) -> bool:
        dispatched.append(run_id)
        return run_id == "11"

    inputs = _inputs(ci, probe_ci=lambda: dict(two_red), rerun_failed=rerun)
    first = inspect_ci(inputs, ctx)
    assert rerun_noise_once(ctx, inputs, first, HEAD) is first
    assert dispatched == ["11", "12", "12", "12"] and _reruns_spent(ctx, HEAD, "11") == 1
    last = _last_routing(ctx) or {}
    assert last.get("decision") == RESOLVE and last.get("reruns") == 0
    assert "still red after" not in describe_ci_outcome(two_red, None, False, routing=last)


def test_the_rerun_start_wait_is_credited_to_the_iteration_timer(tmp_path: Path) -> None:
    credited: list[float] = []
    ctx, ci, timer = (
        _ctx(tmp_path),
        _Ci(GREEN),
        SimpleNamespace(credit=credited.append, marking_running_outside_budget_wait=contextlib.nullcontext),
    )
    probes = iter([RED, RED])
    inputs = _inputs(ci, iteration_timer=timer)
    first = inspect_ci(inputs, ctx)
    late = _inputs(ci, probe_ci=lambda: dict(next(probes, GREEN)), iteration_timer=timer, rerun_failed=ci.rerun)
    assert rerun_noise_once(ctx, late, first, HEAD).ci_green is True
    assert 10.0 in credited


def test_the_running_rerun_start_wait_leaves_the_iteration_time_left_and_is_credited_once(tmp_path: Path) -> None:
    ctx, ci = _ctx(tmp_path), _Ci(GREEN)
    first = inspect_ci(_inputs(ci), ctx)
    clock = _Clock()
    timer = StageTimer("review", 600.0, clock=clock)
    probes, left_while_polling = iter([RED, RED]), []

    def probe() -> dict[str, Any]:
        left_while_polling.append(timer.remaining())
        return dict(next(probes, GREEN))

    late = _inputs(ci, probe_ci=probe, iteration_timer=timer, clock=clock, sleep=clock.sleep, rerun_failed=ci.rerun)
    assert rerun_noise_once(ctx, late, first, HEAD).ci_green is True
    assert left_while_polling and set(left_while_polling) == {600.0}
    assert timer.credited_seconds == 10.0
    assert timer.elapsed() == 0.0


RED_UNIT = {**RED, "checks": [{**RED["checks"][0], "name": "unit"}]}
GREEN_UNIT = {**GREEN, "checks": [{**GREEN["checks"][0], "name": "unit"}]}
NOISE_OFF_SLICE = "noise_off_slice"
BLOCKED = {"classification": "main-baseline-failing", "decision": "block"}


def _baseline(target_conclusion: str = "failure", changed: tuple[str, ...] = ("pkg/own_change.py",)) -> BaselineSeams:
    target_checks = [{"name": "unit", "status": "completed", "conclusion": target_conclusion, "run_id": "21"}]
    return BaselineSeams(
        target_head=lambda: "b" * 40,
        probe=lambda _sha: target_checks,
        failing_paths=lambda _run_id: ("pkg/tests/test_sample.py",),
        changed_paths=lambda _target, _head: changed,
    )


def _never_read(*_args: Any) -> Any:
    raise AssertionError("the baseline was read for a failure the guard does not cover")


NEVER_READ = BaselineSeams(
    target_head=_never_read, probe=_never_read, failing_paths=_never_read, changed_paths=_never_read
)


def _routing_rows(tmp_path: Path) -> list[dict[str, Any]]:
    rows = read_merged_rows(str(tmp_path / "holon-knowledge" / "ledger" / "executions.jsonl"))
    return [row["ci_failure_routing"] for row in rows if "ci_failure_routing" in row]


def test_a_defect_inherited_from_the_target_is_blocked_and_not_sent_to_the_resolver(tmp_path: Path) -> None:
    ctx, ci = _ctx(tmp_path), _Ci(GREEN)
    inputs = _inputs(ci, ["Run tests"], probe_ci=lambda: dict(RED_UNIT))
    first = inspect_ci(inputs, ctx)
    after = rerun_noise_once(ctx, inputs, first, HEAD, baseline=_baseline())
    assert first.ci_finding and after == first._replace(ci_finding=False)
    assert after.ci_green is False and ci.reruns == []
    assert _last_routing(ctx) == {**(_last_routing(ctx) or {}), **BLOCKED}
    assert [(row["classification"], row["decision"]) for row in _routing_rows(tmp_path)] == [
        ("main-baseline-failing", "block")
    ]
    assert any("the resolver is not dispatched" in line for line in ctx.logs)
    assert not any("sent to the resolver" in line for line in ctx.logs)


def test_the_same_defect_on_a_green_target_keeps_its_finding_for_the_resolver(tmp_path: Path) -> None:
    ctx, ci = _ctx(tmp_path), _Ci(GREEN)
    inputs = _inputs(ci, ["Run tests"], probe_ci=lambda: dict(RED_UNIT))
    first = inspect_ci(inputs, ctx)
    pr_owned = _baseline("success", changed=("pkg/own_change.py", "pkg/tests/test_sample.py"))
    assert rerun_noise_once(ctx, inputs, first, HEAD, baseline=pr_owned) is first
    assert first.ci_finding
    assert _last_routing(ctx) == {**(_last_routing(ctx) or {}), "classification": DEFECT, "decision": RESOLVE}
    assert any("sent to the resolver" in line for line in ctx.logs)


def test_a_lone_defect_off_the_slice_on_a_green_target_is_rerun_once_and_inspected_again(tmp_path: Path) -> None:
    ctx, ci = _ctx(tmp_path), _Ci(GREEN_UNIT)
    inputs = _inputs(ci, ["Run tests"], probe_ci=lambda: dict(ci.after if ci.reruns else RED_UNIT))
    after = rerun_noise_once(ctx, inputs, inspect_ci(inputs, ctx), HEAD, baseline=_baseline("success"))
    assert ci.reruns == ["11"] and _reruns_spent(ctx, HEAD, "11") == 1
    assert after.ci_green is True and not after.ci_finding
    assert [(row["classification"], row["decision"]) for row in _routing_rows(tmp_path)] == [(NOISE_OFF_SLICE, RERUN)]
    assert any("CI noise (off-slice flake)" in line for line in ctx.logs)


def test_an_off_slice_flake_still_red_after_its_rerun_goes_to_the_resolver_as_a_defect(tmp_path: Path) -> None:
    ctx, ci = _ctx(tmp_path), _Ci(RED_UNIT)
    inputs = _inputs(ci, ["Run tests"], probe_ci=lambda: dict(ci.after if ci.reruns else RED_UNIT))
    after = rerun_noise_once(ctx, inputs, inspect_ci(inputs, ctx), HEAD, baseline=_baseline("success"))
    assert ci.reruns == ["11"] and _reruns_spent(ctx, HEAD, "11") == 1
    assert after.ci_green is False and after.ci_finding
    assert [(row["classification"], row["decision"]) for row in _routing_rows(tmp_path)] == [
        (NOISE_OFF_SLICE, RERUN),
        (DEFECT, RESOLVE),
    ]
    assert any("still red after its rerun" in line for line in ctx.logs)


def test_a_defect_on_an_unguarded_check_never_reads_the_baseline(tmp_path: Path) -> None:
    ctx, ci = _ctx(tmp_path), _Ci(GREEN)
    inputs = _inputs(ci, ["Run tests"])
    first = inspect_ci(inputs, ctx)
    assert rerun_noise_once(ctx, inputs, first, HEAD, baseline=NEVER_READ) is first
    assert (_last_routing(ctx) or {}).get("decision") == RESOLVE


def test_noise_still_red_after_its_rerun_is_blocked_when_the_target_has_the_same_failure(tmp_path: Path) -> None:
    ctx, ci = _ctx(tmp_path), _Ci(RED)
    inputs = _inputs(ci, probe_ci=lambda: dict(RED_UNIT))
    after = rerun_noise_once(ctx, inputs, inspect_ci(inputs, ctx), HEAD, baseline=_baseline())
    assert ci.reruns == ["11"] and _reruns_spent(ctx, HEAD, "11") == 1
    assert after.ci_green is False and not after.ci_finding
    assert [(row["classification"], row["decision"]) for row in _routing_rows(tmp_path)] == [
        (NOISE_TIMING, "rerun"),
        ("main-baseline-failing", "block"),
    ]
    assert not any("still red after its rerun" in line for line in ctx.logs)


def test_a_pass_that_does_not_judge_the_baseline_retires_an_earlier_block(tmp_path: Path) -> None:
    ctx, ci = _ctx(tmp_path), _Ci(GREEN)
    inputs = _inputs(ci, ["Run tests"], probe_ci=lambda: dict(RED_UNIT))
    rerun_noise_once(ctx, inputs, inspect_ci(inputs, ctx), HEAD, baseline=_baseline())
    assert (_last_routing(ctx) or {}).get("decision") == "block"
    dirty = _inputs(ci, ["Run tests"], probe_ci=lambda: dict(RED_UNIT), is_dirty=True)
    first = inspect_ci(dirty, ctx)
    assert rerun_noise_once(ctx, dirty, first, HEAD, baseline=NEVER_READ) is first
    assert _last_routing(ctx) is None


def test_an_inherited_failure_under_a_reviewer_objection_loses_its_ci_finding_without_a_block(tmp_path: Path) -> None:
    ctx, ci = _ctx(tmp_path), _Ci(GREEN)
    clean = _inputs(ci, ["Run tests"], probe_ci=lambda: dict(RED_UNIT))
    rerun_noise_once(ctx, clean, inspect_ci(clean, ctx), HEAD, baseline=_baseline())
    assert (_last_routing(ctx) or {}).get("decision") == "block"
    objected = _inputs(ci, ["Run tests"], probe_ci=lambda: dict(RED_UNIT), reviewer_objected=True)
    first = inspect_ci(objected, ctx)
    after = rerun_noise_once(ctx, objected, first, HEAD, baseline=_baseline())
    assert first.ci_finding and after == first._replace(ci_finding=False)
    assert after.ci_green is False and ci.reruns == []
    assert _last_routing(ctx) is None and len(_routing_rows(tmp_path)) == 1
    assert any("the reviewer findings go to the resolver without a CI finding" in line for line in ctx.logs)


def test_a_failure_the_pr_may_own_keeps_its_ci_finding_under_a_reviewer_objection(tmp_path: Path) -> None:
    ctx, ci = _ctx(tmp_path), _Ci(GREEN)
    inputs = _inputs(ci, ["Run tests"], probe_ci=lambda: dict(RED_UNIT), reviewer_objected=True)
    first = inspect_ci(inputs, ctx)
    assert rerun_noise_once(ctx, inputs, first, HEAD, baseline=_baseline("success")) is first
    assert first.ci_finding and ci.reruns == []
    assert _last_routing(ctx) is None and _routing_rows(tmp_path) == []


def test_an_objection_on_a_dirty_head_or_a_failed_local_test_never_reads_the_baseline(tmp_path: Path) -> None:
    ctx, ci = _ctx(tmp_path), _Ci(GREEN)
    for flags in ({"is_dirty": True}, {"test_gate": _TestGate(True)}):
        inputs = _inputs(ci, ["Run tests"], probe_ci=lambda: dict(RED_UNIT), reviewer_objected=True, **flags)
        first = inspect_ci(inputs, ctx)
        assert rerun_noise_once(ctx, inputs, first, HEAD, baseline=NEVER_READ) is first


def test_an_objection_drops_an_inherited_ci_finding_while_another_check_is_still_running(tmp_path: Path) -> None:
    ctx, ci = _ctx(tmp_path), _Ci(GREEN)
    inputs = _inputs(ci, ["Run tests"], probe_ci=lambda: {**RED_UNIT, "pending": 1, "total": 2}, reviewer_objected=True)
    first = inspect_ci(inputs, ctx)
    after = rerun_noise_once(ctx, inputs, first, HEAD, baseline=_baseline())
    assert first.ci_finding and after == first._replace(ci_finding=False)
    assert after.ci_status["pending"] == 1 and ci.reruns == []
    assert _last_routing(ctx) is None and _routing_rows(tmp_path) == []
    assert rerun_noise_once(ctx, inputs, first, HEAD, baseline=_baseline("success")) is first


def test_a_still_running_head_is_neither_rerun_nor_blocked_without_an_objection(tmp_path: Path) -> None:
    ctx, ci = _ctx(tmp_path), _Ci(GREEN)
    inputs = _inputs(ci, ["Run tests"], probe_ci=lambda: {**RED_UNIT, "pending": 1, "total": 2})
    first = inspect_ci(inputs, ctx)
    assert first.ci_green is False and first.ci_status["pending"] == 1
    assert rerun_noise_once(ctx, inputs, first, HEAD, baseline=NEVER_READ) is first
    assert ci.reruns == [] and _last_routing(ctx) is None


def _failed(name: str, run_id: str | None) -> dict[str, Any]:
    row = ci_check_row(name, str(run_id), "fail")
    return row if run_id else {**row, "link": ""}


class _Pipeline:
    def __init__(self, before: list[dict[str, Any]], after: dict[str, Any] | None = None) -> None:
        self.before = summarise_ci_checks(before)
        self.after = self.before if after is None else after
        self.dispatches: list[tuple[str, str]] = []
        self.github = SimpleNamespace(
            available=True,
            rerun_run=lambda run_id, *, failed_only=False: self._dispatched("failed" if failed_only else "run", run_id),
        )
        self.probe = lambda: dict(self.after if self.dispatches else self.before)

    def _dispatched(self, kind: str, run_id: str) -> bool:
        self.dispatches.append((kind, run_id))
        return True

    def judge(self, ctx: FlowContext) -> Any:
        inputs = _inputs(_Ci(GREEN), STEPS, probe_ci=self.probe, github=self.github, rerun_failed=None)
        return rerun_noise_once(ctx, inputs, inspect_ci(inputs, ctx), HEAD, baseline=NEVER_READ)


def test_a_cancelled_only_head_reruns_the_whole_run_once(tmp_path: Path) -> None:
    ctx, green = _ctx(tmp_path), summarise_ci_checks([ci_check_row("test", "11", "pass")])
    pipeline = _Pipeline([ci_check_row("test", "11", "cancel")], green)
    after = pipeline.judge(ctx)
    assert pipeline.dispatches == [("run", "11")]
    assert after.ci_green is True and not after.ci_finding
    assert any("CI noise (cancelled run)" in line for line in ctx.logs)


def test_mixed_noise_classes_on_separate_runs_are_each_rerun_once(tmp_path: Path) -> None:
    ctx, pipeline = _ctx(tmp_path), _Pipeline([_failed("timing", "11"), _failed("runner", "12")])
    after = pipeline.judge(ctx)
    assert pipeline.dispatches == [("failed", "11"), ("failed", "12")]
    assert any("CI noise (runner failure, timing gate)" in line for line in ctx.logs)
    assert after.ci_finding and defect_check_names(ctx, HEAD, ["timing", "runner"]) == ["timing", "runner"]
    again = _Pipeline([_failed("timing", "11"), _failed("runner", "12")])
    again.judge(ctx)
    assert again.dispatches == []


def test_a_cancelled_run_beside_a_timing_run_reruns_each_its_own_way(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    pipeline = _Pipeline(
        [ci_check_row("test", "11", "cancel"), _failed("timing", "12")],
        summarise_ci_checks([ci_check_row("test", "11", "pass"), ci_check_row("timing", "11", "pass")]),
    )
    assert pipeline.judge(ctx).ci_green is True
    assert pipeline.dispatches == [("run", "11"), ("failed", "12")]


def test_noise_beside_a_defect_is_rerun_while_the_defect_goes_to_the_resolver(tmp_path: Path) -> None:
    ctx, pipeline = _ctx(tmp_path), _Pipeline([_failed("test", "11"), _failed("timing", "12")])
    after = pipeline.judge(ctx)
    assert pipeline.dispatches == [("failed", "12")]
    assert after.ci_finding and after.ci_green is False
    assert defect_check_names(ctx, HEAD, ["test", "timing"]) == ["test"]
    assert defect_check_names(ctx, "b" * 40, ["test", "timing"]) == ["test", "timing"]
    last = _last_routing(ctx) or {}
    assert (last.get("classification"), last.get("decision"), last.get("run_ids")) == (DEFECT, RESOLVE, ["11"])
    assert _reruns_spent(ctx, HEAD, "12") == 1
    rows = _routing_rows(tmp_path)
    assert [(r["classification"], r["decision"], r["run_ids"]) for r in rows] == [
        (NOISE_TIMING, RERUN, ["12"]),
        (DEFECT, RESOLVE, ["11"]),
    ]


def test_noise_beside_a_defect_that_cannot_be_rerun_stays_with_the_defect(tmp_path: Path) -> None:
    ctx, pipeline = _ctx(tmp_path), _Pipeline([_failed("test", "11"), _failed("timing", "12")])
    pipeline.github.rerun_run = lambda run_id, *, failed_only=False: False
    after = pipeline.judge(ctx)
    assert after.ci_finding and defect_check_names(ctx, HEAD, ["test", "timing"]) == ["test", "timing"]
    last = _last_routing(ctx) or {}
    assert (last.get("classification"), last.get("decision"), last.get("run_ids")) == (DEFECT, RESOLVE, ["11", "12"])
    rows = _routing_rows(tmp_path)
    assert [r["decision"] for r in rows] == [RESOLVE]


def test_noise_beside_a_defect_is_not_rerun_again_and_then_reaches_the_resolver(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    _Pipeline([_failed("test", "11"), _failed("timing", "12")]).judge(ctx)
    again = _Pipeline([_failed("test", "11"), _failed("timing", "12")])
    again.judge(ctx)
    assert again.dispatches == []
    assert defect_check_names(ctx, HEAD, ["test", "timing"]) == ["test", "timing"]


def test_noise_sharing_a_run_with_a_defect_is_never_rerun(tmp_path: Path) -> None:
    ctx, pipeline = _ctx(tmp_path), _Pipeline([_failed("test", "11"), _failed("timing", "11")])
    assert pipeline.judge(ctx).ci_finding
    assert pipeline.dispatches == []
    assert defect_check_names(ctx, HEAD, ["test", "timing"]) == ["test", "timing"]
    assert (_last_routing(ctx) or {}).get("classification") == DEFECT


def test_noise_still_red_after_its_rerun_is_no_longer_left_out(tmp_path: Path) -> None:
    ctx, pipeline = _ctx(tmp_path), _Pipeline([_failed("timing", "11")])
    after = pipeline.judge(ctx)
    assert pipeline.dispatches == [("failed", "11")] and after.ci_finding
    assert defect_check_names(ctx, HEAD, ["timing"]) == ["timing"]
    assert (_last_routing(ctx) or {}).get("decision") == RESOLVE


def test_a_run_without_an_id_keeps_every_failure_a_defect(tmp_path: Path) -> None:
    ctx, pipeline = _ctx(tmp_path), _Pipeline([_failed("timing", None), _failed("runner", "12")])
    assert pipeline.judge(ctx).ci_finding
    assert pipeline.dispatches == []
    assert (_last_routing(ctx) or {}).get("classification") == DEFECT
    assert defect_check_names(ctx, HEAD, ["timing", "runner"]) == ["timing", "runner"]


def test_rerun_waits_past_stale_all_passed_and_settles_pending_rerun(tmp_path: Path) -> None:
    credited: list[float] = []
    clock, timer = (
        _Clock(),
        SimpleNamespace(credit=credited.append, marking_running_outside_budget_wait=contextlib.nullcontext),
    )
    ctx, ci = _ctx(tmp_path), _Ci(GREEN)
    lint_passed = {"name": "lint", "bucket": "pass", "state": "SUCCESS", "link": LINK}
    test_pending = {"name": "test", "bucket": "pending", "state": "IN_PROGRESS", "link": LINK}
    stale = summarise_ci_checks([lint_passed])
    pending = summarise_ci_checks([lint_passed, test_pending])
    both_green = summarise_ci_checks([ci_check_row("lint", "11", "pass"), ci_check_row("test", "11", "pass")])
    probes = iter([stale, pending, both_green])
    first = inspect_ci(_inputs(ci), ctx)
    inputs = _inputs(
        ci,
        probe_ci=lambda: dict(next(probes, both_green)),
        ci_policy=CiWaitPolicy(60.0, 1.0, clock=clock, sleep=clock.sleep),
        clock=clock,
        sleep=clock.sleep,
        iteration_timer=timer,
    )
    after = rerun_noise_once(ctx, inputs, first, HEAD)
    assert ci.reruns == ["11"]
    assert after.ci_green is True and not after.ci_finding
    assert [check["name"] for check in after.ci_status["checks"]] == ["lint", "test"]
    assert 5.0 in credited and 1.0 in credited
    assert clock.now == 6.0


def test_rerun_registration_timeout_fails_closed_on_stale_or_local_status(tmp_path: Path) -> None:
    stale = summarise_ci_checks([{"name": "lint", "bucket": "pass", "state": "SUCCESS", "link": LINK}])
    for fallback_status in (stale, local_tests_ci_status()):
        clock = _Clock()
        ctx, ci = _ctx(tmp_path), _Ci(GREEN)
        first = inspect_ci(_inputs(ci), ctx)
        inputs = _inputs(
            ci,
            probe_ci=lambda status=fallback_status: dict(status),
            ci_registration_timeout=10.0,
            ci_policy=CiWaitPolicy(60.0, 1.0, clock=clock, sleep=clock.sleep),
            clock=clock,
            sleep=clock.sleep,
        )
        after = rerun_noise_once(ctx, inputs, first, HEAD)
        assert ci.reruns == ["11"]
        assert after.ci_green is None and not after.ci_finding
        assert after.ci_wait == CiWaitResult(True, 10.0, 10.0, ("test",))
        assert defect_check_names(ctx, HEAD, ["test"]) == ["test"]
        assert any("did not register within 10s" in line for line in ctx.logs)


def test_rerun_inspection_settles_pending_checks_with_fresh_wait_budget(tmp_path: Path) -> None:
    clock = _Clock()
    ctx, ci = _ctx(tmp_path), _Ci(GREEN)
    pending = summarise_ci_checks([{"name": "test", "bucket": "pending", "state": "IN_PROGRESS", "link": LINK}])
    probes = iter([pending, GREEN])
    first = inspect_ci(_inputs(ci), ctx)
    inputs = _inputs(
        ci,
        probe_ci=lambda: dict(next(probes, GREEN)),
        ci_wait=CiWaitResult(True, 60.0, 60.0, ("prior",)),
        ci_policy=CiWaitPolicy(60.0, 1.0, clock=clock, sleep=clock.sleep),
        clock=clock,
        sleep=clock.sleep,
    )
    after = rerun_noise_once(ctx, inputs, first, HEAD)
    assert ci.reruns == ["11"]
    assert after.ci_green is True and not after.ci_finding
    assert after.ci_wait is None
    assert clock.now == 1.0


def test_rerun_that_registers_and_settles_green_during_inspect_ci_is_not_discarded(tmp_path: Path) -> None:
    clock = _Clock()
    ctx, ci = _ctx(tmp_path), _Ci(GREEN)
    lint_passed = {"name": "lint", "bucket": "pass", "state": "SUCCESS", "link": LINK}
    test_pending = {"name": "test", "bucket": "pending", "state": "IN_PROGRESS", "link": LINK}
    stale = summarise_ci_checks([lint_passed])
    pending = summarise_ci_checks([lint_passed, test_pending])
    both_green = summarise_ci_checks([ci_check_row("lint", "11", "pass"), ci_check_row("test", "11", "pass")])
    probes = iter([stale, stale, stale, pending, both_green])
    first = inspect_ci(_inputs(ci), ctx)
    inputs = _inputs(
        ci,
        probe_ci=lambda: dict(next(probes, both_green)),
        ci_registration_timeout=10.0,
        ci_policy=CiWaitPolicy(60.0, 1.0, clock=clock, sleep=clock.sleep),
        clock=clock,
        sleep=clock.sleep,
    )
    after = rerun_noise_once(ctx, inputs, first, HEAD)
    assert ci.reruns == ["11"]
    assert after.ci_green is True and not after.ci_finding
    assert after.ci_wait is None
    assert not any("did not register" in line for line in ctx.logs)
    assert clock.now == 11.0


class _AttemptPipeline:
    def __init__(
        self,
        statuses_by_dispatch: list[dict[str, Any]],
        *,
        dispatch_results: list[bool] | None = None,
        steps: FailedSteps = STEPS,
    ) -> None:
        self.statuses_by_dispatch = statuses_by_dispatch
        self.dispatch_results = dispatch_results
        self.steps = steps
        self.dispatches: list[tuple[str, str]] = []
        self.github = SimpleNamespace(
            available=True,
            rerun_run=lambda run_id, *, failed_only=False: self._dispatch("failed" if failed_only else "run", run_id),
        )

    def _dispatch(self, kind: str, run_id: str) -> bool:
        index = len(self.dispatches)
        self.dispatches.append((kind, run_id))
        if self.dispatch_results is None:
            return True
        return self.dispatch_results[index] if index < len(self.dispatch_results) else False

    def probe(self) -> dict[str, Any]:
        index = min(len(self.dispatches), len(self.statuses_by_dispatch) - 1)
        return dict(self.statuses_by_dispatch[index])

    def judge(self, ctx: FlowContext, *, baseline: BaselineSeams = NEVER_READ) -> Any:
        inputs = _inputs(_Ci(GREEN), self.steps, probe_ci=self.probe, github=self.github, rerun_failed=None)
        return rerun_noise_once(ctx, inputs, inspect_ci(inputs, ctx), HEAD, baseline=baseline)


def test_cancelled_run_recovers_on_third_rerun_attempt(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    cancelled = summarise_ci_checks([ci_check_row("test", "11", "cancel")])
    green = summarise_ci_checks([ci_check_row("test", "11", "pass")])
    pipeline = _AttemptPipeline([cancelled, cancelled, cancelled, green])
    after = pipeline.judge(ctx)
    assert pipeline.dispatches == [("run", "11")] * 3
    assert after.ci_green is True and not after.ci_finding
    assert _reruns_spent(ctx, HEAD, "11") == 3
    assert (_last_routing(ctx) or {}).get("classification") == NOISE_CANCELLED
    assert (_last_routing(ctx) or {}).get("decision") == RERUN


def test_cancelled_run_hands_off_to_resolver_after_three_failed_reruns(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    cancelled = summarise_ci_checks([ci_check_row("test", "11", "cancel")])
    pipeline = _AttemptPipeline([cancelled])
    after = pipeline.judge(ctx)
    assert pipeline.dispatches == [("run", "11")] * 3
    assert after.ci_green is False and after.ci_finding
    assert _reruns_spent(ctx, HEAD, "11") == 3
    last = _last_routing(ctx) or {}
    assert (last.get("classification"), last.get("decision"), last.get("reruns")) == (NOISE_CANCELLED, RESOLVE, 3)
    again = _AttemptPipeline([cancelled])
    again.judge(ctx)
    assert again.dispatches == []


def test_infra_failure_recovers_on_second_rerun_and_exhausts_at_two(tmp_path: Path) -> None:
    ctx_ok = _ctx(tmp_path / "recover")
    infra = summarise_ci_checks([_failed("runner", "11")])
    recovering = _AttemptPipeline([infra, infra, summarise_ci_checks([ci_check_row("runner", "11", "pass")])])
    recovered = recovering.judge(ctx_ok)
    assert recovering.dispatches == [("failed", "11")] * 2
    assert recovered.ci_green is True and not recovered.ci_finding
    assert _reruns_spent(ctx_ok, HEAD, "11") == 2

    ctx_fail = _ctx(tmp_path / "exhaust")
    persistent = _AttemptPipeline([infra])
    failed = persistent.judge(ctx_fail)
    assert persistent.dispatches == [("failed", "11")] * 2
    assert failed.ci_green is False and failed.ci_finding
    assert _reruns_spent(ctx_fail, HEAD, "11") == 2
    last = _last_routing(ctx_fail) or {}
    assert (last.get("classification"), last.get("decision"), last.get("reruns")) == (NOISE_INFRA, RESOLVE, 2)


def test_noise_rerun_stops_immediately_when_rerun_turns_into_a_defect(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    infra = summarise_ci_checks([_failed("runner", "11")])
    steps = {"runner": ["Set up job"]}

    class _ShiftingPipeline(_AttemptPipeline):
        def _dispatch(self, kind: str, run_id: str) -> bool:
            ok = super()._dispatch(kind, run_id)
            steps["runner"] = ["Run tests"]
            return ok

    pipeline = _ShiftingPipeline([infra], steps=steps)
    after = pipeline.judge(ctx)
    assert pipeline.dispatches == [("failed", "11")]
    assert after.ci_green is False and after.ci_finding
    assert _reruns_spent(ctx, HEAD, "11") == 1
    last = _last_routing(ctx) or {}
    assert (last.get("classification"), last.get("decision")) == (DEFECT, RESOLVE)


def test_infra_rerun_stops_immediately_on_inherited_baseline_block_or_second_dispatch_failure(tmp_path: Path) -> None:
    ctx_block = _ctx(tmp_path / "block")
    unit_infra = summarise_ci_checks([_failed("unit", "11")])
    blocking = _AttemptPipeline([unit_infra], steps=["Set up job"])
    blocked = blocking.judge(ctx_block, baseline=_baseline())
    assert blocking.dispatches == [("failed", "11")]
    assert blocked.ci_green is False and not blocked.ci_finding
    assert _last_routing(ctx_block) == {**(_last_routing(ctx_block) or {}), **BLOCKED}

    ctx_fail = _ctx(tmp_path / "dispatch_fail")
    infra = summarise_ci_checks([_failed("runner", "11")])
    failing = _AttemptPipeline([infra], dispatch_results=[True, False])
    after = failing.judge(ctx_fail)
    assert failing.dispatches == [("failed", "11")] * 4
    assert after.ci_green is False and after.ci_finding
    assert _reruns_spent(ctx_fail, HEAD, "11") == 1
    last = _last_routing(ctx_fail) or {}
    assert (last.get("classification"), last.get("decision"), last.get("reruns")) == (NOISE_INFRA, RESOLVE, 1)


def test_a_timing_only_failure_under_a_reviewer_objection_is_rerun_once_and_loses_its_ci_finding(
    tmp_path: Path,
) -> None:
    ctx, ci = _ctx(tmp_path), _Ci(RED)
    inputs = _inputs(ci, probe_ci=lambda: dict(RED), reviewer_objected=True)
    first = inspect_ci(inputs, ctx)
    assert first.ci_finding
    after = rerun_noise_once(ctx, inputs, first, HEAD, baseline=NEVER_READ)
    assert after == first._replace(ci_finding=False)
    assert ci.reruns == ["11"] and _reruns_spent(ctx, HEAD, "11") == 1
    assert [(r["classification"], r["decision"]) for r in _routing_rows(tmp_path)] == [(NOISE_TIMING, RERUN)]
    assert any("failed only by the timing gate" in line for line in ctx.logs)


def test_a_second_timing_failure_under_an_objection_stays_spent_and_still_drops_its_finding(tmp_path: Path) -> None:
    ctx, ci = _ctx(tmp_path), _Ci(RED)
    inputs = _inputs(ci, probe_ci=lambda: dict(RED), reviewer_objected=True)
    first = inspect_ci(inputs, ctx)
    rerun_noise_once(ctx, inputs, first, HEAD, baseline=NEVER_READ)
    after = rerun_noise_once(ctx, inputs, first, HEAD, baseline=NEVER_READ)
    assert ci.reruns == ["11"] and _reruns_spent(ctx, HEAD, "11") == 1
    assert after == first._replace(ci_finding=False)


def test_a_timing_failure_under_an_objection_whose_dispatch_fails_still_loses_its_ci_finding(tmp_path: Path) -> None:
    ctx, ci = _ctx(tmp_path), _Ci(RED, ok=False)
    inputs = _inputs(ci, probe_ci=lambda: dict(RED), reviewer_objected=True)
    first = inspect_ci(inputs, ctx)
    after = rerun_noise_once(ctx, inputs, first, HEAD, baseline=NEVER_READ)
    assert after == first._replace(ci_finding=False)
    assert _reruns_spent(ctx, HEAD, "11") == 0 and _routing_rows(tmp_path) == []
    assert any("failed only by the timing gate" in line for line in ctx.logs)


def _two_commit_repo_with_a_bookkeeping_head(repo: Path) -> tuple[str, str]:
    _git(repo, "init", "-q", "-b", "main")
    (repo / "apps").mkdir()
    (repo / "apps" / "x.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "source")
    approved = _git(repo, "rev-parse", "HEAD")
    (repo / "executions").mkdir()
    (repo / "executions" / "E-1.md").write_text("# record\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "bookkeeping")
    return approved, _git(repo, "rev-parse", "HEAD")


def test_a_timing_only_failure_on_a_not_approved_bookkeeping_head_is_rerun_once(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _approved, head = _two_commit_repo_with_a_bookkeeping_head(repo)
    assert is_bookkeeping_only_move(str(repo), _approved, head) is True
    ctx, ci = _ctx(tmp_path), _Ci(RED)
    inputs = _inputs(ci, probe_ci=lambda: dict(RED), reviewer_objected=True)
    first = inspect_ci(inputs, ctx)
    assert first.ci_finding
    after = rerun_noise_once(ctx, inputs, first, head, baseline=NEVER_READ)
    assert after == first._replace(ci_finding=False)
    assert ci.reruns == ["11"] and _reruns_spent(ctx, head, "11") == 1
    assert any("failed only by the timing gate" in line for line in ctx.logs)


def test_a_timing_failure_beside_a_defect_under_a_reviewer_objection_keeps_its_ci_finding(tmp_path: Path) -> None:
    ctx, ci = _ctx(tmp_path), _Ci(GREEN)
    inputs = _inputs(
        ci,
        STEPS,
        probe_ci=lambda: summarise_ci_checks([_failed("timing", "11"), _failed("test", "12")]),
        reviewer_objected=True,
    )
    first = inspect_ci(inputs, ctx)
    assert first.ci_finding
    assert rerun_noise_once(ctx, inputs, first, HEAD, baseline=NEVER_READ) is first
    assert ci.reruns == [] and _last_routing(ctx) is None
    assert not any("failed only by the timing gate" in line for line in ctx.logs)


def test_a_timing_only_failure_without_an_objection_is_still_rerun_once(tmp_path: Path) -> None:
    ctx, ci = _ctx(tmp_path), _Ci(GREEN)
    inputs = _inputs(ci)
    first = inspect_ci(inputs, ctx)
    after = rerun_noise_once(ctx, inputs, first, HEAD, baseline=NEVER_READ)
    assert ci.reruns == ["11"]
    assert after.ci_green is True and not after.ci_finding
    assert not any("failed only by the timing gate" in line for line in ctx.logs)


def _gate_beside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spent: bool, *changed: str
) -> tuple[FlowContext, str]:
    monkeypatch.setattr(timing_gate_block, "_gh_reader", lambda *_args: TimedRunOnGitHub())
    ctx, head = branch_changing(tmp_path, *changed)
    if spent:
        note_rerun(ctx, head, [RUN_ID])
    return ctx, head


@pytest.mark.parametrize(
    ("defect_run", "spent", "sent"),
    [("11", False, [RUN_ID]), ("11", True, []), (RUN_ID, False, [])],
    ids=["rerun-open", "rerun-used-up", "one-run-for-both"],
)
def test_an_untouched_timing_gate_is_left_out_beside_a_real_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, defect_run: str, spent: bool, sent: list[str]
) -> None:
    (ctx, head), ci = _gate_beside(tmp_path, monkeypatch, spent, OWN), _Ci(RED)
    red = summarise_ci_checks([_failed("test", defect_run), _failed(JOB, RUN_ID)])
    inputs = _inputs(ci, {"test": STEPS["test"], JOB: STEPS["timing"]}, probe_ci=lambda: dict(red))
    after = rerun_noise_once(ctx, inputs, inspect_ci(inputs, ctx), head, baseline=NEVER_READ)
    assert ci.reruns == sent and after.ci_finding and after.ci_green is False
    assert defect_check_names(ctx, head, ["test", JOB]) == ["test"]
    last = _last_routing(ctx) or {}
    assert (last["classification"], last["decision"], last["run_ids"]) == (DEFECT, RESOLVE, [defect_run])


@pytest.mark.parametrize("spent", [False, True], ids=["before-the-rerun", "after-the-rerun"])
@pytest.mark.parametrize("touched", [False, True], ids=["untouched", "touched"])
def test_beside_reviewer_findings_and_a_real_failure_only_a_touched_timing_gate_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spent: bool, touched: bool
) -> None:
    paths = [OWN, TOUCHING_PATHS["named-test"]] if touched else [OWN]
    (ctx, head), ci = _gate_beside(tmp_path, monkeypatch, spent, *paths), _Ci(RED)
    red = summarise_ci_checks([_failed("test", "11"), _failed(JOB, RUN_ID)])
    steps = {"test": STEPS["test"], JOB: STEPS["timing"]}
    inputs = _inputs(ci, steps, probe_ci=lambda: dict(red), reviewer_objected=True)
    first = inspect_ci(inputs, ctx)
    assert first.ci_finding and rerun_noise_once(ctx, inputs, first, head, baseline=NEVER_READ) is first
    assert defect_check_names(ctx, head, ["test", JOB]) == (["test", JOB] if touched else ["test"])
    assert ci.reruns == [] and _routing_rows(tmp_path) == []


@pytest.mark.parametrize("spent", [False, True], ids=["before-the-rerun", "after-the-rerun"])
def test_an_untouched_timing_gate_beside_reviewer_findings_never_stops_the_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spent: bool
) -> None:
    (ctx, head), ci = _gate_beside(tmp_path, monkeypatch, spent, OWN), _Ci(RED)
    red = summarise_ci_checks([_failed(JOB, RUN_ID)])
    inputs = _inputs(ci, probe_ci=lambda: dict(red), reviewer_objected=True)
    first = inspect_ci(inputs, ctx)
    assert rerun_noise_once(ctx, inputs, first, head, baseline=NEVER_READ) == first._replace(ci_finding=False)
    assert ci.reruns == ([] if spent else [RUN_ID])
    assert BLOCK not in [row["decision"] for row in _routing_rows(tmp_path)]
    assert any("failed only by the timing gate" in line for line in ctx.logs)
