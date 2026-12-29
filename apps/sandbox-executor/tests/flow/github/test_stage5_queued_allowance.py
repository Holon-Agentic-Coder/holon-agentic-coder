from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.budgets import ENV_REVIEW_CI_WAIT
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.github import ci_final_head
from sandbox_executor.flow.github.ci_final_head import FinalHeadSeams, check_final_head_ci
from sandbox_executor.flow.github.ci_final_head_seams import _FinalHeadCheck
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.review import merged_head_gate
from sandbox_executor.flow.review.merged_head_gate import MergedHeadSeams, gate_merged_head_ci

from tests.flow.github.fake_github import FakeGitHub

BRANCH = "I-1-x/P-2-y/E-3-z/_"
MERGED = "c" * 40
POLL_SECONDS = 30.0
CREDIT_LINE_START = "Merged-head CI wait credited"

HeadTimeline = Callable[[float], list[dict[str, Any]]]


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def policy(self, budget: float, allowance: float) -> CiWaitPolicy:
        return CiWaitPolicy(
            budget,
            poll_interval=POLL_SECONDS,
            ceiling=POLL_SECONDS,
            clock=self.clock,
            sleep=self.sleep,
            queued_allowance_seconds=allowance,
        )


def _check(check_run_id: int, name: str, status: str, conclusion: str = "", **extra: Any) -> dict[str, Any]:
    return {
        "check_run_id": check_run_id,
        "run_id": str(40 + check_run_id),
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "head_sha": MERGED,
        **extra,
    }


def _gate(
    tmp_path: Path, timeline: HeadTimeline, budget: float, allowance: float
) -> tuple[dict[str, Any], float, list[str]]:
    fake = FakeClock()
    seams = MergedHeadSeams(
        policy=fake.policy(budget, allowance),
        probe=lambda _sha: timeline(fake.now),
        rerun_dispatcher=lambda _run_id: True,
        registration_timeout=0.0,
    )
    context = FlowContext(repo_dir=str(tmp_path), execution_branch=BRANCH, agent="a", model="m")
    record = gate_merged_head_ci(context, str(tmp_path), MERGED, seams)
    return record, fake.now, [line for line in context.logs if CREDIT_LINE_START in line]


def _queued_then_running(now: float) -> list[dict[str, Any]]:
    if now < 300.0:
        return [_check(1, "unit (macos-14)", "queued")]
    if now < 600.0:
        return [_check(1, "unit (macos-14)", "in_progress")]
    return [_check(1, "unit (macos-14)", "completed", "success")]


def test_merged_head_queued_time_is_credited_until_the_check_starts(tmp_path: Path) -> None:
    record, ended_at, credit_lines = _gate(tmp_path, _queued_then_running, budget=400.0, allowance=400.0)

    assert record["state"] == "passed"
    assert ended_at == 600.0
    assert len(credit_lines) == 1
    assert credit_lines[0].endswith(
        "Merged-head CI wait credited 300s while every pending check sat queued for a runner (allowance 400s)."
    )


def test_merged_head_finished_sibling_in_running_suite_keeps_the_credit(tmp_path: Path) -> None:
    finished_linux = _check(2, "unit (ubuntu-24.04)", "completed", "success", suite_status="in_progress")

    record, ended_at, credit_lines = _gate(
        tmp_path, lambda _now: [finished_linux, _check(1, "unit (macos-14)", "queued")], budget=300.0, allowance=300.0
    )

    assert record["state"] == "pending"
    assert ended_at == 600.0
    assert len(credit_lines) == 1


def test_merged_head_running_check_is_charged_to_the_budget(tmp_path: Path) -> None:
    record, ended_at, credit_lines = _gate(
        tmp_path, lambda _now: [_check(2, "unit (ubuntu-24.04)", "in_progress")], budget=300.0, allowance=300.0
    )

    assert record["state"] == "pending"
    assert ended_at == 300.0
    assert credit_lines == []


def test_merged_head_queued_check_beside_a_running_one_is_charged(tmp_path: Path) -> None:
    record, ended_at, credit_lines = _gate(
        tmp_path,
        lambda _now: [_check(1, "unit (macos-14)", "queued"), _check(2, "unit (ubuntu-24.04)", "in_progress")],
        budget=300.0,
        allowance=300.0,
    )

    assert record["state"] == "pending"
    assert ended_at == 300.0
    assert credit_lines == []


def test_merged_head_credit_stops_at_the_allowance(tmp_path: Path) -> None:
    record, ended_at, credit_lines = _gate(
        tmp_path, lambda _now: [_check(1, "unit (macos-14)", "queued")], budget=300.0, allowance=120.0
    )

    assert record["state"] == "pending"
    assert ended_at == 420.0
    assert len(credit_lines) == 1
    assert "credited 120s" in credit_lines[0]


def test_merged_head_zero_allowance_charges_queued_time(tmp_path: Path) -> None:
    record, ended_at, credit_lines = _gate(
        tmp_path, lambda _now: [_check(1, "unit (macos-14)", "queued")], budget=300.0, allowance=0.0
    )

    assert record["state"] == "pending"
    assert ended_at == 300.0
    assert credit_lines == []


def test_both_stage5_default_policies_grant_an_allowance_equal_to_the_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV_REVIEW_CI_WAIT, "900")
    final_head_check = _FinalHeadCheck(
        FlowContext(repo_dir=str(tmp_path), execution_branch=BRANCH, agent="a", model="m"),
        str(tmp_path),
        BRANCH,
        FinalHeadSeams(probe=lambda: {}),
        FakeGitHub(),
    )

    merged_head_policy = merged_head_gate._default_policy("/repo", MergedHeadSeams(probe=lambda _sha: []))
    final_head_policy = ci_final_head._default_policy(final_head_check)

    for policy in (merged_head_policy, final_head_policy):
        assert policy.budget_seconds == 900.0
        assert policy.queued_allowance_seconds == 900.0


@pytest.mark.parametrize(
    ("status", "state"), [("queued", "QUEUED"), ("in_progress", "PENDING"), ("waiting", "PENDING")]
)
def test_commit_probe_reports_a_queued_check_run_as_queued(status: str, state: str) -> None:
    pr_check = ci_final_head._as_pr_check(_check(1, "unit (macos-14)", status), {})

    assert pr_check["bucket"] == "pending"
    assert pr_check["state"] == state


def _queued_pr_status() -> dict[str, Any]:
    queued = {"name": "unit (macos-14)", "bucket": "pending", "state": "QUEUED", "link": ""}
    return {"source": "github_cli", "total": 1, "failed": 0, "pending": 1, "all_passed": False, "checks": [queued]}


def test_final_head_wait_credits_time_while_every_check_is_queued(tmp_path: Path) -> None:
    fake = FakeClock()
    seams = FinalHeadSeams(
        policy=fake.policy(300.0, 300.0),
        probe=_queued_pr_status,
        registration_timeout=0,
        pushed_head=lambda: None,
    )
    context = FlowContext(repo_dir=str(tmp_path), execution_branch=BRANCH, agent="a", model="m")

    record = check_final_head_ci(context, str(tmp_path), BRANCH, seams)

    credit_lines = [line for line in context.logs if "credited 300s" in line]
    assert record["state"] == "unknown"
    assert record["ci_wait"]["waited_seconds"] == 600.0
    assert len(credit_lines) == 1
    assert "(allowance 300s)" in credit_lines[0]
