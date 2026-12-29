from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.flow.github.ci_policy import _extract_failed_ci_check_names
from sandbox_executor.flow.github.ci_wait import is_pending_only, pending_checks_by_name
from sandbox_executor.flow.review.verdict import render_all_reviewer_verdicts
from sandbox_executor.review_accounting import accounting_of, render_accounting_lines

_CI_FINDING_PREFIX = "FIND-CI"
_CI_BLOCKER_LABEL = "external CI blocker"


def _ci_blockers_left_unnamed(loop_res: Mapping[str, Any], named: Sequence[str]) -> list[str]:
    approved = (loop_res.get("consensus") or {}).get("approved")
    if approved or not loop_res.get("reviewers"):
        return []
    if any(_CI_FINDING_PREFIX in blocker or _CI_BLOCKER_LABEL in blocker for blocker in named):
        return []
    return _ci_blockers_of_result(loop_res)


def _ci_blockers_of_result(loop_res: Mapping[str, Any]) -> list[str]:
    ci_checks = loop_res.get("ci_checks") or {}
    failed = _extract_failed_ci_check_names(ci_checks, bool(loop_res.get("tests_failed")))
    ci_ids = [str(fid) for fid in loop_res.get("findings") or () if str(fid).startswith(_CI_FINDING_PREFIX)]
    if ci_ids:
        checks = f" ({', '.join(failed)})" if failed else ""
        return [f"{_CI_BLOCKER_LABEL}: {fid}{checks}" for fid in ci_ids]
    if failed or not is_pending_only(ci_checks):
        return [f"{_CI_BLOCKER_LABEL}: {name}" for name in failed]
    return [f"{_CI_BLOCKER_LABEL}: {name} pending" for name in pending_checks_by_name(ci_checks)]


def _format_review_loop_log_lines(loop_res: Mapping[str, Any], ci_at_verdict_line: str) -> list[str]:
    verdicts = render_all_reviewer_verdicts(loop_res.get("reviewers") or ())
    # why: a checkpoint keeps only the tail of the flow log, so the verdicts share one line to push less of it out.
    lines = ["  " + "; ".join(verdicts)] if verdicts else []
    # why: the loop records a red CI as a FIND-CI finding, never as a consensus blocker, so it is named from the result.
    named = [str(blocker) for blocker in loop_res.get("consensus_blockers") or ()]
    if blockers := [*named, *_ci_blockers_left_unnamed(loop_res, named)]:
        lines.append("  Consensus blockers: " + "; ".join(blockers))
    lines.extend(render_accounting_lines(accounting_of(loop_res)))
    lines.append(ci_at_verdict_line)
    return lines
