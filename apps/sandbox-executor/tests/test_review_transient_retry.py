from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import review_ensemble
from sandbox_executor.budgets import Budgets, StageTimer, TurnBudgets
from sandbox_executor.review_ensemble import (
    ParsedTrailer,
    ReviewCounts,
    ReviewerResult,
    ReviewerStatus,
    ReviewerVerdict,
    ReviewRequest,
    render_review_trailer,
    reviewer_report_rel,
    run_ensemble,
)
from sandbox_executor.review_transient_retry import is_transient_reviewer_failure, retry_transient_reviewer
from sandbox_executor.turns import TurnResult

from tests.flow.sleep_patch import scoped_sleep_patch

RETRY_MODULE = "sandbox_executor.review_transient_retry"

TEMPLATE_PATH = Path(__file__).resolve().parents[3] / "holon-config" / "prompts" / "review_loop.template.md"
TRANSIENT_REASON = "the reviewer exited with code 1 (other: upstream error: Request Timed Out)"
TRANSIENT_MARKERS = (
    "request timed out",
    "request timeout",
    "unrecoverable tool call",
    "malformed tool call",
    "connection reset",
    "connection refused",
    "temporarily unavailable",
    "service unavailable",
    "bad gateway",
    "gateway timeout",
)
CLEAN = ParsedTrailer(ReviewerVerdict.APPROVED, ReviewCounts())


def failed_result(reason: str | None, wait: float | None = None) -> ReviewerResult:
    return replace(
        ReviewerResult.failed(2, "fake-agent", "fake-model", reviewer_report_rel(1, 2), reason or "unknown failure"),
        failure_reason=reason,
        retry_after_seconds=wait,
    )


def completed_result() -> ReviewerResult:
    return ReviewerResult.completed(2, "fake-agent", "fake-model", reviewer_report_rel(1, 2), "clean report", CLEAN)


@dataclass
class RetryRecorder:
    outcomes: Sequence[ReviewerResult]
    waits: list[float] = field(default_factory=list)
    discards: int = 0
    runs: int = 0

    def run(self) -> ReviewerResult:
        self.runs += 1
        return self.outcomes[min(self.runs - 1, len(self.outcomes) - 1)]

    def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)

    def discard(self) -> None:
        self.discards += 1


@pytest.mark.parametrize("marker", TRANSIENT_MARKERS, ids=[marker.replace(" ", "-") for marker in TRANSIENT_MARKERS])
def test_transient_marker_classifies_as_transient(marker: str) -> None:
    assert is_transient_reviewer_failure(failed_result(f"provider error: {marker.upper()}"))


def test_model_not_found_pair_classifies_as_transient() -> None:
    reason = "the model gpt-oss was not found while the local server reloads"
    assert is_transient_reviewer_failure(failed_result(reason))


def test_not_found_without_model_is_not_transient() -> None:
    assert not is_transient_reviewer_failure(failed_result("the tool name was not found in the registry"))


@pytest.mark.parametrize(
    "reason",
    [
        "invalid review trailer: the report does not end with the closing trailer marker",
        "authentication rejected: bad credentials",
        "review turn cut short: turn budget exceeded",
        "the reviewer wrote no report",
        "runner exited before writing a report",
    ],
)
def test_permanent_reasons_are_not_transient(reason: str) -> None:
    assert not is_transient_reviewer_failure(failed_result(reason))


def test_missing_reason_is_not_transient() -> None:
    assert not is_transient_reviewer_failure(failed_result(None))


def test_quota_result_is_left_to_the_quota_wait() -> None:
    result = failed_result("quota exhausted, the window resets shortly", wait=65.0)
    assert not is_transient_reviewer_failure(result)


def test_retry_succeeds_after_a_transient_failure() -> None:
    first = failed_result(TRANSIENT_REASON)
    recorder = RetryRecorder([completed_result()])
    result = retry_transient_reviewer(recorder.run, first, recorder.discard, sleep_fn=recorder.sleep)
    assert result.status is ReviewerStatus.COMPLETED
    assert recorder.runs == 1
    assert recorder.waits == [5.0]
    assert recorder.discards == 1


def test_bounded_exhaustion_returns_the_last_failure() -> None:
    last = failed_result(TRANSIENT_REASON)
    recorder = RetryRecorder([last])
    result = retry_transient_reviewer(recorder.run, last, recorder.discard, sleep_fn=recorder.sleep)
    assert result is last
    assert result.failure_reason == TRANSIENT_REASON
    assert recorder.runs == 2
    assert recorder.waits == [5.0, 15.0]
    assert recorder.discards == 2


def test_backoff_schedule_caps_the_retry_count() -> None:
    last = failed_result(TRANSIENT_REASON)
    recorder = RetryRecorder([last])
    result = retry_transient_reviewer(recorder.run, last, recorder.discard, (1.0,), recorder.sleep)
    assert result is last
    assert recorder.runs == 1
    assert recorder.waits == [1.0]


def test_permanent_failure_is_never_retried() -> None:
    permanent = failed_result("invalid review trailer: the report does not end with the closing trailer marker")
    recorder = RetryRecorder([])
    result = retry_transient_reviewer(recorder.run, permanent, recorder.discard, sleep_fn=recorder.sleep)
    assert result is permanent
    assert recorder.runs == 0
    assert recorder.waits == []
    assert recorder.discards == 0


def test_quota_result_is_not_retried_in_place() -> None:
    quota = failed_result("quota exhausted", wait=65.0)
    recorder = RetryRecorder([])
    result = retry_transient_reviewer(recorder.run, quota, recorder.discard, sleep_fn=recorder.sleep)
    assert result is quota
    assert recorder.runs == 0
    assert recorder.waits == []


