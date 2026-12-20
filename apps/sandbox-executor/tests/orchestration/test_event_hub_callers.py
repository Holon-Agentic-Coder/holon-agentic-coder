from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

import pytest
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy, wait_for_pending_ci
from sandbox_executor.orchestration.card_moves import EVENT_POST_MERGE, CardMoveResult
from sandbox_executor.orchestration.event_hub_client import EventHubClient, EventHubClientError
from sandbox_executor.orchestration.slot_lifecycle import StageRecord
from sandbox_executor.orchestration.slot_post_merge import PostMergeRunner
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.superseded_pr_gh import (
    HeadedPullRequest,
    ReplacementSnapshot,
    read_open_pull_requests,
    read_replacement,
)
from sandbox_executor.orchestration.superseded_pr_settlement import (
    REPLACEMENT_CLOSED_UNMERGED,
    REPLACEMENT_MERGED,
    REPLACEMENT_OPEN,
    closed_by_marker,
)

_ROW = SlotRow(slot_id="slot-1", agent="agent-1", model="model-1", runner_class="local", env_var_names=(), enabled=True)
_PR_URL = "https://github.com/org/repo/pull/9"


class _FakeClock:
    def __init__(self) -> None:
        self.now, self.sleeps = 0.0, []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class _RecordingContext:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def log(self, message: str) -> None:
        self.lines.append(message)


class _RecordingGh:
    def __init__(self, payload: Any, returncode: int = 0) -> None:
        self._payload, self._returncode, self.calls = payload, returncode, []

    def __call__(self, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        return subprocess.CompletedProcess(list(args), self._returncode, json.dumps(self._payload), "")


class _RecordingMoves:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str, float]] = []

    def record(self, event: str, entry_id: str, slot_id: str, timestamp: float) -> CardMoveResult | None:
        self.calls.append((event, entry_id, slot_id, timestamp))
        return None


class _RecordingLog:
    def __init__(self) -> None:
        self.records: list[tuple[StageRecord, float]] = []

    def append(self, record: StageRecord, timestamp: float) -> None:
        self.records.append((record, timestamp))


class _FakeEventHubClient(EventHubClient):
    def __init__(
        self,
        *,
        pr_response: Any = None,
        pr_error: Exception | None = None,
        open_prs_response: Any = None,
        open_prs_error: Exception | None = None,
    ) -> None:
        super().__init__()
        self._pr_response, self._pr_error = pr_response, pr_error
        self._open_prs_response, self._open_prs_error = open_prs_response, open_prs_error
        self.get_pr_calls: list[tuple[int, str | None]] = []
        self.list_open_prs_calls: list[str | None] = []

    def get_pr(self, pr_number: int, repo: str | None = None) -> dict[str, Any]:
        self.get_pr_calls.append((pr_number, repo))
        if self._pr_error is not None:
            raise self._pr_error
        return self._pr_response

    def list_open_prs(self, repo: str | None = None) -> dict[str, Any]:
        self.list_open_prs_calls.append(repo)
        if self._open_prs_error is not None:
            raise self._open_prs_error
        return self._open_prs_response


def _ci_status(pending: int, passed: int = 0) -> dict[str, Any]:
    checks = [{"name": "lint", "bucket": "pending", "state": "QUEUED"} for _ in range(pending)]
    checks += [{"name": "lint", "bucket": "pass", "state": "SUCCESS"} for _ in range(passed)]
    return {
        "source": "github_cli",
        "pending": pending,
        "failed": 0,
        "passed": passed,
        "all_passed": pending == 0,
        "total": len(checks),
        "checks": checks,
    }


@pytest.mark.parametrize("waiter_return", [True, False])
def test_ci_wait_uses_event_waiter_without_calling_sleep(waiter_return: bool) -> None:
    clock = _FakeClock()
    waiter_calls: list[float] = []

    def waiter(timeout: float) -> bool:
        waiter_calls.append(timeout)
        clock.now += 4.0
        return waiter_return

    statuses = [_ci_status(pending=0, passed=1)]
    policy = CiWaitPolicy(
        budget_seconds=60.0, poll_interval=5.0, clock=clock.clock, sleep=clock.sleep, event_waiter=waiter
    )
    final_status, result = wait_for_pending_ci(
        cast(Any, _RecordingContext()), statuses.pop, _ci_status(pending=1), policy
    )

    assert final_status["all_passed"] is True
    assert result.exhausted is False
    assert result.waited_seconds == 4.0
    assert waiter_calls == [60.0]
    assert clock.sleeps == []


