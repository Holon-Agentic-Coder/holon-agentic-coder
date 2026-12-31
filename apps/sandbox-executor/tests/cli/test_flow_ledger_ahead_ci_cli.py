from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow.review import loop as review_loop

from tests.cli.test_flow_background_fail_closed_cli import PASSING_CHECK, Seen, flow
from tests.cli.test_flow_resumed_review_cli import LEFT_OPEN, ResumedReview, review
from tests.flow.helpers import _git

__all__ = ["flow", "review"]

UNMEASURED = TestMeasurement(None, None, None, None, 0, "no targeted tests", "")


def _branch(repo: Path) -> str:
    return _git(repo, "rev-parse", "--abbrev-ref", "HEAD")


def _head(repo: Path, ref: str = "HEAD") -> str:
    return _git(repo, "rev-parse", ref)


def _commit_ledger_only(repo: Path, count: int) -> str:
    ledger = repo / "holon-knowledge" / "ledger" / "reviews.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    for index in range(1, count + 1):
        prior = ledger.read_text(encoding="utf-8") if ledger.exists() else ""
        ledger.write_text(prior + json.dumps({"entry_type": "review", "seq": index}) + "\n", encoding="utf-8")
        _git(repo, "add", "--", "holon-knowledge/ledger/reviews.jsonl")
        _git(repo, "commit", "-q", "-m", f"chore(review): local ledger {index}")
    return _head(repo)


def _run_targeted(review: ResumedReview, *, objecting: bool = False, iterations: int = 4) -> Seen:
    review.agents.answer = LEFT_OPEN
    review.agents.objecting = objecting
    review.agents.reviews = 0
    review.agents.handed = []
    review.iterations += iterations
    return review.flow.run(
        "--max-review-iterations",
        str(review.iterations),
        "--targeted-review-tests",
        switch=False,
    )


def _review_payload(review: ResumedReview) -> dict[str, Any]:
    checkpoint = json.loads(review.flow.repo.checkpoint.read_bytes())
    return checkpoint["context"]["stage_results"]["review"]["payload"]


def _ci_checks(review: ResumedReview) -> dict[str, Any]:
    return _review_payload(review)["review_package"]["ci_checks"]


def _stub_pr_checks(review: ResumedReview, monkeypatch: pytest.MonkeyPatch, checks: list[dict[str, Any]]) -> None:
    hosting = review.flow.hosting
    answered = hosting._answer

    def answer(args: list[str]) -> tuple[int, str]:
        if args[:2] == ["pr", "checks"] and hosting.number is not None:
            return 0, json.dumps(checks)
        if args[:1] == ["api"]:
            return 0, ""
        return answered(args)

    monkeypatch.setattr(hosting, "_answer", answer)


def _fast_clock_time() -> SimpleNamespace:
    now = [0.0]

    def monotonic() -> float:
        return now[0]

    def sleep(seconds: float) -> None:
        now[0] += max(float(seconds), 1.0)

    module = SimpleNamespace(**vars(time))
    module.monotonic = monotonic
    module.sleep = sleep
    return module


@pytest.mark.parametrize("ledger_commits", [1, 2], ids=["one-ledger-commit", "two-ledger-commits"])
def test_ledger_only_commits_ahead_approve_from_pr_head_ci(review: ResumedReview, ledger_commits: int) -> None:
    branch = _branch(review.flow.host)
    pr_head = _head(review.flow.repo.origin, f"refs/heads/{branch}")
    local_head = _commit_ledger_only(review.flow.host, ledger_commits)
    assert local_head != pr_head
    review.flow.spawns.outcome = UNMEASURED

    seen = _run_targeted(review, objecting=False)

    ci = _ci_checks(review)
    assert seen.exit_code == 0
    assert seen.review_status == "approved"
    assert seen.foreground_suites == 0
    assert review.logged(f"Test evidence for {local_head[:7]}: ci_head")
    assert not review.logged("test results not measured")
    assert ci["test_source"] == "ci_head"
    assert ci["test_head_sha"] == local_head
    assert any(c.get("name") == "unit (ubuntu-latest)" and c.get("bucket") == "pass" for c in ci["checks"])
    assert all(c.get("name") != "local_tests" for c in ci["checks"])


