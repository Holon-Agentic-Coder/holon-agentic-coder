from __future__ import annotations

import json
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint.targeted_test_mode import NOT_MEASURED
from sandbox_executor.flow.review import loop as review_loop

from tests.cli.test_flow_background_fail_closed_cli import PASSING_CHECK, ReviewResumeRun, Seen, Suite, flow
from tests.cli.test_flow_resumed_review_cli import LEFT_OPEN, ResumedReview, review
from tests.flow.helpers import _EXECUTIONS_LEDGER, _git

__all__ = ["flow", "review"]


def _commit_ledger_row(host: Path, label: str) -> str:
    ledger = host.joinpath(*_EXECUTIONS_LEDGER)
    row = {"entry_type": "action", "action": label, "outcome": "success"}
    with ledger.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")
    _git(host, "add", "--", str(ledger.relative_to(host)))
    _git(host, "commit", "-q", "-m", f"chore(review): record {label}")
    return _git(host, "rev-parse", "HEAD")


def _commit_code_change(host: Path, content: str) -> str:
    target = host / "src" / "app.py"
    target.write_text(content, encoding="utf-8")
    _git(host, "add", "--", "src/app.py")
    _git(host, "commit", "-q", "-m", "feat: unpushed code change")
    return _git(host, "rev-parse", "HEAD")


def _review_payload(flow_run: ReviewResumeRun) -> dict[str, Any]:
    checkpoint = json.loads(flow_run.repo.checkpoint.read_bytes())
    return checkpoint["context"]["stage_results"]["review"]["payload"]


def _ci_checks(flow_run: ReviewResumeRun) -> dict[str, Any]:
    payload = _review_payload(flow_run)
    return payload.get("ci_checks") or (payload.get("review_package") or {}).get("ci_checks") or {}


def _run_targeted_review(review_run: ResumedReview, *, iterations: int = 3) -> Seen:
    review_run.flow.arrange(Suite(NOT_MEASURED))
    review_run.agents.answer = LEFT_OPEN
    review_run.agents.objecting = False
    review_run.agents.reviews = 0
    review_run.agents.handed = []
    review_run.iterations += iterations
    return review_run.flow.run(
        "--targeted-review-tests", "--max-review-iterations", str(review_run.iterations), switch=False
    )


def _assert_approved_from_ci_head(review_run: ResumedReview, seen: Seen) -> None:
    ci_checks = _ci_checks(review_run.flow)
    check_names = [check.get("name") for check in ci_checks.get("checks") or []]
    assert seen.exit_code == 0
    assert seen.review_status == "approved"
    assert seen.foreground_suites == 0
    assert seen.suites == 0
    assert review_run.logged("ci_head")
    assert ci_checks.get("test_source") == "ci_head"
    assert ci_checks.get("source") == "github_cli"
    assert "local_tests" not in check_names


@contextmanager
def _override_pr_checks(
    review_run: ResumedReview, monkeypatch: pytest.MonkeyPatch, check: dict[str, Any]
) -> Iterator[None]:
    hosting = review_run.flow.hosting
    answered = hosting._answer

    def custom_checks(args: list[str]) -> tuple[int, str]:
        if args[:1] == ["api"]:
            return 0, ""
        if args[:2] == ["run", "view"]:
            return 0, ""
        if args[:2] == ["pr", "checks"] and hosting.number is not None:
            return 0, json.dumps([check])
        return answered(args)

    with monkeypatch.context() as patched:
        patched.setattr(hosting, "_answer", custom_checks)
        yield


@contextmanager
def _fast_ci_wait_clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    now = [0.0]

    def fake_monotonic() -> float:
        return now[0]

    def fake_sleep(seconds: float) -> None:
        now[0] += max(seconds, 1.0)

    module = SimpleNamespace(**vars(time))
    module.monotonic = fake_monotonic
    module.sleep = fake_sleep
    with monkeypatch.context() as patched:
        patched.setattr(review_loop, "time", module)
        yield


@pytest.mark.parametrize("ledger_commits", [1, 2], ids=["one-ledger-commit", "two-ledger-commits"])
def test_stage_4_approves_from_pr_head_ci_when_ahead_by_ledger_commits_only(
    review: ResumedReview, ledger_commits: int
) -> None:
    branch = _git(review.flow.host, "rev-parse", "--abbrev-ref", "HEAD")
    pr_head = _git(review.flow.repo.origin, "rev-parse", f"refs/heads/{branch}")
    for index in range(1, ledger_commits + 1):
        _commit_ledger_row(review.flow.host, f"ledger-only-{index}")
    assert _git(review.flow.host, "rev-parse", "HEAD") != pr_head

    seen = _run_targeted_review(review)

    _assert_approved_from_ci_head(review, seen)


def test_stage_4_approves_on_next_model_after_in_run_quota_stop_leaves_ledger_commit_local(
    review: ResumedReview,
) -> None:
    review.agents.quota_spent_at = (1,)

    seen = _run_targeted_review(review, iterations=3)

    assert review.agents.reviews == 2
    _assert_approved_from_ci_head(review, seen)


def test_stage_4_approves_on_new_start_after_all_models_exhaust_quota_and_leave_ledger_local(
    review: ResumedReview,
) -> None:
    branch = _git(review.flow.host, "rev-parse", "--abbrev-ref", "HEAD")
    main_before = _git(review.flow.repo.origin, "rev-parse", "refs/heads/main")
    origin_before = _git(review.flow.repo.origin, "rev-parse", f"refs/heads/{branch}")
    review.agents.quota_spent_at = tuple(range(1, 30))

    parked = _run_targeted_review(review, iterations=3)

    assert parked.review_status == "failed"
    assert _git(review.flow.repo.origin, "rev-parse", "refs/heads/main") == main_before
    assert _git(review.flow.repo.origin, "rev-parse", f"refs/heads/{branch}") == origin_before
    assert _git(review.flow.host, "rev-parse", "HEAD") != origin_before

    review.agents.quota_spent_at = ()
    resumed = _run_targeted_review(review, iterations=3)

    _assert_approved_from_ci_head(review, resumed)


def test_stage_4_does_not_approve_from_older_pr_ci_when_code_changed_locally(review: ResumedReview) -> None:
    _commit_code_change(review.flow.host, "print('unpushed code change')\n")

    seen = _run_targeted_review(review)

    assert seen.review_status == "failed"
    assert _ci_checks(review.flow).get("test_source") != "ci_head"


def test_stage_4_does_not_approve_ledger_ahead_head_when_pr_ci_is_red(
    review: ResumedReview, monkeypatch: pytest.MonkeyPatch
) -> None:
    _commit_ledger_row(review.flow.host, "ledger-before-red-ci")
    failing_check = {**PASSING_CHECK, "bucket": "fail", "state": "FAILURE"}

    with _override_pr_checks(review, monkeypatch, failing_check):
        seen = _run_targeted_review(review, iterations=1)

    assert seen.review_status == "failed"


def test_stage_4_does_not_approve_ledger_ahead_head_when_pr_ci_stays_pending(
    review: ResumedReview, monkeypatch: pytest.MonkeyPatch
) -> None:
    _commit_ledger_row(review.flow.host, "ledger-before-pending-ci")
    pending_check = {**PASSING_CHECK, "bucket": "pending", "state": "IN_PROGRESS"}

    with _override_pr_checks(review, monkeypatch, pending_check), _fast_ci_wait_clock(monkeypatch):
        seen = _run_targeted_review(review, iterations=1)

    assert seen.review_status == "failed"
