from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

import pytest
from sandbox_executor.base_ci_capacity import CapacityRerun, capacity_rerun_probe
from sandbox_executor.flow.github import ci_head_checks

from tests.test_base_ci_gate import HEAD

Checks = list[dict[str, Any]]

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