def test_in_run_quota_stop_switching_model_approves_from_pr_head_ci(review: ResumedReview) -> None:
    review.flow.spawns.outcome = UNMEASURED
    review.agents.quota_spent_at = (1,)

    seen = _run_targeted(review, objecting=False, iterations=4)

    ci = _ci_checks(review)
    assert seen.exit_code == 0
    assert seen.review_status == "approved"
    assert seen.foreground_suites == 0
    assert review.agents.reviews == 2
    assert ci["test_source"] == "ci_head"
    assert not review.logged("test results not measured")
    assert all(c.get("name") != "local_tests" for c in ci["checks"])


def test_new_start_after_all_models_hit_quota_approves_from_pr_head_ci(review: ResumedReview) -> None:
    branch = _branch(review.flow.host)
    origin_before = _head(review.flow.repo.origin, f"refs/heads/{branch}")
    main_before = _head(review.flow.repo.origin, "refs/heads/main")
    review.flow.spawns.outcome = UNMEASURED
    review.agents.quota_spent_at = tuple(range(1, 30))

    parked = _run_targeted(review, objecting=False, iterations=4)

    local_after_park = _head(review.flow.host)
    assert parked.review_status != "approved"
    assert local_after_park != origin_before
    assert _head(review.flow.repo.origin, f"refs/heads/{branch}") == origin_before
    assert _head(review.flow.repo.origin, "refs/heads/main") == main_before

    review.agents.quota_spent_at = ()
    resumed = _run_targeted(review, objecting=False, iterations=4)

    ci = _ci_checks(review)
    assert resumed.exit_code == 0
    assert resumed.review_status == "approved"
    assert resumed.foreground_suites == 0
    assert ci["test_source"] == "ci_head"
    assert ci["test_head_sha"] == local_after_park
    assert not review.logged("test results not measured")
    assert all(c.get("name") != "local_tests" for c in ci["checks"])


def test_changed_code_file_ahead_of_pr_head_does_not_approve_from_pr_ci(review: ResumedReview) -> None:
    (review.flow.host / "src" / "app.py").write_text("print('local unpushed change')\n", encoding="utf-8")
    _git(review.flow.host, "commit", "-q", "-am", "feat: local code change")
    review.flow.spawns.outcome = UNMEASURED

    seen = _run_targeted(review, objecting=False, iterations=1)

    assert seen.review_status != "approved"
    assert _ci_checks(review).get("test_source") != "ci_head"


def test_red_pr_ci_when_ledger_ahead_does_not_approve(review: ResumedReview, monkeypatch: pytest.MonkeyPatch) -> None:
    _commit_ledger_only(review.flow.host, 1)
    _stub_pr_checks(review, monkeypatch, [{**PASSING_CHECK, "bucket": "fail", "state": "FAILURE"}])
    review.flow.spawns.outcome = UNMEASURED

    seen = _run_targeted(review, objecting=False, iterations=1)

    assert seen.review_status != "approved"


def test_pending_pr_ci_past_bounded_wait_when_ledger_ahead_does_not_approve(
    review: ResumedReview, monkeypatch: pytest.MonkeyPatch
) -> None:
    _commit_ledger_only(review.flow.host, 1)
    _stub_pr_checks(review, monkeypatch, [{**PASSING_CHECK, "bucket": "pending", "state": "IN_PROGRESS"}])
    monkeypatch.setattr(review_loop, "time", _fast_clock_time())
    review.flow.spawns.outcome = UNMEASURED

    seen = _run_targeted(review, objecting=False, iterations=1)

    assert seen.review_status != "approved"
