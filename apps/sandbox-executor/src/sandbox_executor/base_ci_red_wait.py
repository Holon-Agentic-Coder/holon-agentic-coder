from __future__ import annotations

import contextlib
import logging
import os
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime

from sandbox_executor.base_ci_capacity import capacity_rerun_probe, rerun_log
from sandbox_executor.base_ci_gate import (
    BaseCiSeams,
    BaseCiVerdict,
    GatedContext,
    HeadChecksAdapter,
    read_base_ci,
)
from sandbox_executor.base_ci_settle import CANCELLED, FAILED
from sandbox_executor.base_ci_wait_record import WaitingFlow, WaitingRecord
from sandbox_executor.env_resolve import env_value
from sandbox_executor.github_rate_limit_wait import rate_limit_wait_bound

logger = logging.getLogger(__name__)

DEFAULT_RED_WAIT_SECONDS = 3600
RED_WAIT_ENV = "HOLON_BASE_CI_RED_WAIT_SECONDS"
# why: one reading costs up to five GitHub requests, and every waiting flow of a host shares one hourly quota
RED_WAIT_POLL_SECONDS = 120
RED_VERDICTS = frozenset({FAILED, CANCELLED})


def red_wait_seconds_from_env(env: Mapping[str, str] | None = None) -> int:
    raw = env_value(RED_WAIT_ENV, str(DEFAULT_RED_WAIT_SECONDS), env=env)
    try:
        seconds = int(raw.strip())
    except ValueError:
        seconds = -1
    if seconds < 0:
        logger.warning(
            "%s=%r is not a non-negative integer number of seconds; keeping %d.",
            RED_WAIT_ENV,
            raw,
            DEFAULT_RED_WAIT_SECONDS,
        )
        return DEFAULT_RED_WAIT_SECONDS
    return seconds


def polling_seams(repo_dir: str, head_checks: HeadChecksAdapter) -> BaseCiSeams:
    probe = head_checks.gh_head_checks_probe(repo_dir)
    # why: one probe serves every reading, since it remembers which runs it already re-ran after a capacity cancel
    if (capacity_rerun := getattr(head_checks, "capacity_rerun", None)) is not None:
        capacity = capacity_rerun(repo_dir)
        probe = capacity_rerun_probe(probe, capacity, head_checks.is_cancelled, head_checks.is_failed, rerun_log)
    return BaseCiSeams(probe=probe, pending_seconds=lambda: 0)


def _record_waiting(context: GatedContext, record: WaitingRecord, waiting: WaitingFlow) -> None:
    try:
        record.write(waiting)
    except OSError as error:
        context.log(f"Base CI gate: the wait could not be recorded in {record.path}: {error}")


def wait_while_base_is_red(
    context: GatedContext,
    first: BaseCiVerdict,
    head_checks: HeadChecksAdapter,
    seams: BaseCiSeams,
    record: WaitingRecord,
) -> BaseCiVerdict:
    limit = red_wait_seconds_from_env()
    if first.proceed or first.verdict not in RED_VERDICTS or limit == 0:
        return first
    waiting_since = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    started = seams.clock()
    verdict = first
    try:
        while not verdict.proceed and (remaining := started + limit - seams.clock()) > 0:
            in_runs = f" (run {', '.join(verdict.runs)})" if verdict.runs else ""
            reason = f"{verdict.message(waited=False)}{in_runs}"
            _record_waiting(context, record, WaitingFlow(reason, waiting_since, os.getpid()))
            context.log(
                f"Base CI gate: {reason}; waiting for the base to turn green, at most {remaining:.0f} s more "
                f"({RED_WAIT_ENV}={limit})"
            )
            seams.sleep(min(RED_WAIT_POLL_SECONDS, remaining))
            # why: a reading that waits for a GitHub quota reset may take an hour, so it gets only the time left
            with rate_limit_wait_bound(lambda: max(0.0, started + limit - seams.clock())):
                verdict = read_base_ci(context, head_checks, seams)
    finally:
        # why: a record left behind names a process that has gone on, and the slot status is no reason to end the flow
        with contextlib.suppress(OSError):
            record.path.unlink()
    waited = round(seams.clock() - started, 1)
    verdict = replace(verdict, waited_seconds=first.waited_seconds + waited, red_wait_seconds=waited)
    outcome = "proceeding" if verdict.proceed else "refusing"
    context.log(f"Base CI gate: {verdict.message()}; {outcome}")
    return verdict
