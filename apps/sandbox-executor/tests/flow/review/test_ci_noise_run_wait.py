from __future__ import annotations

import contextlib
import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.budgets import StageTimer
from sandbox_executor.flow.github.ci_failure_detail import short_sha
from sandbox_executor.flow.github.ci_policy import local_tests_ci_status, summarise_ci_checks
from sandbox_executor.flow.review.ci_failure_routing import (
    DEFECT,
    NOISE_CANCELLED,
    RERUN,
    RESOLVE,
    _last_routing,
    _reruns_spent,
)
from sandbox_executor.flow.review.ci_inspection import inspect_ci
from sandbox_executor.flow.review.ci_noise_rerun import rerun_noise_once
from sandbox_executor.flow.review.ci_noise_run_wait import _await_cancelled_runs_end
from sandbox_executor.github_rate_limit_wait import rate_limit_wait_bound

from tests.flow.github.fake_github import ci_check_row
from tests.flow.review.test_ci_noise_cancel_routing import (
    HEAD,
    NEVER_READ,
    _ctx,
    _SequencePipeline,
)
from tests.flow.review.test_ci_routing_loop import _routed_loop
from tests.review_fakes import install_fake_reviewers

RUN, OTHER_RUN = "11", "12"
SHARD_1, SHARD_2 = "test (shard 1)", "test (shard 2)"
CANCELLED_BESIDE_RUNNING_SIBLING = [ci_check_row(SHARD_1, RUN, "cancel"), ci_check_row(SHARD_2, RUN, "pending")]
CANCELLED_AFTER_SIBLING_PASSED = [ci_check_row(SHARD_1, RUN, "cancel"), ci_check_row(SHARD_2, RUN, "pass")]
RERUN_IN_PROGRESS = [ci_check_row(SHARD_1, RUN, "pending"), ci_check_row(SHARD_2, RUN, "pending")]
RERUN_PASSED = [ci_check_row(SHARD_1, RUN, "pass"), ci_check_row(SHARD_2, RUN, "pass")]
WAIT_BUDGET_SECONDS = 60.0
WAITING = f"waiting for run {RUN} to end before its rerun (1 job(s) still running)."
BUDGET_SPENT = f"run {RUN} still running after 60s (1 job(s)); attempting its rerun."
NOT_DISPATCHED = "could not be dispatched; resolving."


def _noise_line(head_text: str, ending: str) -> str:
    return f"[Review Loop] CI noise (cancelled run) on {head_text}: {ending}"


def _logged(ctx: Any, text: str) -> list[int]:
    return [position for position, line in enumerate(ctx.logs) if text in line]


def _has_running_job_of(ci_status: dict[str, Any], run_id: str) -> bool:
    checks = ci_status.get("checks") or []
    return any(c.get("bucket") == "pending" and f"/actions/runs/{run_id}/" in str(c.get("link")) for c in checks)


class _CreditedTimer:
    def __init__(self) -> None:
        self.credits: list[float] = []
        self.credit = self.credits.append
        self.marking_running_outside_budget_wait = contextlib.nullcontext


class _RunInProgressRefusingPipeline(_SequencePipeline):
    def __init__(
        self,
        before_rerun: Sequence[list[dict[str, Any]] | dict[str, Any]],
        after_rerun: Sequence[list[dict[str, Any]]] = (),
    ) -> None:
        super().__init__([], after_rerun)
        self.before_rerun = [
            reported if isinstance(reported, dict) else summarise_ci_checks(reported) for reported in before_rerun
        ]
        self._before_index = 0
        self.reported: dict[str, Any] = {}
        self.probes = 0
        self.accepted: list[str] = []
        self.refused: list[str] = []
        self.dispatch_moments: list[tuple[int, float]] = []

    def _record(self, kind: str, run_id: str) -> bool:
        self.dispatches.append((kind, run_id))
        self.dispatch_moments.append((self.probes, self.clock.now))
        if _has_running_job_of(self.reported, run_id):
            self.refused.append(run_id)
            return False
        self.accepted.append(run_id)
        return True

    def _next_before_rerun(self) -> dict[str, Any]:
        index = min(self._before_index, len(self.before_rerun) - 1)
        self._before_index += 1
        return self.before_rerun[index]

    def probe(self) -> dict[str, Any]:
        self.probes += 1
        self.reported = super().probe() if self.accepted else self._next_before_rerun()
        return dict(self.reported)


