from __future__ import annotations

import re
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sandbox_executor.provider_limits import strip_quoted_spans
from sandbox_executor.review_failure import ACCOUNT_WIDE_MARKER, FailureCause, classify_failure, describe

if TYPE_CHECKING:
    from sandbox_executor.turns import TurnResult

PAYLOAD_KEY = "quota_park"
PARKED_QUOTA = "parked_quota"
PLAN_STAGE = "plan"
EXECUTE_STAGE = "execute"
REVIEW_STAGE = "review"
CALIBRATE_STAGE = "calibrate"
# why: the rendered reset drops the seconds, so the margin keeps the resume time after the real reset
RESUME_MARGIN = timedelta(seconds=60)
RECORD_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
RENDERED_RESET_FORMAT = "%Y-%m-%dT%H:%MZ"
# why: the engine renders a limit stop behind its own exit sentence; the same parenthesis elsewhere is a mention.
_RENDERED_QUOTA_CAUSE = re.compile(
    r"\b(?:exited with|exit) code -?\d+ "
    r"\(quota(?: \((?:resets (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}Z)|unknown timezone: ([^)]+))\))?[):]"
)
_RECORDED_UNKNOWN_ZONE = re.compile(r"quota \(unknown timezone: (.+)\)")


@dataclass(frozen=True)
class QuotaStop:
    reset_at: datetime | None = None
    account_wide: bool = False
    unknown_zone: str | None = None


@dataclass(frozen=True)
class ExhaustedRunner:
    agent: str
    model: str


def rendered_quota_cause(turn: TurnResult, now: datetime) -> str | None:
    failure = classify_failure(turn, now)
    return describe(failure) if failure.cause is FailureCause.QUOTA else None


def read_quota_stop(engine_text: object) -> QuotaStop | None:
    if not isinstance(engine_text, str) or not engine_text:
        return None
    unquoted = strip_quoted_spans(engine_text)
    match = _RENDERED_QUOTA_CAUSE.search(unquoted)
    if match is None:
        return None
    cause_tail = unquoted[match.end() - 1 :]
    return QuotaStop(
        _parsed_reset(match.group(1)),
        cause_tail.startswith(f": {ACCOUNT_WIDE_MARKER}"),
        match.group(2),
    )


def recorded_unknown_zone(cooldown_text: str) -> str | None:
    match = _RECORDED_UNKNOWN_ZONE.fullmatch(cooldown_text)
    return match.group(1) if match is not None else None


def _parsed_reset(stamp: str | None) -> datetime | None:
    if stamp is None:
        return None
    try:
        return datetime.strptime(stamp, RENDERED_RESET_FORMAT).replace(tzinfo=UTC)
    except ValueError:
        return None


def _record_time(moment: datetime | None) -> str | None:
    return moment.strftime(RECORD_TIME_FORMAT) if moment is not None else None


def build_record(stage: str, runner: ExhaustedRunner, stop: QuotaStop, recorded_at: str) -> dict[str, Any]:
    resume_after = stop.reset_at + RESUME_MARGIN if stop.reset_at is not None else None
    record: dict[str, Any] = {
        "status": PARKED_QUOTA,
        "stage": stage,
        "exhausted_agent": runner.agent,
        "exhausted_model": runner.model,
        "reset_at": _record_time(stop.reset_at),
        "resume_after": _record_time(resume_after),
        "recorded_at": recorded_at,
    }
    if stop.unknown_zone is not None:
        record["unknown_zone"] = stop.unknown_zone
    return record


def park_execution(
    payload: MutableMapping[str, Any],
    summary_row: Mapping[str, Any] | None,
    fallback: ExhaustedRunner,
    recorded_at: str,
    log: Callable[[str], None],
) -> None:
    if summary_row is None:
        return
    stop = read_quota_stop(summary_row.get("summary"))
    if stop is None:
        return
    runner = ExhaustedRunner(
        str(summary_row.get("agent") or fallback.agent), str(summary_row.get("model") or fallback.model)
    )
    attach_record(payload, build_record(EXECUTE_STAGE, runner, stop, recorded_at), log)


def park_plan(
    payload: MutableMapping[str, Any],
    runner: ExhaustedRunner,
    stop: QuotaStop,
    recorded_at: str,
    log: Callable[[str], None],
) -> None:
    attach_record(payload, build_record(PLAN_STAGE, runner, stop, recorded_at), log)


def review_quota_stop(reviewers: Sequence[Mapping[str, Any]]) -> tuple[Mapping[str, Any], QuotaStop] | None:
    quota_failed = [
        (reviewer, stop) for reviewer in reviewers if (stop := read_quota_stop(reviewer.get("failure_reason")))
    ]
    return _latest_reset(quota_failed) if quota_failed else None


def park_review(
    payload: MutableMapping[str, Any],
    reviewers: Sequence[Mapping[str, Any]],
    recorded_at: str,
    log: Callable[[str], None],
) -> None:
    found = review_quota_stop(reviewers)
    if found is None:
        return
    reviewer, stop = found
    runner = ExhaustedRunner(str(reviewer.get("agent") or ""), str(reviewer.get("model") or ""))
    attach_record(payload, build_record(REVIEW_STAGE, runner, stop, recorded_at), log)


def _latest_reset(
    quota_failed: list[tuple[Mapping[str, Any], QuotaStop]],
) -> tuple[Mapping[str, Any], QuotaStop]:
    named = [entry for entry in quota_failed if entry[1].reset_at is not None]
    if not named:
        return quota_failed[0]
    return max(named, key=lambda entry: entry[1].reset_at or datetime.min.replace(tzinfo=UTC))


def resume_wording(resume_after: str | None, unknown_zone: str | None) -> str:
    if resume_after:
        return f"resume after {resume_after}"
    if unknown_zone:
        return f"unknown timezone '{unknown_zone}' (no reset time could be read)"
    return "no reset time was named"


def parked_line(record: Mapping[str, Any]) -> str:
    resume = resume_wording(record["resume_after"], record.get("unknown_zone"))
    return (
        f"Stage {record['stage']} {PARKED_QUOTA}: {record['exhausted_agent']} / {record['exhausted_model']} "
        f"is out of quota; {resume}."
    )


def attach_record(payload: MutableMapping[str, Any], record: dict[str, Any], log: Callable[[str], None]) -> None:
    payload[PAYLOAD_KEY] = record
    log(parked_line(record))
