from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from sandbox_executor.cli.commands._flow_terminal_gate import (
    DEFAULT_PENDING_CHECK_WAIT_SECONDS,
    PENDING_CHECK_POLL_SECONDS,
    GateSeams,
    TerminalVerdict,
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
        diff: tuple[int, str] | tuple[int, str, str] | None = None,
        checks: list[tuple[int, str]] | tuple[int, str] | None = None,
        comment: tuple[int, str] | None = None,
        issue_view: tuple[int, str] | None = None,
    ) -> None:
        self.calls: list[list[str]] = []
        self.view = view if view is not None else (0, _view_payload())
        self.diff = diff if diff is not None else (0, f"{CALIBRATION_PATH}\nplans/x.md\n")
        self.checks: list[tuple[int, str]] = checks if isinstance(checks, list) else [checks or (0, PASSING_CHECKS)]
        self.comment = comment if comment is not None else (0, "")
        self.files: tuple[int, str] | tuple[int, str, str] | None = None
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
        if self.files is not None:
            outcomes["api --paginate"] = self.files
        if subcommand not in outcomes:
            raise AssertionError(f"unexpected gh argv {cmd}")
        outcome = outcomes[subcommand]
        if isinstance(outcome, list):
            outcome = outcome.pop(0) if len(outcome) > 1 else outcome[0]
        returncode, stdout, *stderr = outcome
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="".join(stderr))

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


PASSING_CHECKS = json.dumps(
    [
        {"name": "tests", "bucket": "pass", "state": "SUCCESS"},
        {"name": "lint", "bucket": "pass", "state": "SUCCESS"},
    ]
)
PENDING_CHECKS = json.dumps([{"name": "tests", "bucket": "pending", "state": "IN_PROGRESS"}])
DIFF_TOO_LARGE = (
    1,
    "",
    "could not find pull request diff: HTTP 406: Sorry, the diff exceeded the maximum number of files (300).\n"
    "PullRequest.diff too_large\n",
)
FAILING_CHECKS = json.dumps([{"name": "tests", "bucket": "fail", "state": "FAILURE"}])


def _too_large_gh(files: tuple[int, str] | tuple[int, str, str]) -> FakeGh:
    gh = FakeGh(diff=DIFF_TOO_LARGE)
    gh.files = files
    return gh


def _report_recording_the_head(_repo_dir: str, head_sha: str, _report_path: str) -> str:
    return f"- **Evaluated Commit SHA:** {head_sha}\n"


def _gate(gh: FakeGh, clock: FakeClock | None = None, wait: float = DEFAULT_PENDING_CHECK_WAIT_SECONDS) -> GateSeams:
    clock = clock or FakeClock()
    return GateSeams(
        adapter=GitHubAdapter(repo_dir="/repo", run=gh),
        clock=clock,
        sleep=clock.sleep,
        pending_wait_seconds=wait,
        read_carried_report=_report_recording_the_head,
        head_move_rule=lambda _repo_dir, evaluated_sha, head_sha, _base: HeadMoveCheck(False, evaluated_sha, head_sha),
    )


def _refused_verdict(gh: FakeGh, clock: FakeClock | None = None) -> TerminalVerdict:
    verdict = evaluate_terminal_gate(_gate(gh, clock), EXECUTION_BRANCH, None)
    assert not verdict.ready
    return verdict


def test_a_run_without_a_pull_request_is_not_ready() -> None:
    gh = FakeGh(view=(1, ""))
    verdict = _refused_verdict(gh)
    assert verdict.reason == "no_pull_request"
    assert "no pull request found" in verdict.cause
    assert gh.subcommands() == ["pr view"]


def test_a_run_whose_pull_request_is_missing_is_recorded_as_not_ready() -> None:
    gh = FakeGh(view=(1, "could not find pull request"))
    verdict = _refused_verdict(gh)
    assert verdict.reason == "no_pull_request"


def test_a_merged_pull_request_is_not_ready() -> None:
    gh = FakeGh(view=(0, _view_payload(state="MERGED")))
    verdict = _refused_verdict(gh)
    assert verdict.reason == "pull_request_not_open"
    assert "merged" in verdict.cause


