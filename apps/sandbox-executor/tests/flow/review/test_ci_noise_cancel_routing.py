from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.github.ci_policy import summarise_ci_checks
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.review.ci_failure_routing import (
    NOISE_CANCELLED,
    RERUN,
    RESOLVE,
    _last_routing,
    _reruns_spent,
)
from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs, inspect_ci
from sandbox_executor.flow.review.ci_noise_rerun import rerun_noise_once
from sandbox_executor.flow.review.main_baseline_guard import BaselineSeams

HEAD = "c" * 40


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


def _pending(name: str, run_id: str) -> dict[str, Any]:
    return _check(name, run_id, "pending", "IN_PROGRESS")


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


class _SequencePipeline:
    def __init__(self, initial: list[dict[str, Any]], after_rerun: Sequence[list[dict[str, Any]]]) -> None:
        self.initial = summarise_ci_checks(initial)
        self.after_rerun = [summarise_ci_checks(checks) for checks in after_rerun]
        self.dispatches: list[tuple[str, str]] = []
        self._after_index = 0
        self.clock = _Clock()
        self.github = SimpleNamespace(
            available=True,
            rerun_run=lambda run_id: self._record("run", run_id),
            rerun_failed=lambda run_id: self._record("failed", run_id),
        )

    def _record(self, kind: str, run_id: str) -> bool:
        self.dispatches.append((kind, run_id))
        return True

    def probe(self) -> dict[str, Any]:
        if not self.dispatches:
            return dict(self.initial)
        index = min(self._after_index, len(self.after_rerun) - 1)
        self._after_index += 1
        return dict(self.after_rerun[index])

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


def test_cancelled_run_while_sibling_pending_reruns_and_settles_green(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    pipeline = _SequencePipeline(
        [_cancelled("test", "11"), _pending("lint", "12")],
        [
            [_pending("test", "11"), _pending("lint", "12")],
            [_passed("test", "11"), _pending("lint", "12")],
            [_passed("test", "11"), _passed("lint", "12")],
        ],
    )
    inputs = pipeline.inputs()
    first = inspect_ci(inputs, ctx)
    assert first.ci_green is False and first.ci_status["pending"] == 1
    after = rerun_noise_once(ctx, inputs, first, HEAD, baseline=NEVER_READ)
    assert pipeline.dispatches == [("run", "11")]
    assert after.ci_green is True and not after.ci_finding
    assert after.ci_status["pending"] == 0 and after.ci_status["passed"] == 2
    assert (_last_routing(ctx) or {}).get("classification") == NOISE_CANCELLED
    assert (_last_routing(ctx) or {}).get("decision") == RERUN
    assert any("CI noise (cancelled run)" in line for line in ctx.logs)
    assert not any("sent to the resolver" in line for line in ctx.logs)


def test_cancelled_run_while_sibling_pending_spends_budget_when_rerun_stays_red(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    still_cancelled = [_cancelled("test", "11"), _passed("lint", "12")]
    pipeline = _SequencePipeline([_cancelled("test", "11"), _pending("lint", "12")], [still_cancelled])
    inputs = pipeline.inputs()
    first = inspect_ci(inputs, ctx)
    after = rerun_noise_once(ctx, inputs, first, HEAD, baseline=NEVER_READ)
    assert pipeline.dispatches == [("run", "11")] * 3
    assert _reruns_spent(ctx, HEAD, "11") == 3
    assert after.ci_green is False and after.ci_finding
    assert (_last_routing(ctx) or {}).get("classification") == NOISE_CANCELLED
    assert (_last_routing(ctx) or {}).get("decision") == RESOLVE
    again = rerun_noise_once(ctx, inputs, after, HEAD, baseline=NEVER_READ)
    assert again is after and pipeline.dispatches == [("run", "11")] * 3


def test_mixed_cancelled_and_failure_while_sibling_pending_does_not_rerun_or_read_baseline(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    pipeline = _SequencePipeline([_cancelled("test", "11"), _failed("lint", "12"), _pending("docs", "13")], [])
    inputs = pipeline.inputs()
    first = inspect_ci(inputs, ctx)
    assert first.ci_green is False and first.ci_status["pending"] == 1
    after = rerun_noise_once(ctx, inputs, first, HEAD, baseline=NEVER_READ)
    assert after is first
    assert pipeline.dispatches == []
    assert _last_routing(ctx) is None


def test_cancelled_run_while_sibling_pending_never_reruns_on_reviewer_objection(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    pipeline = _SequencePipeline([_cancelled("test", "11"), _pending("lint", "12")], [])
    inputs = pipeline.inputs(reviewer_objected=True)
    first = inspect_ci(inputs, ctx)
    after = rerun_noise_once(ctx, inputs, first, HEAD, baseline=NEVER_READ)
    assert after == first._replace(ci_finding=False)
    assert pipeline.dispatches == []
    assert _last_routing(ctx) is None
