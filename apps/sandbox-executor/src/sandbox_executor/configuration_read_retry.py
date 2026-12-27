from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Callable

from sandbox_executor.bounded_retry import BoundedRetry, FailedAttempt

CONFIGURATION_READ_ERROR = "unknown error occurred while reading the configuration files"


# why: the host replaces the shared configuration file while a container reads it, and git fails until it is back
class ConfigurationUnreadableError(RuntimeError):
    pass


def _refuse_unread_configuration(
    run_once: Callable[[], subprocess.CompletedProcess[str]],
) -> subprocess.CompletedProcess[str]:
    try:
        result = run_once()
    except RuntimeError as error:
        if CONFIGURATION_READ_ERROR in str(error):
            raise ConfigurationUnreadableError(str(error)) from error
        raise
    detail = result.stderr if isinstance(result.stderr, str) else ""
    if result.returncode != 0 and CONFIGURATION_READ_ERROR in detail:
        raise ConfigurationUnreadableError(detail.strip())
    return result


def run_with_configuration_retry(
    run_once: Callable[[], subprocess.CompletedProcess[str]],
) -> subprocess.CompletedProcess[str]:
    def report_failed_read(error: Exception, failure: FailedAttempt) -> None:
        if failure.next_wait is None:
            raise ConfigurationUnreadableError(
                f"{error} ({failure.number} attempts, waited {failure.waited:g}s between them)"
            ) from error
        print(f"git failed on attempt {failure.number} ({error}); next try in {failure.next_wait:g}s.", file=sys.stderr)

    retry = BoundedRetry((ConfigurationUnreadableError,), on_failure=report_failed_read, sleep=time.sleep)
    return retry.run(lambda _attempt: _refuse_unread_configuration(run_once))