def test_a_closed_pull_request_is_not_ready() -> None:
    gh = FakeGh(view=(0, _view_payload(state="CLOSED")))
    verdict = _refused_verdict(gh)
    assert verdict.reason == "pull_request_not_open"


def test_a_draft_pull_request_is_still_judged_and_waits_for_the_independent_check() -> None:
    gh = FakeGh(view=(0, _view_payload(isDraft=True)))
    verdict = evaluate_terminal_gate(GateSeams(adapter=GitHubAdapter("/repo", run=gh)), EXECUTION_BRANCH, 42)
    line = terminal_gate_report_line(verdict)
    assert verdict.awaits_independent_check is True
    assert "pr checks" in gh.subcommands()
    assert "calibration report in head" in line
    assert verdict.ci is not None and f"ci {verdict.ci['passed']}/{verdict.ci['total']} passed" in line
    assert "finished, waits for the independent check: the pull request is a draft" in line


def test_a_draft_pull_request_without_a_calibration_report_is_a_failure() -> None:
    gh = FakeGh(view=(0, _view_payload(isDraft=True)), diff=(0, "plans/x.md\n"))
    verdict = _refused_verdict(gh)
    assert verdict.reason == "calibration_report_missing"
    assert verdict.awaits_independent_check is False


def test_a_conflicting_pull_request_is_not_ready() -> None:
    gh = FakeGh(view=(0, _view_payload(mergeable="CONFLICTING", mergeStateStatus="DIRTY")))
    verdict = _refused_verdict(gh)
    assert verdict.reason == "conflicting_pull_request"
    assert "conflicts" in verdict.cause


def test_a_dirty_pull_request_is_not_ready() -> None:
    gh = FakeGh(view=(0, _view_payload(mergeStateStatus="DIRTY")))
    verdict = _refused_verdict(gh)
    assert verdict.reason == "conflicting_pull_request"


def test_a_behind_pull_request_is_not_ready() -> None:
    gh = FakeGh(view=(0, _view_payload(mergeStateStatus="BEHIND")))
    verdict = _refused_verdict(gh)
    assert verdict.reason == "behind_pull_request"


def test_an_unknown_mergeability_pull_request_is_not_ready() -> None:
    gh = FakeGh(view=(0, _view_payload(mergeable="UNKNOWN", mergeStateStatus="UNKNOWN")))
    verdict = _refused_verdict(gh)
    assert verdict.reason == "unknown_mergeability"


def test_a_blocked_pull_request_is_ready_because_the_maintainer_merges() -> None:
    gh = FakeGh(view=(0, _view_payload(mergeStateStatus="BLOCKED")))
    verdict = evaluate_terminal_gate(_gate(gh), EXECUTION_BRANCH, None)
    assert verdict.ready
    assert verdict.pr_number == "42"
    assert verdict.head_sha == "abc123def456"


def test_a_pull_request_without_the_calibration_report_is_not_ready() -> None:
    gh = FakeGh(diff=(0, "plans/x.md\nsrc/y.py\n"))
    verdict = _refused_verdict(gh)
    assert verdict.reason == "calibration_report_missing"
    assert "_calibration.md" in verdict.cause
    assert verdict.merge_state == "MERGEABLE/CLEAN"


def test_a_pull_request_whose_diff_cannot_be_read_is_not_ready() -> None:
    gh = FakeGh(diff=(1, ""))
    verdict = _refused_verdict(gh)
    assert verdict.reason == "changed_paths_unreadable"
    assert "could not be read" in verdict.cause


def test_a_report_on_a_later_page_of_a_too_large_pull_request_is_found() -> None:
    pages = [[{"filename": "src/a.py"}], [{"filename": CALIBRATION_PATH}]]
    gh = _too_large_gh(files=(0, json.dumps(pages)))
    verdict = evaluate_terminal_gate(_gate(gh), EXECUTION_BRANCH, None)
    assert verdict.ready
    assert verdict.calibration
    assert gh.calls[0][1:4] == ["pr", "view", EXECUTION_BRANCH]
    assert gh.calls[1][1:] == ["pr", "diff", "42", "--name-only"]
    assert gh.calls[2][1:] == ["api", "--paginate", "--slurp", "repos/{owner}/{repo}/pulls/42/files"]