def test_completed_result_is_not_retried() -> None:
    done = completed_result()
    recorder = RetryRecorder([])
    result = retry_transient_reviewer(recorder.run, done, recorder.discard, sleep_fn=recorder.sleep)
    assert result is done
    assert recorder.runs == 0
    assert recorder.waits == []


def report(body: str) -> str:
    return f"# Review\n\n{body}\n\n{render_review_trailer(CLEAN)}\n"


def make_request(repo_dir: Path) -> ReviewRequest:
    return ReviewRequest(
        repo_dir=str(repo_dir),
        head_sha="abc1234",
        base_ref="main",
        pr_title="Add greeting",
        pr_body="Prints a greeting.",
        diff_text="diff --git a/src/app.py b/src/app.py\n+print('hi')\n",
        iteration=1,
    )


class FakeRunner:
    def build_cmd(self, model_name: str, prompt_file: str, intent_file: str, full_prompt: str) -> list[str]:
        return ["fake-agent", full_prompt]

    def cleanup_ephemeral_credentials(self) -> None:
        pass


class FakeTurnRunner:
    def __init__(self, repo_dir: Path, actions: Sequence[tuple[Any, ...]], events: list[tuple[str, str]]) -> None:
        self.repo_dir = repo_dir
        self.actions = list(actions)
        self.calls: list[str] = []
        self.events = events

    def __call__(self, cmd: list[str], **kwargs: Any) -> TurnResult:
        assert {"watch_path", "cwd", "turn_budgets", "stage_timer", "stage"} <= set(kwargs)
        watch_path = kwargs["watch_path"]
        reviewer_name = Path(watch_path).parent.name
        self.calls.append(reviewer_name)
        self.events.append(("turn", reviewer_name))
        action = self.actions.pop(0) if self.actions else ("nothing",)
        if action[0] == "exit":
            return TurnResult(returncode=action[1], stderr=action[2] if len(action) > 2 else "")
        Path(watch_path).write_text(action[1], encoding="utf-8")
        return TurnResult(returncode=0)


def ensemble_seams(turn_runner: FakeTurnRunner) -> dict[str, Any]:
    return {
        "template_text": TEMPLATE_PATH.read_text(encoding="utf-8"),
        "turn_runner": turn_runner,
        "runner_factory": lambda agent: FakeRunner(),
        "budgets": Budgets(turn=TurnBudgets(turn_seconds=3600.0, stall_seconds=0.0)),
        "stage_timer": StageTimer("review", 3600.0),
    }


def record_dispatch_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, actions: Sequence[tuple[Any, ...]]
) -> tuple[list[tuple[str, str]], FakeTurnRunner, Callable[[float], None]]:
    events: list[tuple[str, str]] = []
    real_remove = review_ensemble._remove_scratch

    def remove_scratch(repo_dir: str, rel: str) -> None:
        events.append(("remove", os.path.basename(rel)))
        real_remove(repo_dir, rel)

    def record_sleep(seconds: float) -> None:
        events.append(("sleep", f"{seconds:g}"))

    monkeypatch.setattr(review_ensemble, "_remove_scratch", remove_scratch)
    return events, FakeTurnRunner(tmp_path, actions, events), record_sleep


def test_dispatch_reruns_only_the_failing_reviewer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    events, turn_runner, record_sleep = record_dispatch_events(
        tmp_path,
        monkeypatch,
        [
            ("exit", 1, "upstream error: request timed out"),
            ("write", report("clean one")),
            ("write", report("clean two")),
            ("write", report("clean three")),
        ],
    )
    with scoped_sleep_patch(RETRY_MODULE, record_sleep):
        results = run_ensemble(
            make_request(tmp_path), agent="fake-agent", model="fake-model", size=3, **ensemble_seams(turn_runner)
        )

    assert [result.status for result in results] == [ReviewerStatus.COMPLETED] * 3
    assert turn_runner.calls == ["reviewer-1", "reviewer-1", "reviewer-2", "reviewer-3"]
    assert [event for event in events if event[0] == "sleep"] == [("sleep", "5")]
    first_run = events.index(("turn", "reviewer-1"))
    second_run = events.index(("turn", "reviewer-1"), first_run + 1)
    between = events[first_run + 1 : second_run]
    assert between == [("sleep", "5"), ("remove", "reviewer-1"), ("remove", "reviewer-1")]


def test_dispatch_exhausted_retry_halts_with_the_failed_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    events, turn_runner, record_sleep = record_dispatch_events(
        tmp_path,
        monkeypatch,
        [
            ("exit", 1, "upstream error: request timed out"),
            ("exit", 1, "upstream error: request timed out"),
            ("exit", 1, "upstream error: request timed out"),
            ("write", report("clean two")),
            ("write", report("clean three")),
        ],
    )
    with scoped_sleep_patch(RETRY_MODULE, record_sleep):
        results = run_ensemble(
            make_request(tmp_path), agent="fake-agent", model="fake-model", size=3, **ensemble_seams(turn_runner)
        )

    assert [result.status for result in results] == [
        ReviewerStatus.FAILED,
        ReviewerStatus.COMPLETED,
        ReviewerStatus.COMPLETED,
    ]
    assert "request timed out" in (results[0].failure_reason or "").lower()
    assert turn_runner.calls.count("reviewer-1") == 3
    assert turn_runner.calls.count("reviewer-2") == 1
    assert turn_runner.calls.count("reviewer-3") == 1
    assert [event for event in events if event[0] == "sleep"] == [("sleep", "5"), ("sleep", "15")]
