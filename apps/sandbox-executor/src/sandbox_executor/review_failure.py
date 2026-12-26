from __future__ import annotations

import enum
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sandbox_executor.claude_json_output import decode_claude_json_output
from sandbox_executor.preflight import PreflightStatus
from sandbox_executor.preflight_output import matching_statuses
from sandbox_executor.provider_limits import JUDGED_TAIL_LINES, limit_stop_of_turn
from sandbox_executor.provider_limits import parse_reset_time as parse_reset_time
from sandbox_executor.redaction import redact_agent_secrets

if TYPE_CHECKING:
    from sandbox_executor.turns import TurnResult

EXCERPT_CHARS = 600
EXCERPT_LINES = 8
_SCAN_CHARS = 4000
_STDOUT_TAIL_LINES = 20
DEFAULT_WAIT_CEILING_SECONDS = 900.0
WAIT_CEILING_ENV_VAR = "HOLON_REVIEW_QUOTA_WAIT_SECONDS"
_WAIT_MARGIN_SECONDS = 5.0
_REDACTED_PLACEHOLDER = "[REDACTED]"
_UTC_RESET_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%MZ"
_ANTHROPIC_TOKEN_RE = re.compile(r"sk-ant-[A-Za-z0-9_\-]*")
_AUTH_STATUSES = {PreflightStatus.NOT_LOGGED_IN, PreflightStatus.EXPIRED_KEY}
ACCOUNT_WIDE_MARKER = "account-wide"
# why: a decoded turn ends its error text with the runner's error result: the result text, which is then the reply
# why: as well, or a bare subtype such as error_max_turns, which states no message and must not hide the line above.
_BARE_SUBTYPE_LINE_RE = re.compile(r"(?:^|\n)error_[a-z_]+\s*\Z")


class FailureCause(enum.StrEnum):
    AUTHENTICATION = "authentication"
    QUOTA = "quota"
    TIMEOUT = "timeout"
    OTHER = "other"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ReviewerFailure:
    cause: FailureCause
    excerpt: str = ""
    reset_at: datetime | None = None
    wait_seconds: float | None = None
    account_wide: bool = False
    unknown_zone: str | None = None


def redacted_excerpt(stderr: str, stdout: str, limit: int = EXCERPT_CHARS) -> str:
    stdout_tail = (stdout or "").splitlines()[-_STDOUT_TAIL_LINES:]
    combined_output = "\n".join([(stderr or "").strip(), *stdout_tail]).strip()[-_SCAN_CHARS:]
    redacted_output = redact_agent_secrets(_ANTHROPIC_TOKEN_RE.sub(_REDACTED_PLACEHOLDER, combined_output)) or ""
    excerpt_lines = redacted_output.splitlines()[-EXCERPT_LINES:]
    return "\n".join(excerpt_lines)[-limit:]


def _runner_error_and_error_text(result: TurnResult) -> tuple[str | None, str]:
    decoded = decode_claude_json_output(result.stdout)
    if decoded is not None:
        return decoded.stated_error, result.stderr
    error_text = _BARE_SUBTYPE_LINE_RE.sub("", result.stderr or "")
    reply = (result.stdout or "").strip()
    return (reply if reply and error_text.rstrip().endswith(reply) else None), error_text


def classify_failure(result: TurnResult, now: datetime) -> ReviewerFailure:
    excerpt = redacted_excerpt(result.stderr, result.stdout)
    if result.breach is not None:
        return ReviewerFailure(FailureCause.TIMEOUT, excerpt)
    if not excerpt:
        return ReviewerFailure(FailureCause.UNKNOWN)
    # why: a sign-in failure in the error text outranks a limit named beside it, as in the calibration retry; a reply
    # why: that only mentions a sign-in must not hide a limit stop, so the whole excerpt is asked after the limit.
    last_error_lines = "\n".join((result.stderr or "").strip().splitlines()[-JUDGED_TAIL_LINES:])
    if matching_statuses(last_error_lines) & _AUTH_STATUSES:
        return ReviewerFailure(FailureCause.AUTHENTICATION, excerpt)
    runner_error, error_text = _runner_error_and_error_text(result)
    limit_stop = limit_stop_of_turn(result.returncode, error_text, result.stdout, now, runner_error=runner_error)
    if limit_stop is not None:
        reset_at = limit_stop.reset_at
        wait_seconds = (reset_at - now).total_seconds() if reset_at else None
        return ReviewerFailure(
            FailureCause.QUOTA,
            excerpt,
            reset_at,
            wait_seconds,
            limit_stop.account_wide,
            limit_stop.unknown_zone,
        )
    if matching_statuses(excerpt) & _AUTH_STATUSES:
        return ReviewerFailure(FailureCause.AUTHENTICATION, excerpt)
    return ReviewerFailure(FailureCause.OTHER, excerpt)


def describe(failure: ReviewerFailure) -> str:
    if failure.cause is not FailureCause.QUOTA:
        return str(failure.cause)
    quota = str(failure.cause)
    if failure.reset_at is not None:
        reset_timestamp = failure.reset_at.astimezone(UTC).strftime(_UTC_RESET_TIMESTAMP_FORMAT)
        quota = f"{quota} (resets {reset_timestamp})"
    elif failure.unknown_zone is not None:
        quota = f"{quota} (unknown timezone: {failure.unknown_zone})"
    return f"{quota}: {ACCOUNT_WIDE_MARKER}" if failure.account_wide else quota


def quota_wait_seconds(failure: ReviewerFailure, ceiling: float) -> float | None:
    if failure.cause is not FailureCause.QUOTA or failure.wait_seconds is None:
        return None
    wait_with_margin = failure.wait_seconds + _WAIT_MARGIN_SECONDS
    return wait_with_margin if wait_with_margin <= ceiling else None


def wait_ceiling(env: Mapping[str, str]) -> float:
    try:
        raw_ceiling = float(env.get(WAIT_CEILING_ENV_VAR, ""))
    except ValueError:
        return DEFAULT_WAIT_CEILING_SECONDS
    return max(0.0, raw_ceiling)


def missing_report_reason(turn: TurnResult) -> str:
    failure = classify_failure(turn, datetime.now(UTC))
    if turn.returncode != 0:
        detail = f"{describe(failure)}: {failure.excerpt}" if failure.excerpt else describe(failure)
        return f"the reviewer exited with code {turn.returncode} ({detail})"
    if failure.excerpt:
        return f"the reviewer wrote no report (output: {failure.excerpt})"
    return "the reviewer wrote no report"


def log_failed_turn(logger: logging.Logger, turn: TurnResult) -> None:
    failure = classify_failure(turn, datetime.now(UTC))
    logger.warning("Reviewer agent command failed with code %d (stop reason: %s).", turn.returncode, describe(failure))
    if failure.excerpt:
        logger.warning("Runner output (redacted): %s", failure.excerpt)


def retry_wait(turn: TurnResult, env: Mapping[str, str]) -> float | None:
    if turn.returncode == 0:
        return None
    return quota_wait_seconds(classify_failure(turn, datetime.now(UTC)), wait_ceiling(env))


class OnceSleeper:
    def __init__(self, sleep: Callable[[float], None]) -> None:
        self._sleep = sleep
        self.used = False

    def try_wait(self, seconds: float) -> bool:
        if self.used:
            return False
        self.used = True
        self._sleep(seconds)
        return True
