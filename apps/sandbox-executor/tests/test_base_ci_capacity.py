from __future__ import annotations

import copy
import logging
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.base_ci_capacity import CapacityRerun, capacity_rerun_probe
from sandbox_executor.base_ci_gate import (
    BASE_CI_PENDING_ENV,
    BASE_CI_POLL_SECONDS,
    BASE_CI_WAIT_SECONDS,
    BaseCiVerdict,
    check_base_ci,
)
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github import ci_head_checks

from tests.test_base_ci_gate import HEAD, FakeBase

Checks = list[dict[str, Any]]

BASE_CI_RECORD_KEYS = {"branch", "head_sha", "verdict", "failing_checks", "pending_checks", "repairs_base"}

CANCELLED_AGAIN_NAME = "unit (capacity cancel, re-run once as run 900, cancelled again)"
DISPATCH_REFUSED_NAME = "unit (capacity cancel, re-run of run 900 could not be dispatched)"


def _check(
    check_run_id: int | None,
    name: str = "unit",
    conclusion: str = "success",
    run_id: str | None = "900",
    status: str = "completed",
) -> dict[str, Any]:
    return {
        "check_run_id": check_run_id,
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "run_id": run_id,
        "suite_status": status,
    }


def _cancelled(check_run_id: int | None, name: str = "unit", run_id: str | None = "900") -> dict[str, Any]:
    return _check(check_run_id, name, "cancelled", run_id)


def _queued(check_run_id: int, name: str = "unit", run_id: str | None = "900") -> dict[str, Any]:
    return _check(check_run_id, name, "", run_id, "queued")


def _running(check_run_id: int, name: str = "macos", run_id: str = "901") -> dict[str, Any]:
    return _check(check_run_id, name, "", run_id, "in_progress")


def _sibling_done(check_run_id: int, name: str = "macos", run_id: str = "901") -> dict[str, Any]:
    return _check(check_run_id, name, "success", run_id)


@dataclass
class ScriptedProbe:
    answers: list[Checks | None]
    readings: int = 0

    def __call__(self, _sha: str) -> Checks | None:
        self.readings += 1
        return self.answers[min(self.readings, len(self.answers)) - 1]


@dataclass
class FakeCapacity:
    check_runs_with_a_step: frozenset[int] = frozenset()
    refused_run_ids: frozenset[str] = frozenset()
    asked_check_runs: list[int | None] = field(default_factory=list)
    rerun_run_ids: list[str] = field(default_factory=list)

    def no_step_ran(self, check: Any) -> bool:
        self.asked_check_runs.append(check.get("check_run_id"))
        return check.get("check_run_id") not in self.check_runs_with_a_step

    def rerun(self, run_id: str) -> bool:
        self.rerun_run_ids.append(run_id)
        return run_id not in self.refused_run_ids

    def as_capacity_rerun(self) -> CapacityRerun:
        return CapacityRerun(no_step_ran=self.no_step_ran, rerun=self.rerun)


@dataclass
class WrappedProbe:
    capacity: FakeCapacity
    answers: list[Checks | None]
    log_lines: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.read = capacity_rerun_probe(
            ScriptedProbe(self.answers),
            self.capacity.as_capacity_rerun(),
            ci_head_checks.is_cancelled,
            ci_head_checks.is_failed,
            self.log_lines.append,
        )

    def readings(self, count: int) -> list[Checks | None]:
        return [self.read(HEAD) for _ in range(count)]


def _wrapped(answers: list[Checks | None], capacity: FakeCapacity | None = None) -> WrappedProbe:
    return WrappedProbe(capacity or FakeCapacity(), answers)


def test_capacity_cancel_is_rerun_once_and_then_turns_green() -> None:
    answers: list[Checks | None] = [[_cancelled(11)], [_cancelled(11)], [_queued(12)], [_check(12)]]
    answers_before = copy.deepcopy(answers)
    wrapped = _wrapped(answers)

    first, second, third, fourth = wrapped.readings(4)

    shown_as_pending = [{**_cancelled(11), "status": "queued", "conclusion": ""}]
    assert (first, second) == (shown_as_pending, shown_as_pending)
    assert (third, fourth) == ([_queued(12)], [_check(12)])
    assert wrapped.capacity.rerun_run_ids == ["900"]
    assert len(wrapped.log_lines) == 1
    assert wrapped.log_lines[0].startswith("Base CI gate:")
    assert "unit" in wrapped.log_lines[0]
    assert "900" in wrapped.log_lines[0]
    assert answers == answers_before


