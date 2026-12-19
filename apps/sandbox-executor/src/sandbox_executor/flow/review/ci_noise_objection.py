from __future__ import annotations

from collections.abc import Sequence

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.ci_failure_detail import short_sha
from sandbox_executor.flow.review.ci_failure_routing import NOISE_TIMING, FailedRun
from sandbox_executor.flow.review.ci_inspection import CiInspection


def _without_timing_finding(
    context: FlowContext, ci: CiInspection, head: str, classes: Sequence[tuple[FailedRun, str]]
) -> CiInspection:
    if not classes or any(cls != NOISE_TIMING for _run, cls in classes):
        return ci
    names = ", ".join(dict.fromkeys(run.name for run, _cls in classes if run.name))
    context.log(
        f"[Review Loop] CI on {short_sha(head)} failed only by the timing gate ({names}); "
        "the reviewer findings go to the resolver without a CI finding."
    )
    return ci._replace(ci_finding=False)
