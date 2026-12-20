from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from sandbox_executor.cli.commands._flow_terminal_gate import (
    DEFAULT_PENDING_CHECK_WAIT_SECONDS,
    PENDING_CHECK_POLL_SECONDS,
    GateSeams,
    evaluate_terminal_gate,
    terminal_gate_report_line,
)
from sandbox_executor.flow.calibrate_staleness import HeadMoveCheck
from sandbox_executor.flow.github.adapter import GitHubAdapter

EXECUTION_BRANCH = "I-1797491164-demo/P-1-flow-pr-terminal-gate/E-2-run/_"
CALIBRATION_PATH = "plans/I-1797491164-demo/P-1-flow-pr-terminal-gate/P-1-flow-pr-terminal-gate_calibration.md"


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


class FakeGh:
    def __init__(
        self,
        view: tuple[int, str] | None = None,
        diff: tuple[int, str] | None = None,
        checks: list[tuple[int, str]] | tuple[int, str] | None = None,
        comment: tuple[int, str] | None = None,
        issue_view: tuple[int, str] | None = None,
    ) -> None:
        self.calls: list[list[str]] = []
        self.view = view if view is not None else (0, _view_payload())
        self.diff = diff if diff is not None else (0, f"{CALIBRATION_PATH}\nplans/x.md\n")
        self.checks: list[tuple[int, str]] = checks if isinstance(checks, list) else [checks or (0, PASSING_CHECKS)]
        self.comment = comment if comment is not None else (0, "")
        self.issue_view = issue_view if issue_view is not None else (0, json.dumps({"body": "", "comments": []}))

    def __call__(self, cmd: list[str], **_kwargs: Any) -> SimpleNamespace:
        self.calls.append(list(cmd))
        subcommand = " ".join(cmd[1:3])
        outcomes: dict[str, Any] = {
            "pr view": self.view,
            "pr diff": self.diff,
            "pr checks": self.checks,
            "pr comment": self.comment,
            "issue view": self.issue_view,
        }
        if subcommand not in outcomes:
            raise AssertionError(f"unexpected gh argv {cmd}")
        outcome = outcomes[subcommand]
        if isinstance(outcome, list):
            outcome = outcome.pop(0) if len(outcome) > 1 else outcome[0]
        returncode, stdout = outcome
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")

    def subcommands(self) -> list[str]:
        return [" ".join(call[1:3]) for call in self.calls]


def _view_payload(**overrides: Any) -> str:
    base = {
        "number": 42,
        "state": "OPEN",
        "isDraft": False,
        "headRefOid": "abc123def456",
        "baseRefName": "main",
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "comments": [],
    }
    return json.dumps({**base, **overrides})


def _checks(*states: tuple[str, str]) -> str:
    return json.dumps([{"name": name, "bucket": bucket, "state": state} for name, bucket, state in states])


PASSING_CHECKS = _checks(("tests", "pass", "SUCCESS"), ("lint", "pass", "SUCCESS"))
PENDING_CHECKS = _checks(("tests", "pending", "IN_PROGRESS"))
FAILING_CHECKS = _checks(("tests", "fail", "FAILURE"))


def _report_recording_the_head(_repo_dir: str, head_sha: str, _report_path: str) -> str:
    return f"- **Evaluated Commit SHA:** {head_sha}\n"


def _head_never_moved(_repo_dir: str, evaluated_sha: str, head_sha: str, _base_branch: str | None) -> HeadMoveCheck:
    return HeadMoveCheck(False, evaluated_sha, head_sha)


def _gate(gh: FakeGh, clock: FakeClock | None = None, wait: float = DEFAULT_PENDING_CHECK_WAIT_SECONDS) -> GateSeams:
    clock = clock or FakeClock()
    return GateSeams(
        adapter=GitHubAdapter(repo_dir="/repo", run=gh),
        clock=clock,
        sleep=clock.sleep,
        pending_wait_seconds=wait,
        read_carried_report=_report_recording_the_head,
        head_move_rule=_head_never_moved,
    )


def _evaluate(gh: FakeGh, clock: FakeClock | None = None, wait: float = DEFAULT_PENDING_CHECK_WAIT_SECONDS) -> Any:
    return evaluate_terminal_gate(_gate(gh, clock, wait), EXECUTION_BRANCH, None)


def test_a_run_without_a_pull_request_is_not_ready() -> None:
    gh = FakeGh(view=(1, ""))
    verdict = _evaluate(gh)
    assert not verdict.ready
    assert verdict.reason == "no_pull_request"
    assert "no pull request found" in verdict.cause
    assert gh.subcommands() == ["pr view"]


def test_a_run_whose_pull_request_is_missing_is_recorded_as_not_ready() -> None:
    gh = FakeGh(view=(1, "could not find pull request"))
    verdict = _evaluate(gh)
    assert not verdict.ready
    assert verdict.reason == "no_pull_request"


def test_a_merged_pull_request_is_not_ready() -> None:
    gh = FakeGh(view=(0, _view_payload(state="MERGED")))
    verdict = _evaluate(gh)
    assert not verdict.ready
    assert verdict.reason == "pull_request_not_open"
    assert "merged" in verdict.cause


def test_a_closed_pull_request_is_not_ready() -> None:
    gh = FakeGh(view=(0, _view_payload(state="CLOSED")))
    verdict = _evaluate(gh)
    assert not verdict.ready
    assert verdict.reason == "pull_request_not_open"


def test_a_draft_pull_request_is_not_ready() -> None:
    gh = FakeGh(view=(0, _view_payload(isDraft=True)))
    verdict = _evaluate(gh)
    assert not verdict.ready
    assert verdict.reason == "draft_pull_request"
    assert gh.subcommands() == ["pr view"]


