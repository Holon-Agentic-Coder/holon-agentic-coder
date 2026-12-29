from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.acceptance_contract import ACCEPTANCE_RECORD_KEY, EVALUATED_UNMET_KEY, unmet_in_record
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.pr_hold_clear import _has_exact_marker
from sandbox_executor.flow.github.pr_lifecycle import open_pr_lifecycle
from sandbox_executor.flow.issue_criteria import resolve_issue_number
from sandbox_executor.flow.review.acceptance_check import review_consensus
from sandbox_executor.flow.review.open_for_person import _code_can_meet, _unmet_words
from sandbox_executor.redaction import redact_agent_secrets


def _unmet_hold(record: Mapping[str, Any], unmet: Sequence[tuple[str, str]]) -> tuple[str, str] | None:
    # why: a record without the evaluated list holds the raw words of the judge, which may not open a criterion
    holding = _code_can_meet(unmet) if EVALUATED_UNMET_KEY in record else unmet
    if not holding:
        return None
    left_open = len(unmet) - len(holding)
    beside = f", {left_open} open for a person" if left_open else ""
    return "acceptance-unmet", f"{len(holding)} acceptance criteria unmet{beside}"


def _left_open(context: FlowContext) -> list[tuple[str, str]]:
    record = review_consensus(context).get(ACCEPTANCE_RECORD_KEY)
    if not isinstance(record, dict) or EVALUATED_UNMET_KEY not in record:
        return []
    unmet = unmet_in_record(record) or []
    for_code = _code_can_meet(unmet)
    return [entry for entry in unmet if entry not in for_code]


def _left_open_comment(left_open: Sequence[tuple[str, str]], head_sha: str, issue_number: int) -> tuple[str, str]:
    named = "\n".join(
        f"- {criterion}: {reason}; to be confirmed by a person on #{issue_number}" for criterion, reason in left_open
    )
    body = redact_agent_secrets(
        f"**Open for a person** — the approval of head `{head_sha}` leaves {len(left_open)} acceptance criteria unmet, "
        f"because no code change can meet them:\n\n{named}"
    )
    marker = f"<!-- holon-pr-left-open:{hashlib.sha256(body.encode()).hexdigest()[:16]} -->"
    return f"{body}\n\n{marker}", marker


def _name_left_open(context: FlowContext, adapter: GitHubAdapter, target: str) -> None:
    left_open, issue_number = _left_open(context), resolve_issue_number(context)
    if not left_open or issue_number is None:
        return
    # why: a resume that goes straight to Stage 5 logs no acceptance result, so the end of the flow names them
    context.log(f"[Flow Engine] Approved with {_unmet_words(left_open)}.")
    data, _early_result = open_pr_lifecycle(adapter, target, context.log, "naming the criteria left open")
    if data is None:
        return
    head_sha = str(review_consensus(context).get("target_commit") or "")
    body, marker = _left_open_comment(left_open, head_sha, issue_number)
    if _has_exact_marker(data.get("comments"), marker):
        return
    res = adapter.gh_result(["pr", "comment", str(data.get("number") or target), "--body", body])
    if not res.ok:
        err = redact_agent_secrets(res.error or res.output or "gh pr comment failed")
        context.log(f"WARNING: Failed to name the criteria left open for a person on PR {target}: {err}")
