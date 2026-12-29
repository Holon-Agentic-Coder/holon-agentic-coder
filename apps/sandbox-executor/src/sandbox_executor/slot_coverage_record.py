from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sandbox_executor.orchestration.issue_coverage import FULL_SUITE_DECLARED_DEFERRED

_COVERAGE_PREFIX_LENGTH = 80


def coverage_record(criteria: Sequence[str]) -> dict[str, Any]:
    covered: dict[str, Any] = {key: text for text in criteria for key in (text, text[:_COVERAGE_PREFIX_LENGTH])}
    return {**covered, "excluded": {}, "full_suite": FULL_SUITE_DECLARED_DEFERRED}