@pytest.mark.parametrize(
    "error", [OSError("missing socket"), RuntimeError("disconnected"), EventHubClientError("down")]
)
def test_ci_wait_falls_back_to_sleep_on_event_waiter_error(error: Exception) -> None:
    clock = _FakeClock()
    waiter_calls: list[float] = []

    def failing_waiter(timeout: float) -> bool:
        waiter_calls.append(timeout)
        raise error

    statuses = [_ci_status(pending=0, passed=1)]
    policy = CiWaitPolicy(
        budget_seconds=60.0, poll_interval=5.0, clock=clock.clock, sleep=clock.sleep, event_waiter=failing_waiter
    )
    final_status, result = wait_for_pending_ci(
        cast(Any, _RecordingContext()), statuses.pop, _ci_status(pending=1), policy
    )

    assert final_status["all_passed"] is True
    assert result.exhausted is False
    assert waiter_calls == [60.0]
    assert clock.sleeps == [5.0]


@pytest.mark.parametrize(
    ("pr_ref", "snapshot", "expected_repo", "expected_merged"),
    [
        ("17", {"pr": {"state": "MERGED"}}, "org/repo", True),
        ("17", {"pr": {"state": "closed", "merged": True}}, "org/repo", True),
        ("17", {"pr": {"state": "closed", "merged_at": "2026-12-20T00:00:00Z"}}, "org/repo", True),
        ("17", {"pr": {"state": "open"}}, "org/repo", False),
        ("https://github.com/other/repo/pull/17", {"state": "merged"}, "other/repo", True),
    ],
)
def test_post_merge_runner_reads_event_hub_without_gh_calls(
    tmp_path: Path, pr_ref: str, snapshot: dict[str, Any], expected_repo: str, expected_merged: bool
) -> None:
    gh, moves, log = _RecordingGh({"state": "OPEN"}), _RecordingMoves(), _RecordingLog()
    client = _FakeEventHubClient(pr_response=snapshot)
    runner = PostMergeRunner(gh, moves, log, lambda: 50.0, tmp_path, event_client=client, repo="org/repo")

    assert runner.after_verified(_ROW, "42", pr_ref) is expected_merged
    assert client.get_pr_calls == [(17, expected_repo)]
    assert gh.calls == []
    assert moves.calls == ([(EVENT_POST_MERGE, "42", "slot-1", 50.0)] if expected_merged else [])


def test_post_merge_runner_falls_back_to_gh_on_event_hub_error(tmp_path: Path) -> None:
    gh, moves, log = _RecordingGh({"state": "MERGED"}), _RecordingMoves(), _RecordingLog()
    client = _FakeEventHubClient(pr_error=EventHubClientError("socket missing"))
    runner = PostMergeRunner(gh, moves, log, lambda: 50.0, tmp_path, event_client=client, repo="org/repo")

    assert runner.after_verified(_ROW, "42", "17") is True
    assert client.get_pr_calls == [(17, "org/repo")]
    assert gh.calls == [["pr", "view", "17", "--json", "state"]]


def test_read_open_pull_requests_uses_event_hub_and_files_by_pr_without_gh_calls() -> None:
    gh = _RecordingGh([])
    client = _FakeEventHubClient(
        open_prs_response={
            "repo": "org/repo",
            "prs": [
                {
                    "number": 5,
                    "headRefName": "feature/five",
                    "body": "Closes #12",
                    "comments": [{"body": "hi"}],
                    "isDraft": True,
                },
                {
                    "number": 6,
                    "head": {"ref": "fork/six", "repo": {"full_name": "fork/repo"}},
                    "base": {"repo": {"full_name": "org/repo"}},
                    "body": "Refs #34",
                    "draft": False,
                },
            ],
            "files_by_pr": {"5": [{"path": "a.py"}, {"filename": "b/c.py"}], "6": ["d.py"]},
        }
    )

    result = read_open_pull_requests(gh, event_client=client, repo="org/repo")

    assert client.list_open_prs_calls == ["org/repo"]
    assert gh.calls == []
    assert result == (
        HeadedPullRequest(
            number=5,
            card_id="12",
            body="Closes #12",
            comments=("hi",),
            files=("a.py", "b/c.py"),
            is_draft=True,
            head_ref_name="feature/five",
        ),
        HeadedPullRequest(
            number=6, card_id="34", body="Refs #34", files=("d.py",), head_ref_name="fork/six", is_cross_repository=True
        ),
    )


