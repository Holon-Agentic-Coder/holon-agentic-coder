from __future__ import annotations

import contextlib
import dataclasses
import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.budgets import StageTimer
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.github.ci_policy import local_tests_ci_status
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.review.ci_budget_label_rerun import (
    _BUDGET_CHANGE_LABEL as BUDGET_CHANGE_LABEL,
)
from sandbox_executor.flow.review.ci_budget_label_rerun import (
    _BUDGET_LABEL_RERUNS_KEY as BUDGET_LABEL_RERUNS_KEY,
)
from sandbox_executor.flow.review.ci_budget_label_rerun import (
    _MODULE_BUDGET_STEP as MODULE_BUDGET_STEP,
)
from sandbox_executor.flow.review.ci_failure_routing import DEFECT, RESOLVE, _last_routing
from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs, inspect_ci
from sandbox_executor.flow.review.ci_noise_rerun import rerun_noise_once
from sandbox_executor.flow.review.main_baseline_guard import BASELINE_STATE_KEY, BaselineSeams
from sandbox_executor.github_rate_limit_wait import rate_limit_wait_bound

HEAD = "b" * 40
LINK = "https://github.com/o/r/actions/runs/91/job/1"
BRANCH = "I-1-x/P-1-A/E-1-A/_"
RED = {
    "source": "github_cli",
    "all_passed": False,
    "passed": 0,
    "failed": 1,
    "pending": 0,
    "total": 1,
    "checks": [{"name": "hygiene (ubuntu-latest)", "bucket": "fail", "state": "FAILURE", "link": LINK}],
}
PENDING = {
    "source": "github_cli",
    "all_passed": False,
    "passed": 0,
    "failed": 0,
    "pending": 1,
    "total": 1,
    "checks": [{"name": "hygiene (ubuntu-latest)", "bucket": "pending", "state": "IN_PROGRESS", "link": LINK}],
}
GREEN = {
    "source": "github_cli",
    "all_passed": True,
    "passed": 1,
    "failed": 0,
    "pending": 0,
    "total": 1,
    "checks": [{"name": "hygiene (ubuntu-latest)", "bucket": "pass", "state": "SUCCESS", "link": LINK}],
}


class _TestGate:
    def evidence(self, ci_status: dict[str, Any], dry_run: bool = False) -> tuple[float, bool]:
        del ci_status, dry_run
        return 1.0, False

    def needs_ci_registration(self) -> bool:
        return False


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class _GhStub:
    def __init__(
        self,
        labels: list[str] | None = None,
        *,
        view: int | Exception = 0,
        close: int | Exception = 0,
        reopen: int | Exception | list[int] = 0,
    ) -> None:
        self.available = True
        self.labels = labels if labels is not None else [BUDGET_CHANGE_LABEL]
        self.view = view
        self.close = close
        self.reopen = list(reopen) if isinstance(reopen, list) else reopen
        self.calls: list[list[str]] = []

    def gh(self, args: list[str], cwd: str | None = None) -> subprocess.CompletedProcess[str]:
        del cwd
        self.calls.append(list(args))
        if args[:2] == ["pr", "view"]:
            if isinstance(self.view, Exception):
                raise self.view
            payload = json.dumps({"labels": [{"name": name} for name in self.labels]})
            return subprocess.CompletedProcess(["gh", *args], self.view, payload if self.view == 0 else "", "")
        if args[:2] == ["pr", "close"]:
            if isinstance(self.close, Exception):
                raise self.close
            return subprocess.CompletedProcess(["gh", *args], self.close, "", "")
        if args[:2] == ["pr", "reopen"]:
            if isinstance(self.reopen, Exception):
                raise self.reopen
            rc = (
                self.reopen.pop(0)
                if isinstance(self.reopen, list) and len(self.reopen) > 1
                else (self.reopen[0] if isinstance(self.reopen, list) else self.reopen)
            )
            return subprocess.CompletedProcess(["gh", *args], rc, "", "")
        return subprocess.CompletedProcess(["gh", *args], 1, "", "unexpected gh call")


def _detail(steps: list[str]) -> Callable[[dict[str, Any]], dict[str, Any]]:
    return lambda check: {"name": check["name"], "failed_steps": steps, "duration_seconds": 1.0, "timing_gate": False}


def _ctx(tmp_path: Path) -> FlowContext:
    (tmp_path / "holon-knowledge" / "ledger").mkdir(parents=True, exist_ok=True)
    return FlowContext(repo_dir=str(tmp_path), execution_branch=BRANCH, agent="a", model="m")