def test_two_cancelled_checks_of_one_run_cause_one_dispatch() -> None:
    wrapped = _wrapped([[_cancelled(11, "unit"), _cancelled(12, "hygiene")]])

    (shown,) = wrapped.readings(1)

    assert wrapped.capacity.rerun_run_ids == ["900"]
    assert shown is not None
    assert [(check["name"], check["status"], check["conclusion"]) for check in shown] == [
        ("unit", "queued", ""),
        ("hygiene", "queued", ""),
    ]


def test_cancelled_checks_of_two_runs_are_dispatched_in_first_seen_order_with_one_log_line() -> None:
    answer = [_cancelled(11, "unit", "902"), _cancelled(12, "hygiene", "901"), _cancelled(13, "macos", "902")]
    wrapped = _wrapped([answer])

    wrapped.readings(2)

    assert wrapped.capacity.rerun_run_ids == ["902", "901"]
    assert len(wrapped.log_lines) == 1
    assert all(named in wrapped.log_lines[0] for named in ("unit", "hygiene", "macos", "902", "901"))


def test_failed_job_next_to_a_cancelled_one_is_never_rerun() -> None:
    answer = [_cancelled(11), _check(12, "hygiene", "failure")]
    wrapped = _wrapped([answer])

    assert wrapped.readings(2) == [answer, answer]
    assert wrapped.capacity.asked_check_runs == []
    assert wrapped.capacity.rerun_run_ids == []
    assert wrapped.log_lines == []


def test_cancelled_job_that_ran_a_step_is_never_rerun() -> None:
    answer = [_cancelled(11)]
    wrapped = _wrapped([answer], FakeCapacity(check_runs_with_a_step=frozenset({11})))

    assert wrapped.readings(2) == [answer, answer]
    assert wrapped.capacity.rerun_run_ids == []
    assert wrapped.log_lines == []


def test_capacity_cancel_next_to_a_cancelled_job_that_ran_a_step_is_never_rerun() -> None:
    answer = [_cancelled(11, "unit"), _cancelled(12, "hygiene", "901")]
    wrapped = _wrapped([answer], FakeCapacity(check_runs_with_a_step=frozenset({12})))

    assert wrapped.readings(1) == [answer]
    assert wrapped.capacity.rerun_run_ids == []


@pytest.mark.parametrize("run_id", [None, ""])
def test_cancelled_check_without_run_id_is_never_rerun_and_never_looked_up(run_id: str | None) -> None:
    answer = [_cancelled(11, "unit", run_id), _cancelled(12, "hygiene")]
    wrapped = _wrapped([answer])

    assert wrapped.readings(1) == [answer]
    assert wrapped.capacity.asked_check_runs == []
    assert wrapped.capacity.rerun_run_ids == []


def test_second_cancel_names_the_capacity_cancel_and_the_rerun() -> None:
    wrapped = _wrapped([[_cancelled(11)], [_cancelled(12)]])

    _first, second, third = wrapped.readings(3)

    assert second == [{**_cancelled(12), "name": CANCELLED_AGAIN_NAME}]
    assert third == second
    assert second is not None
    assert ci_head_checks.is_cancelled(second[0])
    assert wrapped.capacity.rerun_run_ids == ["900"]
    assert wrapped.capacity.asked_check_runs == [11]


def test_refused_dispatch_names_the_run_and_is_not_dispatched_again() -> None:
    wrapped = _wrapped([[_cancelled(11)]], FakeCapacity(refused_run_ids=frozenset({"900"})))

    first, second = wrapped.readings(2)

    assert first == [{**_cancelled(11), "name": DISPATCH_REFUSED_NAME}]
    assert second == first
    assert wrapped.capacity.rerun_run_ids == ["900"]
    assert wrapped.capacity.asked_check_runs == [11]
    assert len(wrapped.log_lines) == 1
    assert "re-run of run 900 could not be dispatched" in wrapped.log_lines[0]


def test_one_refused_dispatch_leaves_the_other_run_rerun() -> None:
    capacity = FakeCapacity(refused_run_ids=frozenset({"900"}))
    wrapped = _wrapped([[_cancelled(11, "unit"), _cancelled(12, "hygiene", "901")]], capacity)

    (shown,) = wrapped.readings(1)

    assert shown == [
        {**_cancelled(11), "name": DISPATCH_REFUSED_NAME},
        {**_cancelled(12, "hygiene", "901"), "status": "queued", "conclusion": ""},
    ]


def test_unreadable_checks_pass_through_before_and_after_a_dispatch() -> None:
    assert _wrapped([None]).readings(1) == [None]

    wrapped = _wrapped([[_cancelled(11)], None])

    assert wrapped.readings(2)[1] is None
    assert wrapped.capacity.rerun_run_ids == ["900"]


