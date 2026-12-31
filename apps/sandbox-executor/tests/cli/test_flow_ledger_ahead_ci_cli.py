from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from sandbox_executor.entrypoint.targeted_test_mode import NOT_MEASURED
from sandbox_executor.ledger import read_merged_rows

from tests.cli.test_flow_background_fail_closed_cli import PASSING_CHECK, ReviewResumeRun, flow
from tests.cli.test_flow_resumed_review_cli import LEFT_OPEN, ResumedReview, review
from tests.flow.helpers import _git

__all__ = ["PASSING_CHECK", "ReviewResumeRun", "flow", "review"]


def _commit_ledger_row(host: Path, execution_id: str) -> str:
    ledger = host / "holon-knowledge" / "ledger" / "executions.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with ledger.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"entry_type": "action", "execution_id": execution_id}) + "\n")
    _git(host, "add", "--", "holon-knowledge/ledger/executions.jsonl")
    _git(host, "commit", "-q", "-m", f"chore(review): record review ledger rows ({execution_id})")
    return _git(host, "rev-parse", "HEAD")


def _checkpoint_context(review: ResumedReview) -> dict[str, Any]:
    return json.loads(review.flow.repo.checkpoint.read_bytes())["context"]


def _ci_summary(review: ResumedReview) -> dict[str, Any]:
    rows = [row for row in read_merged_rows(review.flow.ledger) if isinstance(row.get("ci_checks_summary"), dict)]
    return rows[-1]["ci_checks_summary"] if rows else {}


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


def test_ledger_only_commit_ahead_accepts_green_pr_ci(review: ResumedReview) -> None:
    review.flow.spawns.outcome = NOT_MEASURED
    local_head = _commit_ledger_row(review.flow.host, "E-ledger-1")

    seen = _run_targeted(review)
    ci_status = _ci_summary(review)

    assert seen.exit_code == 0
    assert seen.review_status == "approved"
    assert seen.foreground_suites == 0
    assert review.logged(f"Test evidence for {local_head[:7]}: ci_head")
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
    assert ci_status.get("test_source") == "ci_head"
    assert [check.get("name") for check in ci_status.get("checks", [])] != ["local_tests"]
