from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

from sandbox_executor.redaction import redact_agent_secrets

SEVERITIES = ("critical", "important", "nit")
TRAILER_OPEN = "<!-- holon-review-trailer -->"
TRAILER_CLOSE = "<!-- /holon-review-trailer -->"
MAX_REASON_CHARS = 500


class ReviewerVerdict(StrEnum):
    APPROVED = "APPROVED"
    CHANGES_REQUESTED = "CHANGES_REQUESTED"


class ReviewerStatus(StrEnum):
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class ConsensusVerdict(StrEnum):
    APPROVED = "APPROVED"
    CHANGES_REQUESTED = "CHANGES_REQUESTED"
    PENDING_CI = "PENDING_CI"
    FAILED = "FAILED"


class TrailerError(ValueError):
    pass


@dataclass(frozen=True)
class ReviewFinding:
    severity: str
    path: str
    line: int | None
    summary: str


@dataclass(frozen=True)
class ReviewCounts:
    critical: int = 0
    important: int = 0
    nit: int = 0

    @property
    def total(self) -> int:
        return self.critical + self.important + self.nit


@dataclass(frozen=True)
class ParsedTrailer:
    verdict: ReviewerVerdict
    counts: ReviewCounts
    findings: tuple[ReviewFinding, ...] = ()


@dataclass(frozen=True)
class ReviewerResult:
    index: int
    agent: str
    model: str
    status: ReviewerStatus
    verdict: ReviewerVerdict | None
    counts: ReviewCounts
    findings: tuple[ReviewFinding, ...]
    # why: the report file is removed once the ensemble moves on, so report_text keeps the report in memory.
    report_path: str
    report_text: str | None = None
    failure_reason: str | None = None
    retry_after_seconds: float | None = None
    elapsed_seconds: float | None = None
    guard_flags: tuple[str, ...] = ()
    # why: copy_seconds is copy telemetry present only in isolated runs, not part of review-outcome identity.
    copy_seconds: float | None = field(default=None, compare=False)
    # why: diff_paths is pass metadata used by the stall guard, not part of review-outcome identity.
    diff_paths: int | None = field(default=None, compare=False)

    @property
    def reason(self) -> str | None:
        return self.failure_reason

    @classmethod
    def completed(  # noqa: PLR0913
        cls, index: int, agent: str, model: str, report_path: str, report_text: str, parsed: ParsedTrailer
    ) -> ReviewerResult:
        return cls(
            index,
            agent,
            model,
            ReviewerStatus.COMPLETED,
            parsed.verdict,
            parsed.counts,
            parsed.findings,
            report_path,
            report_text,
        )

    @classmethod
    def failed(cls, index: int, agent: str, model: str, report_path: str, reason: str) -> ReviewerResult:
        return cls(
            index,
            agent,
            model,
            ReviewerStatus.FAILED,
            None,
            ReviewCounts(),
            (),
            report_path,
            failure_reason=_bounded_reason(reason),
        )


def _bounded_reason(reason: str) -> str:
    text = redact_agent_secrets(reason) or "unknown failure"
    return text if len(text) <= MAX_REASON_CHARS else text[: MAX_REASON_CHARS - 3] + "..."
