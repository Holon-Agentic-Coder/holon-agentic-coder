from __future__ import annotations

import pytest
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.github.ci_final_head import FinalHeadSeams, check_final_head_ci
from sandbox_executor.flow.github.ci_policy import summarise_ci_checks
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy

from tests.flow.github.fake_github import FakeGitHub

BRANCH = "I-1-x/P-2-y/E-3-z/_"


def _registered_status(checks: list[dict]) -> dict:
    return summarise_ci_checks(checks)


def _pending_status() -> dict:
    return _registered_status([{"name": "unit", "bucket": "pending", "state": "PENDING"}])


def _passed_status() -> dict:
    return _registered_status([{"name": "unit", "bucket": "pass", "state": "SUCCESS"}])


def _unreadable_status() -> dict:
    return {"source": "unregistered", "total": 0, "pending": 0, "checks": []}


class ScriptedProbe:
    def __init__(self, statuses: list[dict]) -> None:
        self.statuses = statuses
        self.calls = 0
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> dict:
        self.calls += 1
        # why: the final status repeats forever so a list ending in the unreadable record means "unreadable forever"
        if len(self.statuses) > 1:
            return self.statuses.pop(0)
        return self.statuses[0]

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _seams(probe: ScriptedProbe, budget: float) -> FinalHeadSeams:
    return FinalHeadSeams(
        policy=CiWaitPolicy(budget, clock=lambda: probe.now, sleep=probe.sleep),
        probe=probe,
        detail_lookup=lambda check: None,
        registration_timeout=0,
        pushed_head=lambda: None,
        github=FakeGitHub(),
    )


def _record(tmp_path, probe: ScriptedProbe, budget: float = 600.0) -> dict:
    context = FlowContext(repo_dir=str(tmp_path), execution_branch=BRANCH, agent="a", model="m")
    return check_final_head_ci(context, str(tmp_path), BRANCH, _seams(probe, budget))


def test_transient_unreadable_poll_does_not_end_the_final_head_wait(tmp_path) -> None:
    probe = ScriptedProbe([_pending_status(), _unreadable_status(), _passed_status()])
    record = _record(tmp_path, probe)
    assert record["state"] == "success"
    assert probe.calls == 3


def test_persistently_unreadable_polls_end_pending_not_unmeasured(tmp_path) -> None:
    probe = ScriptedProbe([_pending_status(), _unreadable_status()])
    record = _record(tmp_path, probe, budget=30.0)
    assert record["state"] == "unknown"
    assert record["reason"].startswith("CI checks were still pending")
    assert "not measured" not in record["reason"]
    assert record["ci_wait"]["state"] == "pending"


def test_skipped_bookkeeping_gated_checks_with_passing_code_scanning_classify_success(tmp_path) -> None:
    status = summarise_ci_checks(
        [
            {"name": "bookkeeping gate", "bucket": "skipping", "state": "SKIPPED"},
            {"name": "Analyze (python)", "workflow": "CodeQL", "bucket": "pass", "state": "SUCCESS"},
        ]
    )
    probe = ScriptedProbe([status])
    record = _record(tmp_path, probe)
    assert record["state"] == "success"
    assert "not measured" not in record["reason"]