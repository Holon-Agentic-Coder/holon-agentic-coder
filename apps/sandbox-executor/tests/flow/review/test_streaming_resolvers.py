from __future__ import annotations

from typing import Any

from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy, _settled_check_rows, wait_for_pending_ci

HYGIENE, UNIT, LINT = "Test - Hygiene", "Test - Unit", "Lint"


def _check(name: str, bucket: str, run_id: str = "") -> dict[str, Any]:
    link = f"https://github.com/o/r/actions/runs/{run_id}/job/1" if run_id else ""
    state = "CANCELLED" if bucket == "cancel" else bucket.upper()
    return {"name": name, "bucket": bucket, "state": state, "link": link}


def _status(*checks: dict[str, Any]) -> dict[str, Any]:
    buckets = [check["bucket"] for check in checks]
    return {
        "source": "github_cli",
        "total": len(checks),
        "passed": buckets.count("pass"),
        "failed": buckets.count("fail") + buckets.count("cancel"),
        "pending": buckets.count("pending"),
        "checks": list(checks),
    }


def _context() -> FlowContext:
    return FlowContext(repo_dir="/nonexistent", agent="a", model="m", token_reduce=False)


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        self.sleeps.append(seconds)


def _policy(clock: _FakeClock, budget: float = 300.0, on_transition: Any = None) -> CiWaitPolicy:
    return CiWaitPolicy(budget, 5.0, clock=clock.clock, sleep=clock.sleep, on_transition=on_transition)


def test_transition_callback_fires_once_per_finished_check_at_the_right_poll() -> None:
    clock = _FakeClock()
    polls = [
        _status(_check(HYGIENE, "fail", "101"), _check(LINT, "pending"), _check(UNIT, "pending")),
        _status(_check(HYGIENE, "fail", "101"), _check(LINT, "pass"), _check(UNIT, "pending")),
        _status(_check(HYGIENE, "fail", "101"), _check(LINT, "pass"), _check(UNIT, "fail", "102")),
    ]
    seen: list[list[str]] = []
    calls = [0]

    def probe() -> dict[str, Any]:
        calls[0] += 1
        return polls[min(calls[0], len(polls) - 1)]

    def on_transition(finished: list[dict[str, Any]]) -> None:
        seen.append([str(check.get("name")) for check in finished])

    _, result = wait_for_pending_ci(
        _context(), probe, dict(polls[0]), _policy(clock, on_transition=on_transition), stop_on_failure=False
    )

    assert seen == [[LINT], [UNIT]]
    assert result.pending_checks == ()
    assert clock.sleeps[0] == 5.0


def test_pending_polling_continues_after_a_failure_so_fail_fast_stays_off() -> None:
    clock = _FakeClock()
    polls = [
        _status(_check(HYGIENE, "fail", "101"), _check(UNIT, "pending")),
        _status(_check(HYGIENE, "fail", "101"), _check(UNIT, "pending")),
        _status(_check(HYGIENE, "fail", "101"), _check(UNIT, "pass")),
    ]
    transitions: list[list[str]] = []
    calls = [0]

    def probe() -> dict[str, Any]:
        calls[0] += 1
        return polls[min(calls[0], len(polls) - 1)]

    def on_transition(finished: list[dict[str, Any]]) -> None:
        transitions.append([str(check.get("name")) for check in finished])

    status, _result = wait_for_pending_ci(
        _context(), probe, dict(polls[0]), _policy(clock, on_transition=on_transition), stop_on_failure=False
    )

    assert status["failed"] == 1
    assert status["pending"] == 0
    assert clock.sleeps == [5.0, 10.0]
    assert transitions == [[UNIT]]


def test_callback_exceptions_never_break_the_wait_and_default_behaviour_is_unchanged() -> None:
    clock = _FakeClock()
    polls = [
        _status(_check(HYGIENE, "fail", "101"), _check(UNIT, "pending")),
        _status(_check(HYGIENE, "fail", "101"), _check(UNIT, "pass")),
    ]

    def probe() -> dict[str, Any]:
        return polls[min(len(clock.sleeps), len(polls) - 1)]

    def broken(_finished: list[dict[str, Any]]) -> None:
        raise RuntimeError("listener exploded")

    with_callback, with_result = wait_for_pending_ci(
        _context(), probe, dict(polls[0]), _policy(clock, on_transition=broken), stop_on_failure=False
    )
    plain_clock = _FakeClock()

    def plain_probe() -> dict[str, Any]:
        return polls[min(len(plain_clock.sleeps), len(polls) - 1)]

    without_callback, without_result = wait_for_pending_ci(
        _context(), plain_probe, dict(polls[0]), _policy(plain_clock), stop_on_failure=False
    )

    assert with_result.exhausted == without_result.exhausted is False
    assert with_callback == without_callback
    assert plain_clock.sleeps == clock.sleeps


def test_settled_check_rows_expose_name_conclusion_and_run_id_for_the_fixed_run() -> None:
    settled = _status(_check(HYGIENE, "fail", "101"), _check(LINT, "pass"), _check(UNIT, "pending"))
    rows = {row["name"]: row for row in _settled_check_rows(settled)}

    assert rows[HYGIENE]["conclusion"] == "fail"
    assert rows[HYGIENE]["run_id"] == "101"
    assert rows[LINT]["conclusion"] == "pass"
    assert UNIT not in rows