def test_a_too_large_pull_request_without_the_report_is_missing_the_report() -> None:
    pages = [[{"filename": "src/a.py"}], [{"filename": "plans/x.md"}]]
    gh = _too_large_gh(files=(0, json.dumps(pages)))
    verdict = _refused_verdict(gh)
    assert verdict.reason == "calibration_report_missing"
    assert "calibration report missing from head" in terminal_gate_report_line(verdict)


def test_a_refused_files_listing_is_reported_as_unreadable_paths_and_not_as_a_missing_report() -> None:
    gh = _too_large_gh(files=(1, "", "HTTP 403: Forbidden\nResource not accessible"))
    verdict = _refused_verdict(gh)
    assert verdict.reason == "changed_paths_unreadable"
    assert "HTTP 403: Forbidden Resource not accessible" in verdict.cause
    assert not verdict.calibration
    assert "pr checks" not in gh.subcommands()
    line = terminal_gate_report_line(verdict)
    assert "\n" not in line
    assert "calibration report not checked" in line
    assert "missing" not in line


def test_unreadable_checks_fail_closed() -> None:
    gh = FakeGh(checks=(0, "no checks reported"))
    verdict = _refused_verdict(gh)
    assert verdict.reason == "checks_unreadable"
    assert "fail closed" in verdict.cause


def test_a_failing_check_is_not_ready_and_names_the_check() -> None:
    gh = FakeGh(checks=(0, FAILING_CHECKS))
    verdict = _refused_verdict(gh)
    assert verdict.reason == "checks_failed"
    assert "tests" in verdict.cause


def test_pending_checks_that_settle_inside_the_bounded_wait_become_ready() -> None:
    clock = FakeClock()
    gh = FakeGh(checks=[(0, PENDING_CHECKS), (0, PASSING_CHECKS)])
    verdict = evaluate_terminal_gate(_gate(gh, clock), EXECUTION_BRANCH, None)
    assert verdict.ready
    assert clock.slept == [PENDING_CHECK_POLL_SECONDS]
    assert gh.subcommands() == ["pr view", "pr diff", "pr checks", "pr checks"]


def test_pending_checks_still_pending_at_the_bound_fail_closed() -> None:
    clock = FakeClock()
    gh = FakeGh(checks=(0, PENDING_CHECKS))
    verdict = _refused_verdict(gh, clock)
    assert verdict.reason == "checks_still_pending"
    assert "fail closed" in verdict.cause
    assert clock.slept == [PENDING_CHECK_POLL_SECONDS] * int(
        DEFAULT_PENDING_CHECK_WAIT_SECONDS // PENDING_CHECK_POLL_SECONDS
    )
    assert clock.now == DEFAULT_PENDING_CHECK_WAIT_SECONDS


def test_a_checks_failure_after_the_wait_is_reported_by_name() -> None:
    clock = FakeClock()
    gh = FakeGh(checks=[(0, PENDING_CHECKS), (0, FAILING_CHECKS)])
    verdict = _refused_verdict(gh, clock)
    assert verdict.reason == "checks_failed"
    assert "tests" in verdict.cause


def test_the_report_line_names_the_pull_request_the_rollup_the_mergeability_and_the_calibration() -> None:
    verdict = evaluate_terminal_gate(_gate(FakeGh()), EXECUTION_BRANCH, None)
    assert verdict.ready
    line = terminal_gate_report_line(verdict)
    assert line.count("\n") == 0
    assert "PR #42" in line
    assert "ci 2/2 passed" in line
    assert "mergeable MERGEABLE/CLEAN" in line
    assert "calibration report in head" in line
    assert line.endswith("ready")


def test_the_report_line_of_a_conflicting_pull_request_says_not_ready() -> None:
    verdict = _refused_verdict(FakeGh(view=(0, _view_payload(mergeable="CONFLICTING", mergeStateStatus="DIRTY"))))
    line = terminal_gate_report_line(verdict)
    assert "not ready" in line
    assert "conflicts" in line


def test_the_review_payload_pull_request_number_wins_over_the_branch() -> None:
    gh = FakeGh()
    verdict = evaluate_terminal_gate(_gate(gh), EXECUTION_BRANCH, 77)
    assert verdict.ready
    assert gh.calls[0][1:4] == ["pr", "view", "77"]
    assert "--json" in gh.calls[0]
