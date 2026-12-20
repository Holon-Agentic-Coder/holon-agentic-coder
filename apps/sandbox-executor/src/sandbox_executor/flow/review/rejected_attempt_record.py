from __future__ import annotations

import time
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.records import _bounded_error_context, record_review_action
from sandbox_executor.flow.review.rejected_patch_host import _persist_rejected_patch
from sandbox_executor.flow.review.resolver import ResolverOutcome
from sandbox_executor.ledger import generate_action_id
from sandbox_executor.ledger.order import utc_now_z


def _rejection_details(outcome: ResolverOutcome) -> tuple[str, str | None]:
    if not outcome.tests_passed or outcome.test_summary or outcome.failed_tests:
        return "pre-push tests failed", _bounded_error_context(outcome.test_summary) if outcome.test_summary else None
    if outcome.rejected_patch and outcome.error:
        return "scope guard refused push", _bounded_error_context(outcome.error)
    return "pre-push tests failed", None


def _record_rejected_attempt(
    context: FlowContext, exec_file: str, review_target: str, iteration: int, outcome: ResolverOutcome
) -> None:
    if not (outcome.rejected_patch or outcome.rejected_patch_text or outcome.failed_tests or outcome.test_summary):
        return
    patch_path = outcome.rejected_patch
    if outcome.rejected_patch_text:
        patch_path = _persist_rejected_patch(context.repo_dir, iteration, patch_path, outcome.rejected_patch_text)
    reason, error_context = _rejection_details(outcome)
    # why: the ledger writer redacts every string again, so the row needs no local redaction.
    row: dict[str, Any] = {
        "action_id": generate_action_id("ACT-RES"),
        "execution_id": f"REV-RES-{iteration}-{int(time.time())}",
        "action": f"Review Loop iteration {iteration} resolver change rejected: {reason}",
        "category": "code",
        "target": review_target,
        "outcome": "failure",
        "entry_type": "action",
        "action_origin": "pr_review",
        "review_iteration": iteration,
        "labels": ["review", "resolver", f"iteration-{iteration}", "rejected-attempt"],
        "error_context": error_context,
        "rejected_patch": patch_path,
        "failed_tests": list(outcome.failed_tests),
        "created_at": utc_now_z(),
    }
    record_review_action(context, exec_file, row)
