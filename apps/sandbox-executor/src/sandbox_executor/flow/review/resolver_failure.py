from __future__ import annotations

from sandbox_executor.flow.review.resolver_normalize import ResolverOutcome
from sandbox_executor.redaction import redact_agent_secrets


def _container_dispatch_failure_outcome(head_sha: str, exc: BaseException) -> ResolverOutcome:
    return ResolverOutcome(
        head_sha=head_sha,
        pushed=False,
        lint_passed=False,
        tests_passed=False,
        error=f"Resolver container dispatch failed: {redact_agent_secrets(str(exc))}",
    )


def _resolver_run_failure_outcome(head_sha: str, exc: BaseException) -> ResolverOutcome:
    return ResolverOutcome(head_sha=head_sha, pushed=False, error=f"Resolver failed: {redact_agent_secrets(str(exc))}")
