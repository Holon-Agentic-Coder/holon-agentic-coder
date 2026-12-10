from __future__ import annotations

import dataclasses
import re
from collections.abc import Hashable, Iterable, Mapping
from typing import Any

DEFAULT_MAX_REVIEW_ITERATIONS = 4
RE_SCOPE_FINDINGS_LIMIT = 5
_ITERATION_FINDING_ID = re.compile(r"FIND-R(\d+)-\d+-(\d+)")


@dataclasses.dataclass(frozen=True)
class ConvergenceSignal:
    iteration: int
    open_findings: int
    new_findings: int
    repeated_findings: int
    head_moved: bool


def convergence_signal(
    iteration: int,
    signatures: Iterable[Hashable],
    previous_signatures: Iterable[Hashable],
    previous_head: str,
    head: str,
) -> ConvergenceSignal:
    current = frozenset(signatures)
    repeated = len(current & frozenset(previous_signatures))
    return ConvergenceSignal(
        iteration=iteration,
        open_findings=len(current),
        new_findings=len(current) - repeated,
        repeated_findings=repeated,
        head_moved=bool(previous_head and head and previous_head != head),
    )


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def iteration_cap_reached(consensus: Mapping[str, Any]) -> bool:
    cap = _count(consensus.get("max_review_iterations"))
    return consensus.get("approved") is not True and cap > 0 and _count(consensus.get("iterations")) >= cap


def _render_finding(finding: Mapping[str, Any]) -> str:
    location = f"{finding.get('path')}:{finding['line']}" if finding.get("line") else str(finding.get("path"))
    return f"{finding.get('severity')} {location} {finding.get('summary')}"


def _disposition_id(iteration_finding_id: str) -> str:
    matched = _ITERATION_FINDING_ID.fullmatch(iteration_finding_id)
    return f"R{matched[1]}-F{int(matched[2])}" if matched else iteration_finding_id


def _applied_at_cap(loop_res: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    # why: `findings` holds only the last iteration's ids, so an applied fix among them never had a passing re-review.
    last_iteration_ids = {_disposition_id(str(finding_id)) for finding_id in loop_res.get("findings") or []}
    return [
        disposition
        for disposition in loop_res.get("dispositions") or []
        if isinstance(disposition, Mapping)
        and disposition.get("disposition") == "applied"
        and disposition.get("id") in last_iteration_ids
    ]


def _unconverged_findings(loop_res: Mapping[str, Any]) -> list[str]:
    open_findings = [f for f in loop_res.get("open_findings") or [] if isinstance(f, Mapping)]
    rendered = [_render_finding(finding) for finding in [*open_findings, *_applied_at_cap(loop_res)]]
    return list(dict.fromkeys(rendered))[:RE_SCOPE_FINDINGS_LIMIT]


def unconverged_review_message(
    consensus: Mapping[str, Any], loop_res: Mapping[str, Any], summaries: str, reviewers_objected: bool
) -> str | None:
    if loop_res.get("no_convergence"):
        return (
            f"Autonomous review halted after {consensus.get('iterations')} iteration(s): "
            f"finding set did not converge across 3 consecutive iterations ({summaries}; rejected: no-convergence)."
        )
    if not (reviewers_objected and iteration_cap_reached(consensus)):
        return None
    findings = "; ".join(_unconverged_findings(loop_res)) or "no open finding recorded"
    return (
        f"Autonomous review stopped at the review iteration cap ({consensus.get('iterations')} of "
        f"{consensus.get('max_review_iterations')}) without converging; re-scope: {findings}. "
        f"Reviewers: {summaries}. The coordinator re-cuts the PR or resumes with a higher --max-review-iterations."
    )


def settle_review_loop(accounting: Any, consensus: Mapping[str, Any]) -> None:
    review_loop = accounting.get("review_loop") if isinstance(accounting, dict) else None
    if isinstance(review_loop, dict):
        within_cap = _count(review_loop.get("iterations")) <= _count(review_loop.get("cap"))
        review_loop["converged"] = consensus.get("approved") is True and within_cap
