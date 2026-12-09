from __future__ import annotations

from collections.abc import Mapping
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
from sandbox_executor.flow.review.merged_head_gate import (
    MergedHeadSeams,
    format_merged_head_ci,
    gate_merged_head_ci,
    gate_record,
)

from tests.flow.github.fake_github import FakeGitHub

BRANCH = "I-1-x/P-2-y/E-3-z/_"
MERGED = "b" * 40
CHECK_NAME = "unit (macos-14)"
SLOWEST_SUFFIX = f"; slowest check '{CHECK_NAME}' queued 790s, ran 503s"
RUN_VIEW = {
    "createdAt": "2026-12-01T10:00:00Z",
    "jobs": [{"name": CHECK_NAME, "startedAt": "2026-12-01T10:13:10Z", "completedAt": "2026-12-01T10:21:33Z"}],
}


def _head_check(status: str, conclusion: str) -> dict[str, Any]:
    return {
        "check_run_id": 7,
        "name": CHECK_NAME,
        "status": status,
        "conclusion": conclusion,
        "head_sha": MERGED,
        "check_suite_id": 0,
        "run_id": "42",
    }


PENDING_HEAD_CHECK = _head_check("in_progress", "")
PASSED_HEAD_CHECK = _head_check("completed", "success")


class FakeTimingLookup:
    def __init__(self, answer: Mapping[str, Any] | None) -> None:
        self.answer = answer
        self.calls: list[Mapping[str, Any]] = []

    def __call__(self, check: Mapping[str, Any]) -> Mapping[str, Any] | None:
        self.calls.append(check)
        return self.answer


class FakeCi:
    def __init__(self, *polls: Any) -> None:
        self.polls = list(polls)
        self.now = 0.0

    def next_poll(self, *_: Any) -> Any:
        return self.polls.pop(0) if len(self.polls) > 1 else self.polls[0]

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def policy(self, lookup: FakeTimingLookup | None) -> CiWaitPolicy:
        return CiWaitPolicy(600.0, clock=lambda: self.now, sleep=self.sleep, check_timing=lookup)


def _context(tmp_path: Path) -> FlowContext:
    return FlowContext(repo_dir=str(tmp_path), execution_branch=BRANCH, agent="a", model="m")


def _settled_merged_head(tmp_path: Path, lookup: FakeTimingLookup | None) -> dict[str, Any]:
    ci = FakeCi([PENDING_HEAD_CHECK], [PASSED_HEAD_CHECK])
    seams = MergedHeadSeams(
        policy=ci.policy(lookup), probe=ci.next_poll, rerun_dispatcher=lambda _run_id: True, registration_timeout=0.0
    )
    return gate_merged_head_ci(_context(tmp_path), str(tmp_path), MERGED, seams)


def test_settled_merged_head_line_names_check_that_queued_longer_than_it_ran(tmp_path: Path) -> None:
    record = _settled_merged_head(tmp_path, FakeTimingLookup(RUN_VIEW))

    assert record["state"] == "passed"
    assert record["slowest_check"] == SLOWEST_SUFFIX
    assert format_merged_head_ci(record).endswith(f"{CHECK_NAME} (run 42, check run 7): success{SLOWEST_SUFFIX}")


def test_settled_merged_head_suffix_precedes_rerun_and_reason_parts() -> None:
    record = {**gate_record("failed", MERGED, [PASSED_HEAD_CHECK], ["42"], "flaky"), "slowest_check": SLOWEST_SUFFIX}

    assert f"success{SLOWEST_SUFFIX}; re-triggered: 42 (flaky)" in format_merged_head_ci(record)


@pytest.mark.parametrize("lookup", [None, FakeTimingLookup(None)], ids=["no-lookup", "lookup-fails"])
def test_merged_head_record_and_line_are_unchanged_without_timing(
    tmp_path: Path, lookup: FakeTimingLookup | None
) -> None:
    record = _settled_merged_head(tmp_path, lookup)

    assert "slowest_check" not in record
    assert record == gate_record("passed", MERGED, [PASSED_HEAD_CHECK], [], "")
    assert "slowest check" not in format_merged_head_ci(record)


def test_merged_head_timing_is_read_once_per_run_not_per_poll(tmp_path: Path) -> None:
    lookup = FakeTimingLookup(RUN_VIEW)

    _settled_merged_head(tmp_path, lookup)

    assert len(lookup.calls) == 1
    assert lookup.calls[0]["link"] == "/actions/runs/42"


def test_merged_head_default_policy_reads_timing_only_with_the_real_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV_REVIEW_CI_WAIT, raising=False)

    real_probe_policy = merged_head_gate._default_policy("/repo", MergedHeadSeams())
    injected_probe_policy = merged_head_gate._default_policy("/repo", MergedHeadSeams(probe=lambda _sha: []))

    assert real_probe_policy.check_timing is not None
    assert injected_probe_policy.check_timing is None


def _final_head_check(tmp_path: Path, seams: FinalHeadSeams) -> _FinalHeadCheck:
    return _FinalHeadCheck(_context(tmp_path), str(tmp_path), BRANCH, seams, FakeGitHub())


def test_final_head_default_policy_reads_timing_only_with_the_real_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(ENV_REVIEW_CI_WAIT, raising=False)

    real_probe_policy = ci_final_head._default_policy(_final_head_check(tmp_path, FinalHeadSeams()))
    injected_probe_policy = ci_final_head._default_policy(_final_head_check(tmp_path, FinalHeadSeams(probe=lambda: {})))

    assert real_probe_policy.check_timing is not None
    assert injected_probe_policy.check_timing is None


def _pr_checks_status(bucket: str) -> dict[str, Any]:
    link = f"https://github.com/o/r/actions/runs/42/job/{CHECK_NAME}"
    pending = int(bucket == "pending")
    return {
        "source": "github_cli",
        "total": 1,
        "failed": 0,
        "pending": pending,
        "all_passed": not pending,
        "checks": [{"name": CHECK_NAME, "bucket": bucket, "link": link}],
    }


def test_settled_final_head_wait_line_names_the_slowest_check(tmp_path: Path) -> None:
    ci = FakeCi(_pr_checks_status("pending"), _pr_checks_status("pass"))
    seams = FinalHeadSeams(
        policy=ci.policy(FakeTimingLookup(RUN_VIEW)),
        probe=ci.next_poll,
        registration_timeout=0,
        pushed_head=lambda: None,
    )
    context = _context(tmp_path)

    record = check_final_head_ci(context, str(tmp_path), BRANCH, seams)

    settled_lines = [line for line in context.logs if "CI wait settled" in line]
    assert record["state"] == "success"
    assert settled_lines
    assert settled_lines[-1].endswith(f"{SLOWEST_SUFFIX}.")
