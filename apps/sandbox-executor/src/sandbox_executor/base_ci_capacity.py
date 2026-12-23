from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

HeadCheck = dict[str, Any]
HeadChecksProbe = Callable[[str], "list[HeadCheck] | None"]
CheckPredicate = Callable[[Mapping[str, Any]], bool]

rerun_log: Callable[[str], None] = logging.getLogger(__name__).info

_PENDING_STATUS = "queued"
_CANCELLED_AGAIN_SUFFIX = " (capacity cancel, re-run once as run {run_id}, cancelled again)"
_DISPATCH_REFUSED_SUFFIX = " (capacity cancel, re-run of run {run_id} could not be dispatched)"

_CheckAttempt = tuple[str, Any]


@dataclass(frozen=True)
class CapacityRerun:
    no_step_ran: CheckPredicate
    rerun: Callable[[str], bool]


def _attempt_of(check: Mapping[str, Any]) -> _CheckAttempt:
    return (str(check.get("name")), check.get("check_run_id"))


def _with_name_suffix(check: HeadCheck, suffix: str) -> HeadCheck:
    run_id = str(check.get("run_id") or "")
    return {**check, "name": f"{check.get('name')}{suffix.format(run_id=run_id)}"}


@dataclass
class _CapacityRerunMemory:
    capacity: CapacityRerun
    is_cancelled: CheckPredicate
    is_failed: CheckPredicate
    log: Callable[[str], None]
    superseded_attempts: set[_CheckAttempt] = field(default_factory=set)
    rerun_runs: set[str] = field(default_factory=set)
    refused_runs: set[str] = field(default_factory=set)

    def _fresh_cancelled(self, checks: list[HeadCheck]) -> list[HeadCheck]:
        return [c for c in checks if self.is_cancelled(c) and _attempt_of(c) not in self.superseded_attempts]

    def _has_untried_run(self, check: HeadCheck) -> bool:
        run_id = str(check.get("run_id") or "")
        return bool(run_id) and run_id not in self.rerun_runs and run_id not in self.refused_runs

    def _only_capacity_cancels(self, checks: list[HeadCheck], fresh_cancelled: list[HeadCheck]) -> bool:
        if not fresh_cancelled or any(self.is_failed(check) for check in checks):
            return False
        if not all(self._has_untried_run(check) for check in fresh_cancelled):
            return False
        # why: no_step_ran costs one lookup per check, so it is asked only after every free condition holds
        return all(self.capacity.no_step_ran(check) for check in fresh_cancelled)

    def _rerun_once(self, checks: list[HeadCheck], fresh_cancelled: list[HeadCheck]) -> None:
        run_ids = list(dict.fromkeys(str(check.get("run_id") or "") for check in fresh_cancelled))
        for run_id in run_ids:
            (self.rerun_runs if self.capacity.rerun(run_id) else self.refused_runs).add(run_id)
        # why: a re-run restarts every check of the run, so a sibling still pending now may land cancelled later
        self.superseded_attempts.update(
            _attempt_of(check) for check in checks if str(check.get("run_id") or "") in self.rerun_runs
        )
        names = ", ".join(str(check.get("name")) for check in fresh_cancelled)
        refused = [run_id for run_id in run_ids if run_id in self.refused_runs]
        refused_note = f"; re-run of run {', '.join(refused)} could not be dispatched" if refused else ""
        self.log(
            f"Base CI gate: capacity cancel with no step run on {names}; "
            f"re-running run {', '.join(run_ids)} once{refused_note}"
        )

    def _shown(self, check: HeadCheck) -> HeadCheck:
        if _attempt_of(check) in self.superseded_attempts:
            return {**check, "status": _PENDING_STATUS, "conclusion": ""}
        if not self.is_cancelled(check):
            return check
        run_id = str(check.get("run_id") or "")
        if run_id in self.rerun_runs:
            return _with_name_suffix(check, _CANCELLED_AGAIN_SUFFIX)
        if run_id in self.refused_runs:
            return _with_name_suffix(check, _DISPATCH_REFUSED_SUFFIX)
        return check

    def shown_checks(self, checks: list[HeadCheck]) -> list[HeadCheck]:
        fresh_cancelled = self._fresh_cancelled(checks)
        if self._only_capacity_cancels(checks, fresh_cancelled):
            self._rerun_once(checks, fresh_cancelled)
        return [self._shown(check) for check in checks]


def capacity_rerun_probe(
    probe: HeadChecksProbe,
    capacity: CapacityRerun,
    is_cancelled: CheckPredicate,
    is_failed: CheckPredicate,
    log: Callable[[str], None],
) -> HeadChecksProbe:
    memory = _CapacityRerunMemory(capacity, is_cancelled, is_failed, log)

    def probe_with_capacity_rerun(sha: str) -> list[HeadCheck] | None:
        checks = probe(sha)
        return None if checks is None else memory.shown_checks(checks)

    return probe_with_capacity_rerun
