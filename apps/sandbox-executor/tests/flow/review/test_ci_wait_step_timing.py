from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from sandbox_executor.flow.checkpoint import load_checkpoint, save_checkpoint
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs, inspect_ci

from tests.flow.helpers import unreduced_agent_context


class _FakeClock:
    def __init__(self) -> None:
        self.elapsed = 0.0

    def now(self) -> float:
        return self.elapsed

    def sleep(self, seconds: float) -> None:
        self.elapsed += seconds


class _TestGate:
    def evidence(self, ci_status: dict[str, Any], dry_run: bool = False) -> tuple[float, bool]:
        del ci_status, dry_run
        return 1.0, False

    def needs_ci_registration(self) -> bool:
        return False


def _pending_status(check_name: str = "ci", source: str = "github_cli") -> dict[str, Any]:
    return {
        "all_passed": False,
        "passed": 0,
        "failed": 0,
        "pending": 1,
        "total": 1,
        "source": source,
        "checks": [{"name": check_name, "bucket": "pending"}],
    }


def _green_status(check_name: str = "ci") -> dict[str, Any]:
    return {
        "all_passed": True,
        "passed": 1,
        "failed": 0,
        "pending": 0,
        "total": 1,
        "source": "github_cli",
        "checks": [{"name": check_name, "bucket": "pass"}],
    }


def _make_inputs(
    probe_ci: Callable[[], dict[str, Any]],
    clock: _FakeClock,
    *,
    budget_seconds: float = 30.0,
    poll_interval: float = 5.0,
    defer_ci_settle: bool = False,
) -> CiInspectionInputs:
    return CiInspectionInputs(
        repo_dir="/repo",
        review_target="feature",
        proxy_env={},
        github=SimpleNamespace(available=True),
        test_gate=_TestGate(),
        ci_policy=CiWaitPolicy(budget_seconds, poll_interval, clock=clock.now, sleep=clock.sleep),
        probe_ci=probe_ci,
        wait_registration=lambda *_args, **_kwargs: None,
        pr_allowed=True,
        ci_registration_timeout=30.0,
        ci_poll_interval=poll_interval,
        clock=clock.now,
        sleep=clock.sleep,
        defer_ci_settle=defer_ci_settle,
    )


def test_inspect_ci_records_review_ci_wait_step_timing_when_pending_ci_settles(tmp_path: Path) -> None:
    clock = _FakeClock()
    statuses = iter([_pending_status(), _green_status()])
    context = unreduced_agent_context(repo_dir=str(tmp_path))

    inspect_ci(_make_inputs(lambda: next(statuses), clock, budget_seconds=30.0, poll_interval=5.0), context)

    expected = {
        "stage": "review",
        "wall_seconds": 5.0,
        "metadata": {"exhausted": False, "pending_checks": []},
    }
    assert context.step_timings["review_ci_wait"] == expected

    saved = save_checkpoint(context, str(tmp_path / "checkpoint.json"))
    reloaded = load_checkpoint(saved)
    assert reloaded.context.step_timings["review_ci_wait"] == expected

    summary_lines = [line for line in context.logs if "[Review Loop] CI wait settled after 5s:" in line]
    assert len(summary_lines) == 1


def test_inspect_ci_accumulates_review_ci_wait_across_iterations(tmp_path: Path) -> None:
    clock = _FakeClock()
    context = unreduced_agent_context(repo_dir=str(tmp_path))

    first_statuses = iter([_pending_status("ci"), _green_status("ci")])
    inspect_ci(_make_inputs(lambda: next(first_statuses), clock, budget_seconds=30.0, poll_interval=5.0), context)

    inspect_ci(
        _make_inputs(lambda: _pending_status("lint"), clock, budget_seconds=3.0, poll_interval=3.0),
        context,
        reset_ci_wait=True,
    )

    assert context.step_timings["review_ci_wait"] == {
        "stage": "review",
        "wall_seconds": 8.0,
        "metadata": {"exhausted": True, "pending_checks": ["lint"]},
    }


def test_inspect_ci_omits_review_ci_wait_when_settle_returns_none(tmp_path: Path) -> None:
    clock = _FakeClock()

    green_context = unreduced_agent_context(repo_dir=str(tmp_path))
    inspect_ci(_make_inputs(_green_status, clock), green_context)
    assert "review_ci_wait" not in green_context.step_timings

    deferred_context = unreduced_agent_context(repo_dir=str(tmp_path))
    inspect_ci(_make_inputs(_pending_status, clock, defer_ci_settle=True), deferred_context)
    assert "review_ci_wait" not in deferred_context.step_timings

    local_context = unreduced_agent_context(repo_dir=str(tmp_path))
    inspect_ci(_make_inputs(lambda: _pending_status(source="local_tests"), clock), local_context)
    assert "review_ci_wait" not in local_context.step_timings