@pytest.mark.parametrize(
    "answer",
    [
        [_check(11), _check(12, "hygiene")],
        [_check(11), _queued(12, "hygiene")],
        [_check(11), _check(12, "hygiene", "", "900", "in_progress")],
        [],
    ],
    ids=["all-green", "queued", "in-progress", "no-checks"],
)
def test_checks_without_a_cancelled_one_pass_through_without_asking_the_capacity(answer: Checks) -> None:
    wrapped = _wrapped([answer])

    assert wrapped.readings(1) == [answer]
    assert wrapped.capacity.asked_check_runs == []
    assert wrapped.capacity.rerun_run_ids == []
    assert wrapped.log_lines == []


def test_rerun_that_ends_failed_is_returned_unchanged() -> None:
    failed_attempt = [_check(12, conclusion="failure")]
    wrapped = _wrapped([[_cancelled(11)], failed_attempt])

    assert wrapped.readings(2)[1] == failed_attempt
    assert wrapped.capacity.rerun_run_ids == ["900"]


def test_cancelled_check_next_to_a_pending_one_is_rerun() -> None:
    pending = _check(21, "macos", "", "901", "in_progress")
    wrapped = _wrapped([[_cancelled(11), pending]])

    (shown,) = wrapped.readings(1)

    assert shown == [{**_cancelled(11), "status": "queued", "conclusion": ""}, pending]
    assert wrapped.capacity.rerun_run_ids == ["900"]


def test_same_run_sibling_pending_at_dispatch_and_then_cancelled_stays_pending() -> None:
    wrapped = _wrapped([[_cancelled(11), _queued(13, "macos")], [_cancelled(11), _cancelled(13, "macos")]])

    first, second = wrapped.readings(2)

    shown_as_pending = [{**_cancelled(11), "status": "queued", "conclusion": ""}, _queued(13, "macos")]
    assert first == shown_as_pending
    assert second == [shown_as_pending[0], {**_cancelled(13, "macos"), "status": "queued", "conclusion": ""}]
    assert wrapped.capacity.rerun_run_ids == ["900"]


class AdapterWithoutCapacityRerun:
    classify_head_checks = staticmethod(ci_head_checks.classify_head_checks)
    is_failed = staticmethod(ci_head_checks.is_failed)
    is_cancelled = staticmethod(ci_head_checks.is_cancelled)
    is_pending = staticmethod(ci_head_checks.is_pending)
    suite_pending = staticmethod(ci_head_checks.suite_pending)

    def __init__(self, base: FakeBase) -> None:
        self.base = base

    def gh_head_checks_probe(self, _repo_dir: str) -> Any:
        return self.base.probe


class AdapterWithCapacityRerun(AdapterWithoutCapacityRerun):
    def __init__(self, base: FakeBase, capacity: FakeCapacity) -> None:
        super().__init__(base)
        self.capacity = capacity
        self.factory_repo_dirs: list[str] = []

    def capacity_rerun(self, repo_dir: str) -> CapacityRerun:
        self.factory_repo_dirs.append(repo_dir)
        return self.capacity.as_capacity_rerun()


@pytest.fixture(autouse=True)
def _clear_pending_budget_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(BASE_CI_PENDING_ENV, raising=False)


def _context(tmp_path: Path, dry_run: bool = False, **intent: Any) -> FlowContext:
    return FlowContext(target_worktree=str(tmp_path), intent_data=dict(intent), dry_run=dry_run, token_reduce=False)


def _gate(
    tmp_path: Path, base: FakeBase, capacity: FakeCapacity, dry_run: bool = False, **intent: Any
) -> tuple[BaseCiVerdict, list[str]]:
    context = _context(tmp_path, dry_run, **intent)
    seams = replace(base.seams(), capacity=capacity.as_capacity_rerun())
    return check_base_ci(context, ci_head_checks, seams), context.logs


def test_gate_reruns_a_capacity_cancel_once_and_proceeds_when_green_within_the_budget(tmp_path: Path) -> None:
    base = FakeBase(
        [
            [_cancelled(11), _running(31)],
            [_cancelled(11), _running(31)],
            [_queued(12), _running(31)],
            [_check(12), _sibling_done(31)],
        ]
    )
    capacity = FakeCapacity()

    verdict, logs = _gate(tmp_path, base, capacity)

    assert (verdict.verdict, verdict.proceed) == ("green", True)
    assert capacity.rerun_run_ids == ["900"]
    assert base.sleeps == [BASE_CI_POLL_SECONDS] * 3
    assert logs[-1].endswith("green; proceeding")
    assert set(verdict.as_record()) == BASE_CI_RECORD_KEYS


