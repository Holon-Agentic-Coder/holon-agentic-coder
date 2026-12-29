from __future__ import annotations

import logging
from typing import Any

from sandbox_executor.flow.review.resolver_normalize import ResolverOutcome
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.review_pr_open import raised_pr_result

logger = logging.getLogger(__name__)


def _logged_resolver_dispatch_failure(head_sha: str, exc: BaseException) -> ResolverOutcome:
    logger.warning("%s failed (%s)", "resolver container dispatch", type(exc).__name__)
    return ResolverOutcome(
        head_sha=head_sha,
        pushed=False,
        lint_passed=False,
        tests_passed=False,
        error=f"Resolver container dispatch failed: {redact_agent_secrets(str(exc))}",
    )


def _logged_resolver_run_failure(head_sha: str, exc: BaseException) -> ResolverOutcome:
    logger.warning("%s failed (%s)", "resolver run", type(exc).__name__)
    return ResolverOutcome(head_sha=head_sha, pushed=False, error=f"Resolver failed: {redact_agent_secrets(str(exc))}")


def _logged_pr_creation_failure(exc: BaseException) -> dict[str, Any]:
    logger.warning("%s failed (%s)", "pull request creation", type(exc).__name__)
    return raised_pr_result(exc)
