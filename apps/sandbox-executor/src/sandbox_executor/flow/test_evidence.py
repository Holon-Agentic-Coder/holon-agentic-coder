from __future__ import annotations

import math
from typing import Any

TEST_MEASUREMENT_KEYS = (
    "test_pass_rate",
    "tests_passed",
    "tests_failed",
    "tests_errored",
    "test_exit_code",
    "test_run_error",
    "test_source",
    "test_failure_classification",
    "test_pre_existing_failures",
    "test_mode",
    "test_seconds",
    "test_failed_names",
)
# why: the host keeps its own literals, so reading a recorded row needs no import from the container entrypoints.
_TEST_MODES = ("targeted", "full")


def recorded_test_pass_rate(value: Any) -> float | None:
    # why: None means not measured and is never a pass, so an invalid rate is reported as unmeasured
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    rate = float(value)
    if math.isnan(rate) or rate < 0.0 or rate > 1.0:
        return None
    return rate


def _int(value: Any, minimum: int | None = None) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or (minimum is not None and value < minimum):
        return None
    return value


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        return []
    return list(value)


def _recorded_test_mode(value: Any) -> str | None:
    return value if isinstance(value, str) and value in _TEST_MODES else None


def _recorded_test_seconds(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or math.isnan(value) or value < 0:
        return None
    return float(value)


def _recorded_failed_names(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    names, omitted = value.get("names"), _int(value.get("omitted"), 0)
    if omitted is None or not isinstance(names, list) or not all(isinstance(name, str) and name for name in names):
        return None
    return {"names": list(names), "omitted": omitted, **({} if names else {"no_test_name_found": True})}


def _recorded_test_fields(summary_row: dict[str, Any]) -> dict[str, Any]:
    error, source = summary_row.get("test_run_error"), summary_row.get("test_source")
    classification = summary_row.get("test_failure_classification")
    fields = {
        "test_pass_rate": recorded_test_pass_rate(summary_row.get("test_pass_rate")),
        "tests_passed": _int(summary_row.get("tests_passed"), 0),
        "tests_failed": _int(summary_row.get("tests_failed"), 0),
        "tests_errored": _int(summary_row.get("tests_errored"), 0),
        "test_exit_code": _int(summary_row.get("test_exit_code")),
        "test_run_error": error if isinstance(error, str) and error else None,
        "test_source": source if isinstance(source, str) else None,
        "test_failure_classification": classification if isinstance(classification, str) and classification else None,
        "test_pre_existing_failures": _string_list(summary_row.get("test_pre_existing_failures")),
        "test_mode": _recorded_test_mode(summary_row.get("test_mode")),
        "test_seconds": _recorded_test_seconds(summary_row.get("test_seconds")),
    }
    # why: a row written before the field existed yields the fields it always did.
    if (failed_names := _recorded_failed_names(summary_row.get("test_failed_names"))) is not None:
        fields["test_failed_names"] = failed_names
    return fields


def _effective_exit_code(payload: dict[str, Any]) -> int:
    exit_code = int(payload.get("exit_code", 0) or 0)
    test_exit_code = payload.get("test_exit_code")
    # why: a run that could not execute (test_run_error) is unmeasured, not failed
    if exit_code == 0 and isinstance(test_exit_code, int) and not payload.get("test_run_error"):
        return test_exit_code
    return exit_code


def _test_results_package(payload: dict[str, Any], pass_rate: float | None, exit_code: int) -> dict[str, Any]:
    recorded = {
        "mode": _recorded_test_mode(payload.get("test_mode")),
        "seconds": _recorded_test_seconds(payload.get("test_seconds")),
        "failed_names": _recorded_failed_names(payload.get("test_failed_names")),
    }
    return {
        "exit_code": exit_code,
        "pass_rate": pass_rate,
        "measured": pass_rate is not None,
        "passed": False if exit_code != 0 else (None if pass_rate is None else pass_rate == 1.0),
        "source": payload.get("test_source"),
        "passed_count": payload.get("tests_passed"),
        "failed_count": payload.get("tests_failed"),
        "errored_count": payload.get("tests_errored"),
        "run_error": payload.get("test_run_error"),
        "failure_classification": payload.get("test_failure_classification"),
        "pre_existing_failures": _string_list(payload.get("test_pre_existing_failures")),
        # why: a row written before these fields existed yields the package it always did.
        **{key: value for key, value in recorded.items() if value is not None},
    }