def test_gate_refuses_a_failed_job_as_before(tmp_path: Path) -> None:
    base = FakeBase([[_cancelled(11), _check(12, "hygiene", "failure")]])
    capacity = FakeCapacity()

    verdict, logs = _gate(tmp_path, base, capacity)

    assert (verdict.verdict, verdict.proceed, verdict.failing_checks) == ("failed", False, ("unit", "hygiene"))
    assert verdict.message() == "base main a1b2c3d is failed: unit, hygiene"
    assert logs[-1].endswith("; refusing")
    assert (capacity.asked_check_runs, capacity.rerun_run_ids, base.sleeps) == ([], [], [])


def test_gate_refuses_a_cancelled_job_that_ran_steps_as_before(tmp_path: Path) -> None:
    base = FakeBase([[_cancelled(11)]])
    capacity = FakeCapacity(check_runs_with_a_step=frozenset({11}))

    verdict, logs = _gate(tmp_path, base, capacity)

    assert (verdict.verdict, verdict.proceed, verdict.failing_checks) == ("cancelled", False, ("unit",))
    assert verdict.message() == "base main a1b2c3d is cancelled: unit"
    assert logs[-1].endswith("; refusing")
    assert (capacity.rerun_run_ids, base.sleeps) == ([], [])


def test_gate_refuses_a_second_cancel_naming_the_capacity_cancel_and_the_rerun(tmp_path: Path) -> None:
    base = FakeBase([[_cancelled(11), _running(31)], [_cancelled(12), _running(31)]])
    capacity = FakeCapacity()

    verdict, logs = _gate(tmp_path, base, capacity)

    assert (verdict.verdict, verdict.proceed, verdict.failing_checks) == ("cancelled", False, (CANCELLED_AGAIN_NAME,))
    assert "capacity cancel" in verdict.message()
    assert "re-run once as run 900" in verdict.message()
    assert logs[-1].endswith(f"{CANCELLED_AGAIN_NAME}; refusing")
    assert capacity.rerun_run_ids == ["900"]


def test_gate_waits_for_a_same_run_sibling_cancelled_under_its_old_attempt(tmp_path: Path) -> None:
    base = FakeBase(
        [
            [_cancelled(11), _queued(13, "macos"), _running(31, "lint")],
            [_cancelled(11), _cancelled(13, "macos"), _running(31, "lint")],
            [_check(12), _check(14, "macos"), _sibling_done(31, "lint")],
        ]
    )
    capacity = FakeCapacity()

    verdict, logs = _gate(tmp_path, base, capacity)

    assert (verdict.verdict, verdict.proceed) == ("green", True)
    assert capacity.rerun_run_ids == ["900"]
    assert logs[-1].endswith("green; proceeding")


def test_dry_run_never_asks_or_reruns_and_logs_the_first_reading(tmp_path: Path) -> None:
    base = FakeBase([[_cancelled(11)]])
    capacity = FakeCapacity()

    verdict, logs = _gate(tmp_path, base, capacity, dry_run=True)

    assert (verdict.verdict, verdict.proceed) == ("cancelled", True)
    assert logs[-1].endswith("base main a1b2c3d is cancelled: unit; dry run; not refusing")
    assert (capacity.asked_check_runs, capacity.rerun_run_ids, base.sleeps) == ([], [], [])


def test_dry_run_never_builds_the_adapter_capacity_rerun(tmp_path: Path) -> None:
    base = FakeBase([[_cancelled(11)]])
    adapter = AdapterWithCapacityRerun(base, FakeCapacity())

    verdict = check_base_ci(_context(tmp_path, dry_run=True), adapter, replace(base.seams(), probe=None))

    assert verdict.verdict == "cancelled"
    assert adapter.factory_repo_dirs == []
    assert adapter.capacity.rerun_run_ids == []


def test_injected_probe_without_capacity_never_calls_the_adapter_factory(tmp_path: Path) -> None:
    base = FakeBase([[_cancelled(11)]])
    adapter = AdapterWithCapacityRerun(base, FakeCapacity())

    verdict = check_base_ci(_context(tmp_path), adapter, base.seams())

    assert (verdict.verdict, verdict.proceed, verdict.failing_checks) == ("cancelled", False, ("unit",))
    assert adapter.factory_repo_dirs == []
    assert adapter.capacity.rerun_run_ids == []


