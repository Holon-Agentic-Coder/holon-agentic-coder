from __future__ import annotations

CONCURRENT_ISOLATION_PREFIX = "isolation from concurrent reviewers could not be guaranteed"
EARLIER_REVIEWERS_ISOLATION_PREFIX = "isolation from earlier reviewers could not be guaranteed"
EARLIER_RUN_ISOLATION_PREFIX = "isolation from an earlier run could not be guaranteed"

ISOLATION_FAILURE_PREFIXES = (
    CONCURRENT_ISOLATION_PREFIX,
    EARLIER_REVIEWERS_ISOLATION_PREFIX,
    EARLIER_RUN_ISOLATION_PREFIX,
)


def isolation_failure_reason(prefix: str, detail: object) -> str:
    return f"{prefix}: {detail}"


def is_isolation_failure_reason(reason: str) -> bool:
    prefix, sep, _detail = reason.partition(": ")
    return bool(sep) and prefix in ISOLATION_FAILURE_PREFIXES
