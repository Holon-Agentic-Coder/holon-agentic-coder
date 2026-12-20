from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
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
    _HYGIENE_WORKFLOW as HYGIENE_WORKFLOW,
)
from sandbox_executor.flow.review.ci_budget_label_rerun import (
    _MODULE_BUDGET_STEP as MODULE_BUDGET_STEP,
)
from sandbox_executor.flow.review.ci_failure_routing import DEFECT, RESOLVE, _last_routing
from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs, inspect_ci
from sandbox_executor.flow.review.ci_noise_rerun import rerun_noise_once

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
        view_rc: int = 0,
        dispatch_rc: int = 0,
        view_raises: Exception | None = None,
        dispatch_raises: Exception | None = None,
    ) -> None:
        self.available = True
        self.labels = labels if labels is not None else [BUDGET_CHANGE_LABEL]
        self.view_rc = view_rc
        self.dispatch_rc = dispatch_rc
        self.view_raises = view_raises
        self.dispatch_raises = dispatch_raises
        self.calls: list[list[str]] = []

    def gh(self, args: list[str], cwd: str | None = None) -> subprocess.CompletedProcess[str]:
        del cwd
        self.calls.append(list(args))
        if args[:2] == ["pr", "view"]:
            if self.view_raises is not None:
                raise self.view_raises
            payload = json.dumps({"labels": [{"name": name} for name in self.labels]})
            return subprocess.CompletedProcess(["gh", *args], self.view_rc, payload if self.view_rc == 0 else "", "")
        if args[:2] == ["workflow", "run"]:
            if self.dispatch_raises is not None:
                raise self.dispatch_raises
            return subprocess.CompletedProcess(["gh", *args], self.dispatch_rc, "", "")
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
    gh = _GhStub([BUDGET_CHANGE_LABEL])
    credited: list[float] = []
    probes = iter([RED, RED, PENDING, GREEN])
    inputs = _inputs(gh, lambda: dict(next(probes, GREEN)), iteration_timer=SimpleNamespace(credit=credited.append))
    first = inspect_ci(inputs, ctx)
    after = rerun_noise_once(ctx, inputs, first, HEAD)
    assert after.ci_green is True
    assert after.ci_finding is False
    assert gh.calls == [
        ["pr", "view", "123", "--json", "labels"],
        ["workflow", "run", HYGIENE_WORKFLOW, "--ref", BRANCH],
    ]
    assert ctx.review_state["ci_routing"][BUDGET_LABEL_RERUNS_KEY][HEAD] == 1
    assert 5.0 in credited
    assert any(BUDGET_CHANGE_LABEL in line and "fresh hygiene run" in line for line in ctx.logs)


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


def test_second_pass_on_same_head_does_not_rerun_again(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    gh = _GhStub([BUDGET_CHANGE_LABEL])
    inputs = _inputs(gh, lambda: dict(RED))
    first = inspect_ci(inputs, ctx)
    after = rerun_noise_once(ctx, inputs, first, HEAD)
    assert after.ci_green is False
    assert gh.calls == [
        ["pr", "view", "123", "--json", "labels"],
        ["workflow", "run", HYGIENE_WORKFLOW, "--ref", BRANCH],
    ]
    second = rerun_noise_once(ctx, inputs, after, HEAD)
    assert second is after
    assert gh.calls == [
        ["pr", "view", "123", "--json", "labels"],
        ["workflow", "run", HYGIENE_WORKFLOW, "--ref", BRANCH],
    ]
    assert (_last_routing(ctx) or {}).get("decision") == RESOLVE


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
        _GhStub(view_rc=1),
        _GhStub(view_raises=RuntimeError("boom")),
        _GhStub(dispatch_rc=1),
        _GhStub(dispatch_raises=RuntimeError("boom")),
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
