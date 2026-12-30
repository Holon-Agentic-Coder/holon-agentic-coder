from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from sandbox_executor.flow.constants import CI_REGISTRATION_POLL_SECONDS
from sandbox_executor.flow.github.ci import _extract_failed_ci_check_names
from sandbox_executor.flow.github.ci_failure_detail import STEP_LOOKUP_TIMEOUT_SECONDS
from sandbox_executor.flow.github.forge import GitForge

logger = logging.getLogger(__name__)

MAX_TIMING_RERUNS = 3

RERUN_NOT_DISPATCHED = "the rerun could not be dispatched"

Settled = tuple[dict[str, Any], dict[str, Any]]

_TIMING_RERUN = "timing_rerun"
_CHECKOUT_RERUN = "checkout_rerun"
_CAUSES = {
    _TIMING_RERUN: "timing-gate failure on unchanged code",
    _CHECKOUT_RERUN: "a job that GitHub cancelled at its time limit during checkout",
}


@dataclass
class _Reruns:
    run_ids: list[str] = field(default_factory=list)
    outcomes: list[str] = field(default_factory=list)
    reason: str = ""

    def as_record(self) -> dict[str, Any]:
        reason = {"reason": self.reason} if self.reason else {}
        if not self.outcomes:
            return {"attempted": False, **reason}
        summary = {"attempted": True, "run_ids": self.run_ids, "outcome": self.outcomes[-1]}
        return {**summary, "attempts": len(self.outcomes), "outcomes": self.outcomes, **reason}


def _rerun_kind(record: dict[str, Any]) -> str:
    cut_off_in_checkout = [bool(detail.get("checkout_time_limit")) for detail in record["failed_details"]]
    return _CHECKOUT_RERUN if cut_off_in_checkout and all(cut_off_in_checkout) else _TIMING_RERUN


def _wait_for_rerun_start(probe: Callable[[], dict[str, Any]], names: list[str], policy: Any, timeout: float) -> None:
    deadline = policy.clock() + timeout
    while set(_extract_failed_ci_check_names(probe())) & set(names):
        remaining = deadline - policy.clock()
        if remaining <= 0:
            return
        policy.sleep(max(0.0, min(CI_REGISTRATION_POLL_SECONDS, remaining)))


def _dispatch_rerun(github: GitForge, run_id: str) -> bool:
    try:
        return github.rerun_run(run_id, timeout=STEP_LOOKUP_TIMEOUT_SECONDS, failed_only=True)
    except Exception as exc:
        logger.warning("Timing rerun dispatch for run %s failed (%s)", run_id, type(exc).__name__)
        return False


def _retry_timing_noise(
    log: Callable[[str], None],
    record: dict[str, Any],
    ci_status: dict[str, Any],
    eligible: Callable[[dict[str, Any], dict[str, Any]], list[str] | None],
    rerun_once: Callable[[dict[str, Any], list[str]], Settled | None],
) -> dict[str, Any]:
    reruns_by_kind: dict[str, _Reruns] = {}
    for attempt in range(1, MAX_TIMING_RERUNS + 1):
        run_ids = eligible(record, ci_status)
        if not run_ids:
            break
        kind = _rerun_kind(record)
        reruns = reruns_by_kind.setdefault(kind, _Reruns())
        log(
            f"Final-head CI: rerunning {_CAUSES[kind]} (attempt {attempt} of {MAX_TIMING_RERUNS}): {', '.join(run_ids)}"
        )
        retried = rerun_once(record, run_ids)
        if retried is None:
            reruns.reason = RERUN_NOT_DISPATCHED
            break
        record, ci_status = retried
        reruns.run_ids = reruns.run_ids or run_ids
        reruns.outcomes.append(record["state"])
    return {**record, **{kind: reruns.as_record() for kind, reruns in reruns_by_kind.items()}}
