from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint.targeted_test_mode import NOT_MEASURED
from sandbox_executor.ledger import read_merged_rows

from tests.cli.test_flow_background_fail_closed_cli import PASSING_CHECK, ReviewResumeRun, flow
from tests.cli.test_flow_resumed_review_cli import LEFT_OPEN, ResumedReview, review
from tests.flow.helpers import _git
from tests.flow.sleep_patch import scoped_sleep_patch

__all__ = ["PASSING_CHECK", "ReviewResumeRun", "flow", "review"]


def _commit_ledger_row(host: Path, execution_id: str) -> str:
    ledger = host / "holon-knowledge" / "ledger" / "executions.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with ledger.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"entry_type": "action", "execution_id": execution_id}) + "\n")
    _git(host, "add", "--", "holon-knowledge/ledger/executions.jsonl")
    _git(host, "commit", "-q", "-m", f"chore(review): record review ledger rows ({execution_id})")
    return _git(host, "rev-parse", "HEAD")


def _commit_code_change(host: Path, content: str) -> str:
    (host / "src" / "app.py").write_text(content, encoding="utf-8")
    _git(host, "add", "--", "src/app.py")
    _git(host, "commit", "-q", "-m", "fix(app): unpushed code edit")
    return _git(host, "rev-parse", "HEAD")


def _ci_summary(review: ResumedReview) -> dict[str, Any]:
    rows = [row for row in read_merged_rows(review.flow.ledger) if isinstance(row.get("ci_checks_summary"), dict)]
    return rows[-1]["ci_checks_summary"] if rows else {}


def _origin_branch_head(review: ResumedReview) -> str:
    branch = _git(review.flow.host, "rev-parse", "--abbrev-ref", "HEAD")
    return _git(review.flow.repo.origin, "rev-parse", f"refs/heads/{branch}")


def _run_targeted(review: ResumedReview, *, iterations: int = 2) -> Any:
    review.agents.answer = LEFT_OPEN
    review.agents.objecting = False
    review.agents.reviews = 0
    review.agents.handed = []
    review.iterations += iterations
    return review.flow.run(
        "--targeted-review-tests",
        "--max-review-iterations",
        str(review.iterations),
        switch=False,
    )


def _override_checks(
    review: ResumedReview, monkeypatch: pytest.MonkeyPatch, checks: list[dict[str, Any]]
) -> None:
    hosting = review.flow.hosting
    answered = hosting._answer

    def custom_answer(args: list[str]) -> tuple[int, str]:
        if args[:1] == ["api"]:
            return 0, ""
        if args[:2] == ["pr", "checks"] and hosting.number is not None:
            return 0, json.dumps(checks)
        return answered(args)

    monkeypatch.setattr(hosting, "_answer", custom_answer)


@pytest.mark.parametrize("commit_count", [1, 2], ids=["one-ledger-commit", "two-ledger-commits"])
def test_ledger_only_commits_ahead_accept_green_pr_ci(review: ResumedReview, commit_count: int) -> None:
    review.flow.spawns.outcome = NOT_MEASURED
    local_head = ""
    for index in range(1, commit_count + 1):
        local_head = _commit_ledger_row(review.flow.host, f"E-ledger-{index}")

    seen = _run_targeted(review)
    ci_status = _ci_summary(review)

    assert seen.exit_code == 0
    assert seen.review_status == "approved"
    assert seen.foreground_suites == 0
    assert review.logged(f"Test evidence for {local_head[:7]}: ci_head")
    assert ci_status.get("source") == "github_cli"
    assert ci_status.get("test_source") == "ci_head"
    assert ci_status.get("test_head_sha") == local_head
    assert [check.get("name") for check in ci_status.get("checks", [])] != ["local_tests"]


def test_quota_stop_next_model_accepts_green_pr_ci(review: ResumedReview) -> None:
    review.flow.spawns.outcome = NOT_MEASURED
    review.agents.quota_spent_at = (1,)

    seen = _run_targeted(review, iterations=3)
    ci_status = _ci_summary(review)

    assert seen.exit_code == 0
    assert seen.review_status == "approved"
    assert seen.foreground_suites == 0
    assert review.agents.reviews == 2
    assert review.logged(": ci_head (")
    assert ci_status.get("source") == "github_cli"
    assert ci_status.get("test_source") == "ci_head"
    assert [check.get("name") for check in ci_status.get("checks", [])] != ["local_tests"]


def test_new_start_after_quota_park_accepts_green_pr_ci(review: ResumedReview) -> None:
    review.flow.spawns.outcome = NOT_MEASURED
    pr_head_before = _origin_branch_head(review)
    review.agents.quota_spent_at = tuple(range(1, 30))

    parked = _run_targeted(review, iterations=3)
    parked_local_head = _git(review.flow.host, "rev-parse", "HEAD")

    assert parked.exit_code == 3
    assert parked.review_status == "failed"
    assert parked_local_head != pr_head_before
    assert _origin_branch_head(review) == pr_head_before

    review.agents.quota_spent_at = ()
    resumed = _run_targeted(review, iterations=3)
    ci_status = _ci_summary(review)

    assert resumed.exit_code == 0
    assert resumed.review_status == "approved"
    assert resumed.foreground_suites == 0
    assert review.logged(f"Test evidence for {parked_local_head[:7]}: ci_head")
    assert ci_status.get("source") == "github_cli"
    assert ci_status.get("test_source") == "ci_head"
    assert ci_status.get("test_head_sha") == parked_local_head
    assert [check.get("name") for check in ci_status.get("checks", [])] != ["local_tests"]


def test_unpushed_code_change_does_not_approve_from_older_pr_ci(review: ResumedReview) -> None:
    review.flow.spawns.outcome = NOT_MEASURED
    local_head = _commit_code_change(review.flow.host, "print('unpushed change')\n")

    seen = _run_targeted(review)
    ci_status = _ci_summary(review)

    assert seen.exit_code == 1
    assert seen.review_status == "failed"
    assert not review.logged(f"Test evidence for {local_head[:7]}: ci_head")
    assert ci_status.get("test_source") != "ci_head"


def test_ledger_ahead_with_red_pr_ci_does_not_approve(
    review: ResumedReview, monkeypatch: pytest.MonkeyPatch
) -> None:
    review.flow.spawns.outcome = NOT_MEASURED
    _commit_ledger_row(review.flow.host, "E-red-ci")
    failing_check = {**PASSING_CHECK, "bucket": "fail", "state": "FAILURE"}
    _override_checks(review, monkeypatch, [failing_check])

    seen = _run_targeted(review)

    assert seen.exit_code == 1
    assert seen.review_status == "failed"
    assert not review.logged(": ci_head (")


def test_ledger_ahead_with_pending_pr_ci_does_not_approve(
    review: ResumedReview, monkeypatch: pytest.MonkeyPatch
) -> None:
    review.flow.spawns.outcome = NOT_MEASURED
    _commit_ledger_row(review.flow.host, "E-pending-ci")
    pending_check = {**PASSING_CHECK, "bucket": "pending", "state": "IN_PROGRESS"}
    _override_checks(review, monkeypatch, [pending_check])
    monkeypatch.setattr(
        "sandbox_executor.flow.review.loop_runtime.resolve_review_ci_wait_seconds",
        lambda *_args, **_kwargs: 0.0,
    )

    with scoped_sleep_patch("sandbox_executor.flow.review.loop"):
        seen = _run_targeted(review)

    assert seen.exit_code == 1
    assert seen.review_status == "failed"
    assert not review.logged(": ci_head (")
