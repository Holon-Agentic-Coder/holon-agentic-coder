from __future__ import annotations

import dataclasses
from collections.abc import Hashable, Iterable, Mapping
from typing import Any

from sandbox_executor.review_report_dispositions import finding_signature

DEFAULT_MAX_REVIEW_ITERATIONS = 25
RE_SCOPE_FINDINGS_LIMIT = 5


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


def _last_iteration_signatures(loop_res: Mapping[str, Any]) -> set[Hashable]:
    return {
        finding_signature(f.get("severity"), f.get("file"), f.get("line"), f.get("summary"))
        for reviewer in loop_res.get("reviewers") or []
        if isinstance(reviewer, Mapping)
        for f in reviewer.get("findings") or []
        if isinstance(f, Mapping)
    }


def _applied_at_cap(loop_res: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    # why: disposition ids repeat each iteration; only a signature the last review raised marks an unreviewed fix.
    last_iteration = _last_iteration_signatures(loop_res)
    return [
        disposition
        for disposition in loop_res.get("dispositions") or []
        if isinstance(disposition, Mapping)
        and disposition.get("disposition") == "applied"
        and finding_signature(
            disposition.get("severity"), disposition.get("path"), disposition.get("line"), disposition.get("summary")
        )
        in last_iteration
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
        f"Reviewers: {summaries}. Amend the intent and resume the flow from its checkpoint with --amend-intent, "
        "or resume with a higher --max-review-iterations."
    )
