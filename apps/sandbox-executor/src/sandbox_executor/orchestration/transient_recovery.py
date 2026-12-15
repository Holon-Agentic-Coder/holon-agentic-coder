from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

RETRY_FROM_STAGE = "review"

_PERMANENT_FAILURE = re.compile(
    r"FAILED\s+\S+::|AssertionError|\b\d+ failed\b|Traceback \(most recent call last\)|ERRORS? during collection",
    re.IGNORECASE,
)

_TRANSIENT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "actions_cache_not_found",
        re.compile(r"(?i)(cache|artifact)[^\n]{0,80}(not\s*found|not_found)|failed to (restore|save)[^\n]{0,40}cache"),
    ),
    (
        "runner_capacity_cancel",
        re.compile(r"(?i)(pre-step|runner|job)[^\n]{0,80}(capacity|unavailable|no runners)|cancel[^\n]{0,60}capacity"),
    ),
    (
        "package_fetch_failure",
        re.compile(
            r"(?i)(apt-get|apt|pip|npm)[^\n]{0,120}"
            r"(403 forbidden|could not resolve host|failed to fetch|temporary failure|unable to connect|429)"
        ),
    ),
    (
        "llm_connection_error",
        re.compile(r"(?i)(llm|api|anthropic|openai|model)[^\n]{0,120}(connection error|connection reset|timed? ?out)"),
    ),
    (
        "network_blip",
        re.compile(
            r"(?i)could not resolve host|temporary failure in name resolution|connection reset by peer|"
            r"network is unreachable|connection timed out"
        ),
    ),
)


@dataclass(frozen=True)
class TransientMatch:
    kind: str
    evidence: str

    def to_dict(self) -> dict[str, str]:
        return {"kind": self.kind, "evidence": self.evidence}


@dataclass(frozen=True)
class RecoveryDecision:
    action: str
    transient: bool
    attempt_made: bool
    attempts_used: int
    retry_cap: int
    run_id: str | None
    failure_kind: str | None
    rerun_command: str | None = None
    retry_from_stage: str = RETRY_FROM_STAGE

    def to_dict(self) -> dict[str, object]:
        return {
            "action": self.action,
            "transient": self.transient,
            "attempt_made": self.attempt_made,
            "attempts_used": self.attempts_used,
            "retry_cap": self.retry_cap,
            "run_id": self.run_id,
            "failure_kind": self.failure_kind,
            "rerun_command": self.rerun_command,
            "retry_from_stage": self.retry_from_stage,
        }


def classify_transient_failure(output_text: str) -> TransientMatch | None:
    if not output_text or _PERMANENT_FAILURE.search(output_text):
        return None
    for kind, pattern in _TRANSIENT_PATTERNS:
        match = pattern.search(output_text)
        if match is not None:
            return TransientMatch(kind=kind, evidence=match.group(0).strip()[:200])
    return None


def _rerun_command_for(run_id: str | None) -> str:
    return f"gh run rerun --failed {run_id}" if run_id else "gh run rerun --failed"


def recover_transient_failure(
    output_text: str,
    *,
    attempts_used: int,
    retry_cap: int = 2,
    run_id: str | None = None,
    rerun_fn: Callable[[str | None], object] | None = None,
) -> RecoveryDecision:
    match = classify_transient_failure(output_text)
    if match is None:
        return RecoveryDecision(
            action="not_transient",
            transient=False,
            attempt_made=False,
            attempts_used=attempts_used,
            retry_cap=retry_cap,
            run_id=run_id,
            failure_kind=None,
        )
    if attempts_used >= retry_cap:
        return RecoveryDecision(
            action="retry_cap_reached",
            transient=True,
            attempt_made=False,
            attempts_used=attempts_used,
            retry_cap=retry_cap,
            run_id=run_id,
            failure_kind=match.kind,
            rerun_command=_rerun_command_for(run_id),
        )
    if rerun_fn is not None:
        rerun_fn(run_id)
    return RecoveryDecision(
        action="retry",
        transient=True,
        attempt_made=rerun_fn is not None,
        attempts_used=attempts_used,
        retry_cap=retry_cap,
        run_id=run_id,
        failure_kind=match.kind,
        rerun_command=_rerun_command_for(run_id),
    )