def test_gate_without_injected_probe_uses_the_adapter_capacity_rerun(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    base = FakeBase([[_cancelled(11), _running(31)], [_queued(12), _running(31)], [_check(12), _sibling_done(31)]])
    adapter = AdapterWithCapacityRerun(base, FakeCapacity())

    with caplog.at_level(logging.INFO, logger="sandbox_executor.base_ci_capacity"):
        verdict = check_base_ci(_context(tmp_path), adapter, replace(base.seams(), probe=None))

    assert (verdict.verdict, verdict.proceed) == ("green", True)
    assert adapter.factory_repo_dirs == [str(tmp_path)]
    assert adapter.capacity.rerun_run_ids == ["900"]
    rerun_lines = [record.getMessage() for record in caplog.records if record.name.endswith("base_ci_capacity")]
    assert len(rerun_lines) == 1
    assert rerun_lines[0].startswith("Base CI gate: capacity cancel with no step run on unit")
    assert "900" in rerun_lines[0]


def test_adapter_without_capacity_rerun_refuses_a_cancelled_base_as_before(tmp_path: Path) -> None:
    base = FakeBase([[_cancelled(11)]])

    verdict = check_base_ci(_context(tmp_path), AdapterWithoutCapacityRerun(base), replace(base.seams(), probe=None))

    assert (verdict.verdict, verdict.proceed, verdict.failing_checks) == ("cancelled", False, ("unit",))
    assert base.sleeps == []


def test_rerun_still_pending_when_the_budget_ends_is_refused_as_pending(tmp_path: Path) -> None:
    base = FakeBase([[_cancelled(11), _running(31)]])
    capacity = FakeCapacity()

    verdict, logs = _gate(tmp_path, base, capacity)

    assert (verdict.verdict, verdict.proceed, verdict.pending_checks) == ("pending", False, ("unit", "macos"))
    assert sum(base.sleeps) == BASE_CI_WAIT_SECONDS == 1200
    assert "is pending after 1200 s: unit" in verdict.message()
    assert logs[-1].endswith("; refusing")
    assert capacity.rerun_run_ids == ["900"]


def test_gate_refuses_a_refused_dispatch_as_cancelled(tmp_path: Path) -> None:
    base = FakeBase([[_cancelled(11)]])
    capacity = FakeCapacity(refused_run_ids=frozenset({"900"}))

    verdict, _logs = _gate(tmp_path, base, capacity)

    assert (verdict.verdict, verdict.proceed, verdict.failing_checks) == ("cancelled", False, (DISPATCH_REFUSED_NAME,))
    assert "could not be dispatched" in verdict.message()
    assert (capacity.rerun_run_ids, base.sleeps) == (["900"], [])


def test_capacity_cancel_that_appears_during_the_wait_is_rerun_and_proceeds_when_green(tmp_path: Path) -> None:
    base = FakeBase(
        [
            [_queued(11), _running(31)],
            [_cancelled(11), _running(31)],
            [_cancelled(11), _running(31)],
            [_queued(12), _running(31)],
            [_check(12), _sibling_done(31)],
        ]
    )
    capacity = FakeCapacity()

    verdict, _logs = _gate(tmp_path, base, capacity)

    assert (verdict.verdict, verdict.proceed) == ("green", True)
    assert capacity.rerun_run_ids == ["900"]
    assert base.sleeps == [BASE_CI_POLL_SECONDS] * 4


def test_second_cancel_still_proceeds_for_the_repair_intent(tmp_path: Path) -> None:
    base = FakeBase([[_cancelled(11), _running(31)], [_cancelled(12), _running(31)]])

    verdict, logs = _gate(tmp_path, base, FakeCapacity(), repairs_base=True)

    assert (verdict.verdict, verdict.proceed, verdict.repairs_base) == ("cancelled", True, True)
    assert logs[-1].endswith("proceeding because repairs_base is true")


def test_capacity_cancel_rerun_with_only_runnerless_legs_left_proceeds_as_queued_only(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    base = FakeBase([[_cancelled(11)]])
    capacity = FakeCapacity()

    with caplog.at_level(logging.INFO, logger="sandbox_executor.base_ci_capacity"):
        verdict, logs = _gate(tmp_path, base, capacity)

    assert capacity.rerun_run_ids == ["900"]
    rerun_lines = [record.getMessage() for record in caplog.records if record.name.endswith("base_ci_capacity")]
    assert len(rerun_lines) == 1
    assert rerun_lines[0].startswith("Base CI gate: capacity cancel with no step run on unit")
    assert (verdict.verdict, verdict.proceed) == ("queued_only", True)
    assert base.sleeps == []
    assert logs[-1].endswith("queued_only; only checks still waiting for a runner remain; proceeding")