def test_read_open_pull_requests_ignores_non_sequence_and_non_mapping_comments() -> None:
    gh = _RecordingGh([])
    client = _FakeEventHubClient(
        open_prs_response={
            "repo": "org/repo",
            "prs": [
                {"number": 7, "head": {"ref": "rest/seven"}, "body": "Closes #70", "comments": 3, "draft": False},
                {
                    "number": 8,
                    "headRefName": "mixed/eight",
                    "body": "Refs #80",
                    "comments": ["not-a-mapping", None, {"body": "kept"}, 42],
                },
            ],
            "files_by_pr": {},
        }
    )

    result = read_open_pull_requests(gh, event_client=client, repo="org/repo")

    assert gh.calls == []
    assert result == (
        HeadedPullRequest(number=7, card_id="70", body="Closes #70", comments=(), head_ref_name="rest/seven"),
        HeadedPullRequest(number=8, card_id="80", body="Refs #80", comments=("kept",), head_ref_name="mixed/eight"),
    )


@pytest.mark.parametrize(
    "client",
    [
        _FakeEventHubClient(open_prs_error=EventHubClientError("unavailable")),
        _FakeEventHubClient(open_prs_response={"prs": [{"body": "missing number"}]}),
        _FakeEventHubClient(open_prs_response={"repo": "org/repo"}),
    ],
)
def test_read_open_pull_requests_falls_back_to_gh_on_error_or_invalid_rows(client: _FakeEventHubClient) -> None:
    gh = _RecordingGh([{"number": 9, "headRefName": "nine", "body": "", "comments": [], "files": [], "isDraft": False}])

    result = read_open_pull_requests(gh, event_client=client, repo="org/repo")

    assert result == (HeadedPullRequest(number=9, card_id="pr-9", head_ref_name="nine"),)
    assert len(gh.calls) == 1
    assert gh.calls[0][:2] == ["pr", "list"]


@pytest.mark.parametrize(
    ("snapshot", "expected"),
    [
        (
            {"pr": {"state": "MERGED", "url": _PR_URL, "mergeCommit": {"oid": "abc123"}, "comments": []}},
            ReplacementSnapshot(state=REPLACEMENT_MERGED, url=_PR_URL, merge_commit="abc123"),
        ),
        (
            {
                "pr": {
                    "state": "closed",
                    "merged": True,
                    "html_url": _PR_URL,
                    "merge_commit_sha": "def456",
                    "comments": [],
                }
            },
            ReplacementSnapshot(state=REPLACEMENT_MERGED, url=_PR_URL, merge_commit="def456"),
        ),
        (
            {
                "pr": {
                    "state": "closed",
                    "merged": False,
                    "html_url": _PR_URL,
                    "comments": [{"body": f"{closed_by_marker(12)}\nsuperseded"}],
                }
            },
            ReplacementSnapshot(state=REPLACEMENT_CLOSED_UNMERGED, url=_PR_URL, merge_commit="", closed_by=12),
        ),
        (
            {"pr": {"state": "open", "html_url": _PR_URL, "comments": []}},
            ReplacementSnapshot(state=REPLACEMENT_OPEN, url=_PR_URL, merge_commit=""),
        ),
    ],
)
def test_read_replacement_uses_event_hub_when_comments_present(
    snapshot: dict[str, Any], expected: ReplacementSnapshot
) -> None:
    gh = _RecordingGh({})
    client = _FakeEventHubClient(pr_response=snapshot)

    result = read_replacement(gh, 9, event_client=client, repo="org/repo")

    assert result == expected
    assert client.get_pr_calls == [(9, "org/repo")]
    assert gh.calls == []


@pytest.mark.parametrize(
    "client",
    [
        _FakeEventHubClient(pr_error=EventHubClientError("unavailable")),
        _FakeEventHubClient(pr_response={"pr": {"state": "closed", "html_url": _PR_URL}}),
        _FakeEventHubClient(pr_response={"pr": {"state": "closed", "html_url": _PR_URL, "comments": None}}),
    ],
)
def test_read_replacement_falls_back_to_gh_on_error_or_missing_comments(client: _FakeEventHubClient) -> None:
    gh = _RecordingGh(
        {"state": "CLOSED", "url": _PR_URL, "mergeCommit": None, "comments": [{"body": closed_by_marker(15)}]}
    )

    result = read_replacement(gh, 9, event_client=client, repo="org/repo")

    assert result == ReplacementSnapshot(state=REPLACEMENT_CLOSED_UNMERGED, url=_PR_URL, merge_commit="", closed_by=15)
    assert gh.calls == [["pr", "view", "9", "--json", "state,url,mergeCommit,comments"]]