def test_a_conflicting_pull_request_is_not_ready() -> None:
    gh = FakeGh(view=(0, _view_payload(mergeable="CONFLICTING", mergeStateStatus="DIRTY")))
    verdict = _evaluate(gh)
    assert not verdict.ready
    assert verdict.reason == "conflicting_pull_request"
    assert "conflicts" in verdict.cause


def test_a_dirty_pull_request_is_not_ready() -> None:
    gh = FakeGh(view=(0, _view_payload(mergeStateStatus="DIRTY")))
    verdict = _evaluate(gh)
    assert not verdict.ready
    assert verdict.reason == "conflicting_pull_request"


def test_a_behind_pull_request_is_not_ready() -> None:
    gh = FakeGh(view=(0, _view_payload(mergeStateStatus="BEHIND")))
    verdict = _evaluate(gh)
    assert not verdict.ready
    assert verdict.reason == "behind_pull_request"


def test_an_unknown_mergeability_pull_request_is_not_ready() -> None:
    gh = FakeGh(view=(0, _view_payload(mergeable="UNKNOWN", mergeStateStatus="UNKNOWN")))
    verdict = _evaluate(gh)
    assert not verdict.ready
    assert verdict.reason == "unknown_mergeability"


def test_a_blocked_pull_request_is_ready_because_the_maintainer_merges() -> None:
    gh = FakeGh(view=(0, _view_payload(mergeStateStatus="BLOCKED")))
    verdict = _evaluate(gh)
    assert verdict.ready
    assert verdict.pr_number == "42"
    assert verdict.head_sha == "abc123def456"


def test_a_pull_request_without_the_calibration_report_is_not_ready() -> None:
    gh = FakeGh(diff=(0, "plans/x.md\nsrc/y.py\n"))
    verdict = _evaluate(gh)
    assert not verdict.ready
    assert verdict.reason == "calibration_report_missing"
    assert "_calibration.md" in verdict.cause
    assert verdict.merge_state == "MERGEABLE/CLEAN"


def test_a_pull_request_whose_diff_cannot_be_read_is_not_ready() -> None:
    gh = FakeGh(diff=(1, ""))
    verdict = _evaluate(gh)
    assert not verdict.ready
    assert verdict.reason == "calibration_report_missing"
    assert "could not be read" in verdict.cause


def test_unreadable_checks_fail_closed() -> None:
    gh = FakeGh(checks=(0, "no checks reported"))
    verdict = _evaluate(gh)
    assert not verdict.ready
    assert verdict.reason == "checks_unreadable"
    assert "fail closed" in verdict.cause


def test_a_failing_check_is_not_ready_and_names_the_check() -> None:
    gh = FakeGh(checks=(0, FAILING_CHECKS))
    verdict = _evaluate(gh)
    assert not verdict.ready
    assert verdict.reason == "checks_failed"
    assert "tests" in verdict.cause


def test_pending_checks_that_settle_inside_the_bounded_wait_become_ready() -> None:
    clock = FakeClock()
    gh = FakeGh(checks=[(0, PENDING_CHECKS), (0, PASSING_CHECKS)])
    verdict = _evaluate(gh, clock)
    assert verdict.ready
    assert clock.slept == [PENDING_CHECK_POLL_SECONDS]
    assert gh.subcommands() == ["pr view", "pr diff", "pr checks", "pr checks"]


def test_pending_checks_still_pending_at_the_bound_fail_closed() -> None:
    clock = FakeClock()
    gh = FakeGh(checks=(0, PENDING_CHECKS))
    verdict = _evaluate(gh, clock)
    assert not verdict.ready
    assert verdict.reason == "checks_still_pending"
    assert "fail closed" in verdict.cause
    assert clock.slept == [PENDING_CHECK_POLL_SECONDS] * int(
        DEFAULT_PENDING_CHECK_WAIT_SECONDS // PENDING_CHECK_POLL_SECONDS
    )
    assert clock.now == DEFAULT_PENDING_CHECK_WAIT_SECONDS


def test_a_checks_failure_after_the_wait_is_reported_by_name() -> None:
    clock = FakeClock()
    gh = FakeGh(checks=[(0, PENDING_CHECKS), (0, FAILING_CHECKS)])
    verdict = _evaluate(gh, clock)
    assert not verdict.ready
    assert verdict.reason == "checks_failed"
    assert "tests" in verdict.cause


def test_the_report_line_names_the_pull_request_the_rollup_the_mergeability_and_the_calibration() -> None:
    line = terminal_gate_report_line(_evaluate(FakeGh()))
    assert line.count("\n") == 0
    assert "PR #42" in line
    assert "ci 2/2 passed" in line
    assert "mergeable MERGEABLE/CLEAN" in line
    assert "calibration report in head" in line
    assert line.endswith("ready")


def test_the_report_line_of_a_conflicting_pull_request_says_not_ready() -> None:
    verdict = _evaluate(FakeGh(view=(0, _view_payload(mergeable="CONFLICTING", mergeStateStatus="DIRTY"))))
    line = terminal_gate_report_line(verdict)
    assert "not ready" in line
    assert "conflicts" in line


def test_the_review_payload_pull_request_number_wins_over_the_branch() -> None:
    gh = FakeGh()
    verdict = evaluate_terminal_gate(_gate(gh), EXECUTION_BRANCH, 77)
    assert verdict.ready
    assert gh.calls[0][1:4] == ["pr", "view", "77"]
    assert "--json" in gh.calls[0]
