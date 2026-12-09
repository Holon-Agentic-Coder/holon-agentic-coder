from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.github.ci_policy import summarise_ci_checks
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.review.ci_failure_routing import _last_routing
from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs, inspect_ci
from sandbox_executor.flow.review.ci_noise_rerun import rerun_noise_once
from sandbox_executor.flow.review.main_baseline_guard import BaselineSeams

SHORT_HEAD = "abc1234"
HEAD = SHORT_HEAD + "0" * 33
CANCELLED_ONLY_LINE = "failed only by cancelled checks"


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


def _check(name: str, run_id: str, bucket: str, state: str) -> dict[str, Any]:
    return {
        "name": name,
        "bucket": bucket,
        "state": state,
        "link": f"https://github.com/o/r/actions/runs/{run_id}/job/{run_id}0",
    }


def _cancelled(name: str, run_id: str) -> dict[str, Any]:
    return _check(name, run_id, "cancel", "CANCELLED")


def _failed(name: str, run_id: str) -> dict[str, Any]:
    return _check(name, run_id, "fail", "FAILURE")


def _passed(name: str, run_id: str) -> dict[str, Any]:
    return _check(name, run_id, "pass", "SUCCESS")


def _never_read(*_args: Any) -> Any:
    raise AssertionError("the baseline was read unexpectedly")


NEVER_READ = BaselineSeams(
    target_head=_never_read, probe=_never_read, failing_paths=_never_read, changed_paths=_never_read
)


def _ctx(tmp_path: Path) -> FlowContext:
    (tmp_path / "holon-knowledge" / "ledger").mkdir(parents=True, exist_ok=True)
    return FlowContext(repo_dir=str(tmp_path), execution_branch="I-1-x/P-1-A/E-1-A/_", agent="a", model="m")


class _Pipeline:
    def __init__(self, initial: list[dict[str, Any]], after_rerun: Sequence[list[dict[str, Any]]] = ()) -> None:
        self.initial = summarise_ci_checks(initial)
        self.after_rerun = [summarise_ci_checks(checks) for checks in after_rerun] or [self.initial]
        self.dispatches: list[tuple[str, str]] = []
        self.refuse_dispatch = False
        self.clock = _Clock()
        self.github = SimpleNamespace(
            available=True,
            rerun_run=lambda run_id: self._record("run", run_id),
            rerun_failed=lambda run_id: self._record("failed", run_id),
        )

    def _record(self, kind: str, run_id: str) -> bool:
        if self.refuse_dispatch:
            return False
        self.dispatches.append((kind, run_id))
        return True

    def probe(self) -> dict[str, Any]:
        if not self.dispatches:
            return dict(self.initial)
        return dict(self.after_rerun[min(len(self.dispatches), len(self.after_rerun)) - 1])

    def inputs(self, **kwargs: Any) -> CiInspectionInputs:
        base: dict[str, Any] = {
            "repo_dir": "/repo",
            "review_target": "feature",
            "proxy_env": {},
            "github": self.github,
            "test_gate": _TestGate(),
            "ci_policy": CiWaitPolicy(60.0, 1.0, clock=self.clock, sleep=self.clock.sleep),
            "probe_ci": self.probe,
            "wait_registration": lambda *_a, **_kw: None,
            "pr_allowed": True,
            "ci_registration_timeout": 20.0,
            "ci_poll_interval": 1.0,
            "clock": self.clock,
            "sleep": self.clock.sleep,
            "detail_lookup": lambda _check: None,
        }
        return CiInspectionInputs(**{**base, **kwargs})


def _cancelled_only_lines(ctx: FlowContext) -> list[str]:
    return [line for line in ctx.logs if CANCELLED_ONLY_LINE in line]


def test_objection_with_only_a_cancelled_check_drops_the_ci_finding(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    pipeline = _Pipeline([_cancelled("unit (macos-latest, shard 2 of 2)", "11"), _passed("lint", "12")])
    inputs = pipeline.inputs(reviewer_objected=True)
    first = inspect_ci(inputs, ctx)
    assert first.ci_green is False and first.ci_finding
    after = rerun_noise_once(ctx, inputs, first, HEAD, baseline=NEVER_READ)
    assert after == first._replace(ci_finding=False)
    assert after.ci_green is False
    assert pipeline.dispatches == []
    assert _last_routing(ctx) is None
    lines = _cancelled_only_lines(ctx)
    assert len(lines) == 1
    assert f"{CANCELLED_ONLY_LINE} (unit (macos-latest, shard 2 of 2))" in lines[0]
    assert f"CI on {SHORT_HEAD} " in lines[0]
    assert "without a CI finding" in lines[0]


def test_objection_names_the_cancelled_checks_in_first_seen_order(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    pipeline = _Pipeline([_cancelled("unit-b", "11"), _cancelled("unit-a", "12"), _passed("lint", "13")])
    inputs = pipeline.inputs(reviewer_objected=True)
    first = inspect_ci(inputs, ctx)
    after = rerun_noise_once(ctx, inputs, first, HEAD, baseline=NEVER_READ)
    assert after.ci_finding is False and after.ci_green is False
    assert [f"{CANCELLED_ONLY_LINE} (unit-b, unit-a)" in line for line in _cancelled_only_lines(ctx)] == [True]


def test_objection_with_a_cancelled_and_a_failed_check_keeps_the_ci_finding(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    pipeline = _Pipeline([_cancelled("docs", "11"), _failed("lint", "12")])
    inputs = pipeline.inputs(reviewer_objected=True)
    first = inspect_ci(inputs, ctx)
    after = rerun_noise_once(ctx, inputs, first, HEAD, baseline=NEVER_READ)
    assert after is first
    assert pipeline.dispatches == []
    assert _cancelled_only_lines(ctx) == []


def test_objection_with_only_a_failed_check_keeps_the_ci_finding(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    pipeline = _Pipeline([_failed("lint", "12"), _passed("docs", "13")])
    inputs = pipeline.inputs(reviewer_objected=True)
    first = inspect_ci(inputs, ctx)
    after = rerun_noise_once(ctx, inputs, first, HEAD, baseline=NEVER_READ)
    assert after is first
    assert pipeline.dispatches == []
    assert _cancelled_only_lines(ctx) == []


def test_no_objection_still_reruns_a_cancelled_only_failure(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    pipeline = _Pipeline(
        [_cancelled("docs", "11"), _passed("lint", "12")],
        [[_passed("docs", "11"), _passed("lint", "12")]],
    )
    inputs = pipeline.inputs()
    first = inspect_ci(inputs, ctx)
    after = rerun_noise_once(ctx, inputs, first, HEAD, baseline=NEVER_READ)
    assert pipeline.dispatches == [("run", "11")]
    assert after.ci_green is True
    assert _cancelled_only_lines(ctx) == []


def test_no_objection_refused_rerun_keeps_the_ci_finding(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    pipeline = _Pipeline([_cancelled("docs", "11"), _passed("lint", "12")])
    pipeline.refuse_dispatch = True
    inputs = pipeline.inputs()
    first = inspect_ci(inputs, ctx)
    after = rerun_noise_once(ctx, inputs, first, HEAD, baseline=NEVER_READ)
    assert after.ci_finding
    assert pipeline.dispatches == []
    assert any("could not be dispatched" in line for line in ctx.logs)
    assert _cancelled_only_lines(ctx) == []
