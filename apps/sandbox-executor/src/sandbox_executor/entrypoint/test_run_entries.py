from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.entrypoint.targeted_test_mode import TEST_MODE_TARGETED
from sandbox_executor.entrypoint.test_failure_classify import Diagnosis, RerunResult
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.resolver_result import TEST_RUN_ENTRY_SOURCES, TEST_RUNS_KEY

_SECONDS_DECIMALS = 3


def run_entry(source: str, mode: str, seconds: float) -> dict[str, Any]:
    if source not in TEST_RUN_ENTRY_SOURCES:
        raise ValueError(f"unknown test run source: {source}")
    return {"source": source, "test_mode": mode, "test_seconds": round(seconds, _SECONDS_DECIMALS)}


def rerun_entry(source: str, rerun: RerunResult | None) -> dict[str, Any] | None:
    # why: a re-run without seconds was never attempted, so it started no process.
    if rerun is None or rerun.seconds is None:
        return None
    return run_entry(source, TEST_MODE_TARGETED, rerun.seconds)


def diagnosis_entries(diagnosis: Diagnosis | None) -> list[dict[str, Any]]:
    if diagnosis is None:
        return []
    reruns = (
        ("rerun_same_env", diagnosis.same_env),
        ("rerun_scrubbed_env", diagnosis.scrubbed),
        ("rerun_base_snapshot", diagnosis.base),
    )
    return [entry for source, rerun in reruns if (entry := rerun_entry(source, rerun)) is not None]


def _clean_failure_names(names: Sequence[str]) -> list[str]:
    return sorted({name.strip() for name in names if isinstance(name, str) and name.strip()})


def with_failure_verdict(
    entries: Sequence[Mapping[str, Any]],
    *,
    cleared: Sequence[str] = (),
    refused: Sequence[str] = (),
) -> tuple[dict[str, Any], ...]:
    cleared_list = _clean_failure_names(cleared)
    refused_list = _clean_failure_names(refused)
    copied = [dict(entry) for entry in entries]
    if not cleared_list and not refused_list:
        return tuple(copied)
    if not copied:
        copied.append(run_entry("rerun_same_env", TEST_MODE_TARGETED, 0.0))
    target = copied[-1]
    if cleared_list:
        target["cleared_failures"] = cleared_list
    if refused_list:
        target["refused_failures"] = refused_list
    return tuple(copied)


def mode_and_seconds(measurement: TestMeasurement) -> str:
    seconds = "not measured" if measurement.seconds is None else f"{measurement.seconds:.{_SECONDS_DECIMALS}f}"
    return f"test_mode={measurement.mode}; test_seconds={seconds}"


def run_entry_line(entry: Mapping[str, Any]) -> str:
    return (
        f"Test run: source {entry['source']}, test_mode={entry['test_mode']},"
        f" test_seconds={entry['test_seconds']:.{_SECONDS_DECIMALS}f}"
    )


def printed_test_runs(entries: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    for entry in entries:
        print(run_entry_line(entry))
    # why: a step without a secondary process keeps the historical key list of its summary row.
    return {TEST_RUNS_KEY: [dict(entry) for entry in entries]} if entries else {}


def drained(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    taken = list(entries)
    entries.clear()
    return taken


# why: the resolver container runs one pass per process and the review loop driver returns no value from its
# why: verification step, so the payload builder drains what the verification collected.
RESOLVER_PRE_PUSH_RUNS: list[dict[str, Any]] = []