def test_a_cancelled_shard_is_rerun_once_only_after_its_running_sibling_shard_finished(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    pipeline = _RunInProgressRefusingPipeline(
        [CANCELLED_BESIDE_RUNNING_SIBLING, CANCELLED_BESIDE_RUNNING_SIBLING, CANCELLED_AFTER_SIBLING_PASSED],
        [RERUN_IN_PROGRESS, RERUN_PASSED],
    )
    timer = _CreditedTimer()
    inputs = pipeline.inputs(iteration_timer=timer)
    first = inspect_ci(inputs, ctx)
    assert first.ci_green is False and first.ci_status["pending"] == 1
    after = rerun_noise_once(ctx, inputs, first, HEAD, baseline=NEVER_READ)
    assert pipeline.refused == []
    assert pipeline.dispatches == [("run", RUN)]
    assert pipeline.dispatch_moments == [(3, 3.0)]
    assert after.ci_green is True and not after.ci_finding
    last = _last_routing(ctx) or {}
    assert (last.get("classification"), last.get("decision")) == (NOISE_CANCELLED, RERUN)
    assert _reruns_spent(ctx, HEAD, RUN) == 1
    assert len(_logged(ctx, _noise_line(short_sha(HEAD), WAITING))) == 1
    assert _logged(ctx, "could not be dispatched") == [] and _logged(ctx, "sent to the resolver") == []
    assert timer.credits.count(3.0) == 1


def test_the_running_run_end_wait_leaves_the_iteration_time_left_and_is_credited_once(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    pipeline = _RunInProgressRefusingPipeline(
        [CANCELLED_BESIDE_RUNNING_SIBLING, CANCELLED_BESIDE_RUNNING_SIBLING, CANCELLED_AFTER_SIBLING_PASSED],
        [RERUN_IN_PROGRESS, RERUN_PASSED],
    )
    timer = StageTimer("review", 600.0, clock=pipeline.clock)
    left_while_polling: list[float | None] = []
    observed_probe = pipeline.probe

    def probe() -> dict[str, Any]:
        left_while_polling.append(timer.remaining())
        return observed_probe()

    inputs = pipeline.inputs(iteration_timer=timer, probe_ci=probe)
    with rate_limit_wait_bound(lambda: timer.remaining_capped(3600.0), credit_timer=timer, credits_ci_wait=True):
        after = rerun_noise_once(ctx, inputs, inspect_ci(inputs, ctx), HEAD, baseline=NEVER_READ)
    assert after.ci_green is True
    assert left_while_polling and set(left_while_polling) == {600.0}
    assert timer.credited_seconds == pipeline.clock.now
    assert timer.elapsed() == 0.0


def test_a_shard_cancelled_again_beside_its_running_sibling_waits_before_the_second_rerun(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    pipeline = _RunInProgressRefusingPipeline(
        [CANCELLED_AFTER_SIBLING_PASSED],
        [
            RERUN_IN_PROGRESS,
            CANCELLED_BESIDE_RUNNING_SIBLING,
            CANCELLED_BESIDE_RUNNING_SIBLING,
            CANCELLED_AFTER_SIBLING_PASSED,
            RERUN_IN_PROGRESS,
            RERUN_PASSED,
        ],
    )
    inputs = pipeline.inputs()
    after = rerun_noise_once(ctx, inputs, inspect_ci(inputs, ctx), HEAD, baseline=NEVER_READ)
    assert pipeline.refused == []
    assert pipeline.dispatches == [("run", RUN), ("run", RUN)]
    assert after.ci_green is True and not after.ci_finding
    last = _last_routing(ctx) or {}
    assert (last.get("classification"), last.get("decision")) == (NOISE_CANCELLED, RERUN)
    assert _reruns_spent(ctx, HEAD, RUN) == 2
    [waiting] = _logged(ctx, _noise_line(short_sha(HEAD), WAITING))
    first_rerun, second_rerun = _logged(ctx, "rerunning failed jobs of run")
    assert first_rerun < waiting < second_rerun
    assert _logged(ctx, "could not be dispatched") == [] and _logged(ctx, "sent to the resolver") == []


def test_a_cancelled_run_whose_pending_sibling_is_in_another_run_is_rerun_at_once(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    pipeline = _RunInProgressRefusingPipeline(
        [[ci_check_row(SHARD_1, RUN, "cancel"), ci_check_row("lint", OTHER_RUN, "pending")]],
        [
            [ci_check_row(SHARD_1, RUN, "pending"), ci_check_row("lint", OTHER_RUN, "pending")],
            [ci_check_row(SHARD_1, RUN, "pass"), ci_check_row("lint", OTHER_RUN, "pass")],
        ],
    )
    inputs = pipeline.inputs()
    first = inspect_ci(inputs, ctx)
    probes_of_first_inspection = pipeline.probes
    after = rerun_noise_once(ctx, inputs, first, HEAD, baseline=NEVER_READ)
    assert pipeline.dispatches == [("run", RUN)] and pipeline.refused == []
    assert pipeline.dispatch_moments == [(probes_of_first_inspection, 0.0)]
    assert _logged(ctx, "waiting for run") == []
    assert after.ci_green is True and not after.ci_finding


def test_a_sibling_that_fails_with_a_defect_during_the_wait_goes_to_the_resolver_without_a_rerun(
    tmp_path: Path,
) -> None:
    ctx = _ctx(tmp_path)
    pipeline = _RunInProgressRefusingPipeline(
        [CANCELLED_BESIDE_RUNNING_SIBLING, [ci_check_row(SHARD_1, RUN, "cancel"), ci_check_row(SHARD_2, RUN, "fail")]]
    )
    inputs = pipeline.inputs()
    after = rerun_noise_once(ctx, inputs, inspect_ci(inputs, ctx), HEAD, baseline=NEVER_READ)
    assert pipeline.dispatches == []
    assert after.ci_green is False and after.ci_finding
    last = _last_routing(ctx) or {}
    assert (last.get("classification"), last.get("decision"), last.get("run_ids")) == (DEFECT, RESOLVE, [RUN])
    assert len(_logged(ctx, _noise_line(short_sha(HEAD), WAITING))) == 1
    assert len(_logged(ctx, "classified defect: sent to the resolver")) == 1
    assert _logged(ctx, "could not be dispatched") == []
    assert _reruns_spent(ctx, HEAD, RUN) == 0


def test_a_spent_wait_budget_still_attempts_the_rerun(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    pipeline = _RunInProgressRefusingPipeline([CANCELLED_BESIDE_RUNNING_SIBLING])
    inputs = pipeline.inputs()
    after = rerun_noise_once(ctx, inputs, inspect_ci(inputs, ctx), HEAD, baseline=NEVER_READ)
    assert pipeline.clock.now == WAIT_BUDGET_SECONDS + 20.0
    assert pipeline.dispatches == [("run", RUN)] * 3 and pipeline.refused == [RUN] * 3
    assert pipeline.dispatch_moments == [(8, 60.0), (8, 65.0), (8, 80.0)]
    [budget_spent] = _logged(ctx, _noise_line(short_sha(HEAD), BUDGET_SPENT))
    [not_dispatched] = _logged(ctx, NOT_DISPATCHED)
    assert budget_spent < not_dispatched
    assert after.ci_green is False and after.ci_finding
    assert (_last_routing(ctx) or {}).get("decision") == RESOLVE


@pytest.mark.parametrize(
    "checks",
    [
        RERUN_PASSED,
        [ci_check_row(SHARD_1, RUN, "fail"), ci_check_row(SHARD_2, RUN, "pending")],
        CANCELLED_AFTER_SIBLING_PASSED,
        [ci_check_row(SHARD_1, RUN, "cancel"), ci_check_row("lint", OTHER_RUN, "pending")],
        [{**ci_check_row(SHARD_1, RUN, "cancel"), "link": ""}, ci_check_row(SHARD_2, RUN, "pending")],
    ],
    ids=[
        "green",
        "failed beside a pending sibling",
        "cancelled with nothing pending",
        "cancelled beside a pending check of another run",
        "cancelled without a run id",
    ],
)
def test_nothing_to_wait_for_returns_the_same_inspection_without_a_probe(
    tmp_path: Path, checks: list[dict[str, Any]]
) -> None:
    ctx = _ctx(tmp_path)
    pipeline = _RunInProgressRefusingPipeline([checks])
    inputs = pipeline.inputs()
    ci = inspect_ci(inputs, ctx)
    probes, moment, logged = pipeline.probes, pipeline.clock.now, list(ctx.logs)
    assert _await_cancelled_runs_end(ctx, inputs, ci, HEAD) is ci
    assert (pipeline.probes, pipeline.clock.now, ctx.logs) == (probes, moment, logged)


def test_a_probe_that_loses_the_cancelled_run_does_not_end_the_wait(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    pipeline = _RunInProgressRefusingPipeline(
        [
            CANCELLED_BESIDE_RUNNING_SIBLING,
            local_tests_ci_status(),
            [ci_check_row("lint", OTHER_RUN, "pass")],
            CANCELLED_AFTER_SIBLING_PASSED,
        ],
        [RERUN_IN_PROGRESS, RERUN_PASSED],
    )
    inputs = pipeline.inputs()
    after = rerun_noise_once(ctx, inputs, inspect_ci(inputs, ctx), HEAD, baseline=NEVER_READ)
    assert pipeline.dispatches == [("run", RUN)] and pipeline.refused == []
    assert pipeline.dispatch_moments == [(4, 7.0)]
    last = _last_routing(ctx) or {}
    assert (last.get("classification"), last.get("decision")) == (NOISE_CANCELLED, RERUN)
    assert after.ci_green is True and after.ci_status["passed"] == len(RERUN_PASSED)


def test_a_wait_that_only_sees_probes_without_the_cancelled_run_keeps_the_head_red(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    pipeline = _RunInProgressRefusingPipeline(
        [CANCELLED_BESIDE_RUNNING_SIBLING, local_tests_ci_status(), [ci_check_row("lint", OTHER_RUN, "pass")]]
    )
    inputs = pipeline.inputs()
    first = inspect_ci(inputs, ctx)
    after = _await_cancelled_runs_end(ctx, inputs, first, HEAD)
    assert pipeline.clock.now == WAIT_BUDGET_SECONDS
    assert after.ci_green is False and after.ci_finding
    assert after.ci_status["checks"] == first.ci_status["checks"]
    assert len(_logged(ctx, _noise_line(short_sha(HEAD), BUDGET_SPENT))) == 1


def test_the_review_loop_ends_approved_without_the_resolver_after_waiting_for_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    install_fake_reviewers(monkeypatch)
    caplog.set_level(logging.INFO)
    cancelled_beside_running = summarise_ci_checks(CANCELLED_BESIDE_RUNNING_SIBLING)
    statuses = [
        cancelled_beside_running,
        cancelled_beside_running,
        summarise_ci_checks(CANCELLED_AFTER_SIBLING_PASSED),
        summarise_ci_checks(RERUN_PASSED),
    ]
    res, resolver_calls, ensemble, reruns = _routed_loop(monkeypatch, tmp_path, statuses, [])
    assert res["consensus"]["approved"] is True
    assert reruns == [RUN] and resolver_calls == [] and len(ensemble.calls) == 1
    assert caplog.text.count(WAITING) == 1
    assert NOT_DISPATCHED not in caplog.text