def _inputs(
    gh: Any,
    probe: Callable[[], dict[str, Any]],
    steps: list[str] | None = None,
    **kwargs: Any,
) -> CiInspectionInputs:
    clock = _Clock()
    base: dict[str, Any] = {
        "repo_dir": "/repo",
        "review_target": "123",
        "proxy_env": {},
        "github": gh,
        "test_gate": _TestGate(),
        "ci_policy": CiWaitPolicy(60.0, 1.0, clock=clock, sleep=clock.sleep),
        "probe_ci": probe,
        "wait_registration": lambda *_a, **_kw: None,
        "pr_allowed": True,
        "ci_registration_timeout": 10.0,
        "ci_poll_interval": 1.0,
        "clock": clock,
        "sleep": clock.sleep,
        "detail_lookup": _detail(steps if steps is not None else [MODULE_BUDGET_STEP]),
        "rerun_failed": lambda _run_id: False,
    }
    return CiInspectionInputs(**{**base, **kwargs})


def test_approved_head_with_budget_label_dispatches_fresh_hygiene_and_waits(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    ctx.execution_branch = ""
    gh = _GhStub([BUDGET_CHANGE_LABEL])
    credited: list[float] = []
    probes = iter([RED, RED, PENDING, GREEN])
    inputs = _inputs(
        gh,
        lambda: dict(next(probes, GREEN)),
        iteration_timer=SimpleNamespace(
            credit=credited.append, marking_running_outside_budget_wait=contextlib.nullcontext
        ),
    )
    first = inspect_ci(inputs, ctx)
    after = rerun_noise_once(ctx, inputs, first, HEAD)
    assert after.ci_green is True
    assert after.ci_finding is False
    assert gh.calls == [
        ["pr", "view", "123", "--json", "labels"],
        ["pr", "close", "123"],
        ["pr", "reopen", "123"],
    ]
    assert ctx.review_state["ci_routing"][BUDGET_LABEL_RERUNS_KEY][HEAD] == 1
    assert 5.0 in credited
    assert any(BUDGET_CHANGE_LABEL in line and "fresh hygiene run" in line for line in ctx.logs)


def test_running_registration_and_settle_waits_leave_the_iteration_time_left(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    ctx.execution_branch = ""
    probes, left_while_polling = iter([RED, RED, PENDING, GREEN]), []
    inputs = _inputs(_GhStub([BUDGET_CHANGE_LABEL]), lambda: dict(next(probes, GREEN)))
    timer = StageTimer("review", 600.0, clock=inputs.clock)

    def probe() -> dict[str, Any]:
        left_while_polling.append(timer.remaining())
        return dict(next(probes, GREEN))

    iteration_inputs = dataclasses.replace(inputs, probe_ci=probe, iteration_timer=timer)
    with rate_limit_wait_bound(lambda: timer.remaining_capped(3600.0), credit_timer=timer, credits_ci_wait=True):
        first = inspect_ci(iteration_inputs, ctx)
        assert rerun_noise_once(ctx, iteration_inputs, first, HEAD).ci_green is True
    assert left_while_polling and set(left_while_polling) == {600.0}
    assert inputs.clock() > 0.0
    assert timer.credited_seconds == inputs.clock()
    assert timer.elapsed() == 0.0


def test_reopen_retry_recovers_after_transient_reopen_failure(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    gh = _GhStub([BUDGET_CHANGE_LABEL], reopen=[1, 0])
    probes = iter([RED, PENDING, GREEN])
    inputs = _inputs(gh, lambda: dict(next(probes, GREEN)))
    first = inspect_ci(inputs, ctx)
    after = rerun_noise_once(ctx, inputs, first, HEAD)
    assert after.ci_green is True
    assert gh.calls == [
        ["pr", "view", "123", "--json", "labels"],
        ["pr", "close", "123"],
        ["pr", "reopen", "123"],
        ["pr", "reopen", "123"],
    ]


@pytest.mark.parametrize("labels", [[], ["other-label"]])
def test_missing_budget_label_does_not_dispatch_and_routes_as_defect(tmp_path: Path, labels: list[str]) -> None:
    ctx = _ctx(tmp_path)
    gh = _GhStub(labels)
    inputs = _inputs(gh, lambda: dict(RED))
    first = inspect_ci(inputs, ctx)
    after = rerun_noise_once(ctx, inputs, first, HEAD)
    assert after is first
    assert after.ci_green is False
    assert after.ci_finding is True
    assert gh.calls == [["pr", "view", "123", "--json", "labels"]]
    assert (_last_routing(ctx) or {}).get("classification") == DEFECT


def test_unapproved_head_never_queries_or_dispatches_budget_label_rerun(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    gh = _GhStub([BUDGET_CHANGE_LABEL])
    inputs = _inputs(gh, lambda: dict(RED), reviewer_objected=True)
    first = inspect_ci(inputs, ctx)
    after = rerun_noise_once(ctx, inputs, first, HEAD)
    assert after is first
    assert gh.calls == []


def test_red_settlement_records_routing_and_second_pass_does_not_rerun_again(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    gh = _GhStub([BUDGET_CHANGE_LABEL])
    inputs = _inputs(gh, lambda: dict(RED))
    first = inspect_ci(inputs, ctx)
    after = rerun_noise_once(ctx, inputs, first, HEAD)
    assert after.ci_green is False
    assert after.ci_finding is True
    assert gh.calls == [
        ["pr", "view", "123", "--json", "labels"],
        ["pr", "close", "123"],
        ["pr", "reopen", "123"],
    ]
    assert (_last_routing(ctx) or {}).get("classification") == DEFECT
    assert (_last_routing(ctx) or {}).get("decision") == RESOLVE
    second = rerun_noise_once(ctx, inputs, after, HEAD)
    assert second is after
    assert gh.calls == [
        ["pr", "view", "123", "--json", "labels"],
        ["pr", "close", "123"],
        ["pr", "reopen", "123"],
    ]


def test_red_settlement_checks_baseline_block_on_same_pass(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    gh = _GhStub([BUDGET_CHANGE_LABEL])
    inputs = _inputs(gh, lambda: dict(RED))
    base_sha = "a" * 40
    baseline = BaselineSeams(
        proxy_env={},
        target_head=lambda: base_sha,
        probe=lambda _sha: [
            {
                "name": "hygiene (ubuntu-latest)",
                "status": "completed",
                "conclusion": "failure",
                "head_sha": base_sha,
                "check_suite_id": 1,
                "suite_status": "completed",
                "run_id": "80",
            }
        ],
        failing_paths=lambda _run_id: ("unrelated/file.py",),
        changed_paths=lambda _repo, _base: ("apps/sandbox-executor/src/other.py",),
    )
    first = inspect_ci(inputs, ctx)
    after = rerun_noise_once(ctx, inputs, first, HEAD, baseline=baseline)
    assert after.ci_green is False
    assert after.ci_finding is False
    assert ctx.review_state.get(BASELINE_STATE_KEY) is not None


@pytest.mark.parametrize("steps", [["Lint with Ruff"], [MODULE_BUDGET_STEP, "Lint with Ruff"]])
def test_other_or_multiple_failed_steps_do_not_trigger_budget_label_rerun(tmp_path: Path, steps: list[str]) -> None:
    ctx = _ctx(tmp_path)
    gh = _GhStub([BUDGET_CHANGE_LABEL])
    inputs = _inputs(gh, lambda: dict(RED), steps=steps)
    first = inspect_ci(inputs, ctx)
    after = rerun_noise_once(ctx, inputs, first, HEAD)
    assert after is first
    assert gh.calls == []


def test_older_checkpoint_without_budget_rerun_key_and_gh_errors_fail_closed(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    ctx.review_state["ci_routing"] = {"reruns": {}}
    for gh in (
        _GhStub(view=1),
        _GhStub(view=RuntimeError("boom")),
        _GhStub(close=1),
        _GhStub(close=RuntimeError("boom")),
        _GhStub(reopen=[1, 1]),
        _GhStub(reopen=RuntimeError("boom")),
    ):
        inputs = _inputs(gh, lambda: dict(RED))
        first = inspect_ci(inputs, ctx)
        after = rerun_noise_once(ctx, inputs, first, HEAD)
        assert after is first
        assert BUDGET_LABEL_RERUNS_KEY not in ctx.review_state["ci_routing"]


def test_unregistered_fresh_hygiene_timeout_does_not_approve_on_pre_rerun_checks(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    gh = _GhStub([BUDGET_CHANGE_LABEL])
    probes = iter([RED, RED, RED, RED, local_tests_ci_status()])
    inputs = _inputs(gh, lambda: dict(next(probes, local_tests_ci_status())))
    first = inspect_ci(inputs, ctx)
    after = rerun_noise_once(ctx, inputs, first, HEAD)
    assert after.ci_green is None
    assert after.ci_finding is False
    assert after.ci_wait is not None and after.ci_wait.exhausted is True
    assert any("did not register within" in line for line in ctx.logs)
