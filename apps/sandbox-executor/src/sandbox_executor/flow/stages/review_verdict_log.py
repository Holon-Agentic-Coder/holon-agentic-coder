from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sandbox_executor.flow.review.verdict import render_all_reviewer_verdicts
from sandbox_executor.review_accounting import accounting_of, render_accounting_lines


def _format_review_loop_log_lines(loop_res: Mapping[str, Any], ci_at_verdict_line: str) -> list[str]:
    lines = [f"  {verdict}" for verdict in render_all_reviewer_verdicts(loop_res.get("reviewers") or ())]
    if blockers := loop_res.get("consensus_blockers"):
        lines.append("  Consensus blockers: " + "; ".join(str(blocker) for blocker in blockers))
    lines.extend(render_accounting_lines(accounting_of(loop_res)))
    lines.append(ci_at_verdict_line)
    return lines
