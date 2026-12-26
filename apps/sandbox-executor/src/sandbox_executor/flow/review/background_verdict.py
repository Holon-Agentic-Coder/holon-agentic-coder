from __future__ import annotations

import dataclasses
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

_PASS_EXIT_CODE = 0
_FAILED_RUN_EXIT_CODE = 1
_FULL_RATE = 1.0
_PASSED_WITH_FLAKY = "passed_with_flaky"
_ROW_PASSED = "passed"
_ROW_FAILED = "completed_failed_run"
_ROW_UNFINISHED = "never_completed"
_FAILED_RERUN = "failed_rerun"
_FAILED_RERUN_OF = "failed_rerun_of"
_FAILED_RERUN_IDS = "failed_rerun_test_ids"
_RERUN_CATEGORY = "background_rerun"
_RERUN_STARTED = "background_rerun_started"
_RERUN_PASSED = "background_rerun_passed"
_RERUN_FAILED = "background_rerun_failed"
_LINK_ROW_KEYS = ("flaky_of", _FAILED_RERUN_OF)
_UNNAMED_ID = "unnamed"


@dataclass(frozen=True)
class _CommitDecision:
    row: Mapping[str, Any]
    passed: bool
    flaky_ids: tuple[str, ...] = ()
    rerun_failed_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Facts:
    rate: Any
    failed: Any
    errored: Any
    exit_code: Any
    run_error: Any = None
    failing_ids: tuple[str, ...] | None = None
    reruns: tuple[Mapping[str, bool], ...] = ()
    required_reruns: int = 0
    rerun_failed: bool = False
    flaky_linked: bool = False


def _rate_of(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    rate = float(value)
    return None if math.isnan(rate) or rate < 0.0 or rate > _FULL_RATE else rate


def _has_rate(value: Any) -> bool:
    return _rate_of(value) is not None


def _plain_count(value: Any) -> bool:
    # why: a boolean is an int subclass, and a recorded true or false is no count.
    return type(value) is int and value >= 0


def _measured(facts: _Facts) -> bool:
    counted = _plain_count(facts.failed) and _plain_count(facts.errored) and type(facts.exit_code) is int
    return not facts.run_error and _has_rate(facts.rate) and counted


def _failures(facts: _Facts) -> int:
    return facts.failed + facts.errored


def _every_failure_named(facts: _Facts) -> bool:
    ids = facts.failing_ids
    if ids is None or len(set(ids)) != len(ids):
        return False
    # why: a failing run whose rate reports no failure contradicts itself, so its names prove nothing.
    return len(ids) == _failures(facts) > 0 and facts.rate < _FULL_RATE


def _ids_not_passed(facts: _Facts) -> tuple[str, ...]:
    ids = facts.failing_ids or ()
    return tuple(test_id for test_id in ids if any(rerun.get(test_id) is not True for rerun in facts.reruns))


def _every_rerun_passed(facts: _Facts) -> bool:
    enough = 0 < facts.required_reruns <= len(facts.reruns)
    return enough and not _ids_not_passed(facts)


def _passed(facts: _Facts) -> bool:
    if not _measured(facts) or facts.rerun_failed:
        return False
    if facts.exit_code == _PASS_EXIT_CODE:
        return facts.rate == _FULL_RATE and _failures(facts) == 0
    if facts.exit_code != _FAILED_RUN_EXIT_CODE or not _every_failure_named(facts):
        return False
    return facts.flaky_linked or _every_rerun_passed(facts)


def _completed_failure(facts: _Facts) -> bool:
    measured = _measured(facts)
    return measured and facts.exit_code == _FAILED_RUN_EXIT_CODE


def _may_rerun(facts: _Facts) -> bool:
    untried = not facts.reruns and not facts.rerun_failed and not facts.flaky_linked
    return untried and _completed_failure(facts) and _every_failure_named(facts)


def _ids_of(value: Any) -> tuple[str, ...] | None:
    if not isinstance(value, list) or not all(isinstance(test_id, str) and test_id for test_id in value):
        return None
    return tuple(value)


def _measurement_id(row: Mapping[str, Any]) -> str:
    recorded = row.get("test_measurement_id")
    return recorded if isinstance(recorded, str) else ""


def _own_facts(row: Mapping[str, Any]) -> _Facts:
    counts = (row.get("tests_failed"), row.get("tests_errored"), row.get("test_exit_code"))
    return _Facts(row.get("test_pass_rate"), *counts, failing_ids=_ids_of(row.get("test_failing_ids")))


def _flaky_link(failed_row: Mapping[str, Any], flaky_row: Mapping[str, Any]) -> bool:
    measurement_id = _measurement_id(failed_row)
    flaky_ids = _ids_of(flaky_row.get("flaky_test_ids"))
    if not measurement_id or not flaky_ids or flaky_row.get("test_outcome") != _PASSED_WITH_FLAKY:
        return False
    same_run = failed_row.get("head_sha") == flaky_row.get("head_sha") and flaky_row.get("flaky_of") == measurement_id
    return same_run and _ids_of(failed_row.get("test_failing_ids")) == flaky_ids and _passed(_own_facts(flaky_row))


def _rerun_event_passed(event: Mapping[str, Any], failed_ids: tuple[str, ...]) -> str:
    if event.get("action") != _RERUN_PASSED:
        return ""
    rerun_id = event.get("rerun_id")
    if not isinstance(rerun_id, str) or not rerun_id:
        return ""
    not_passed = event.get("rerun_not_passed_ids")
    if not_passed not in (None, []):
        return ""
    passed_ids = _ids_of(event.get("rerun_test_ids"))
    if failed_ids and (passed_ids is None or not (set(failed_ids) <= set(passed_ids))):
        return ""
    return rerun_id


def _failed_event_ids(event: Mapping[str, Any], passed_rerun_ids: set[str]) -> tuple[bool, tuple[str, ...]]:
    action = event.get("action")
    if action == _RERUN_FAILED:
        return True, _ids_of(event.get("rerun_not_passed_ids")) or _ids_of(event.get("rerun_test_ids")) or ()
    rerun_id = event.get("rerun_id")
    if action == _RERUN_STARTED and (not isinstance(rerun_id, str) or rerun_id not in passed_rerun_ids):
        return True, _ids_of(event.get("rerun_test_ids")) or ()
    return False, ()


def _event_failed_rerun_ids(
    failed_row: Mapping[str, Any], rerun_events: Iterable[Mapping[str, Any]]
) -> tuple[str, ...]:
    mid = _measurement_id(failed_row)
    head = failed_row.get("head_sha")
    matching = [e for e in rerun_events if mid and e.get("rerun_of") == mid and e.get("head_sha") == head]
    if not matching:
        return ()
    failed_ids = _ids_of(failed_row.get("test_failing_ids")) or ()
    passed_rerun_ids = {rid for event in matching if (rid := _rerun_event_passed(event, failed_ids))}
    recorded: list[str] = []
    any_failed = False
    for event in matching:
        failed, ids = _failed_event_ids(event, passed_rerun_ids)
        any_failed = any_failed or failed
        recorded.extend(ids)
    return (tuple(dict.fromkeys(recorded)) or failed_ids or (_UNNAMED_ID,)) if any_failed else ()


def _failed_rerun_ids(
    failed_row: Mapping[str, Any],
    rows: Iterable[Mapping[str, Any]],
    rerun_events: Iterable[Mapping[str, Any]] = (),
) -> tuple[str, ...]:
    measurement_id = _measurement_id(failed_row)
    linked = [row for row in rows if measurement_id and row.get(_FAILED_RERUN_OF) == measurement_id]
    row_recorded = [test_id for row in linked for test_id in _ids_of(row.get(_FAILED_RERUN_IDS)) or ()]
    event_recorded = _event_failed_rerun_ids(failed_row, rerun_events)
    if not linked and not event_recorded:
        return ()
    # why: a link without readable ids still records a failed re-run, so the failed run's own ids stand in.
    combined = tuple(dict.fromkeys((*row_recorded, *event_recorded)))
    return combined or _ids_of(failed_row.get("test_failing_ids")) or (_UNNAMED_ID,)


def _row_facts(
    row: Mapping[str, Any],
    linked: Iterable[Mapping[str, Any]] = (),
    rerun_events: Iterable[Mapping[str, Any]] = (),
) -> _Facts:
    others = tuple(linked)
    flaky_linked = any(_flaky_link(row, other) for other in others)
    rerun_failed = bool(_failed_rerun_ids(row, others, rerun_events))
    return dataclasses.replace(_own_facts(row), flaky_linked=flaky_linked, rerun_failed=rerun_failed)


def _revision_key(indexed_row: tuple[int, Mapping[str, Any]]) -> tuple[int, int]:
    idx, row = indexed_row
    raw = row.get("ledger_revision")
    rev = raw if type(raw) is int else 0
    return rev, idx


def _latest_of(rows: Iterable[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    items = list(enumerate(rows))
    return max(items, key=_revision_key)[1] if items else None


def _failed_rerun_decision(
    failed_rows: list[Mapping[str, Any]], all_rows: list[Mapping[str, Any]], events: tuple[Mapping[str, Any], ...]
) -> _CommitDecision | None:
    failed_reruns = [(row, ids) for row in failed_rows if (ids := _failed_rerun_ids(row, all_rows, events))]
    if not failed_reruns:
        return None
    latest_failed = _latest_of(row for row, _ids in failed_reruns)
    assert latest_failed is not None
    ids = next(ids for row, ids in failed_reruns if row is latest_failed)
    return _CommitDecision(latest_failed, passed=False, rerun_failed_ids=ids)


def _flaky_commit_decision(
    failed_rows: list[Mapping[str, Any]], all_rows: list[Mapping[str, Any]]
) -> _CommitDecision | None:
    latest_flaky = _latest_of(row for row in all_rows if any(_flaky_link(failed, row) for failed in failed_rows))
    if latest_flaky is None:
        return None
    return _CommitDecision(latest_flaky, passed=True, flaky_ids=_ids_of(latest_flaky.get("flaky_test_ids")) or ())


def _commit_verdict(
    rows: Iterable[Mapping[str, Any]], rerun_events: Iterable[Mapping[str, Any]] = ()
) -> _CommitDecision | None:
    all_rows = list(rows)
    events = tuple(rerun_events)
    failed_rows = [row for row in all_rows if _row_class(row) == _ROW_FAILED]
    passing_rows = [row for row in all_rows if _row_class(row) == _ROW_PASSED]
    if failed_rows:
        if (decision := _failed_rerun_decision(failed_rows, all_rows, events)) is not None:
            return decision
        unresolved = [row for row in failed_rows if not _passed(_row_facts(row, all_rows, events))]
        if unresolved:
            latest_unresolved = _latest_of(unresolved)
            assert latest_unresolved is not None
            # why: a passing row next to an unresolved failed row for the same commit never overrides the failure.
            blocked_ids = (_ids_of(latest_unresolved.get("test_failing_ids")) or (_UNNAMED_ID,)) if passing_rows else ()
            return _CommitDecision(latest_unresolved, passed=False, rerun_failed_ids=blocked_ids)
        if (flaky := _flaky_commit_decision(failed_rows, all_rows)) is not None:
            return flaky
    latest_pass = _latest_of(passing_rows)
    return _CommitDecision(latest_pass, passed=True) if latest_pass is not None else None


def _row_class(row: Mapping[str, Any]) -> str:
    facts = _own_facts(row)
    # why: a linked row is judged only together with the failed row it links to, never on its own fields.
    if any(key in row for key in _LINK_ROW_KEYS) or not _measured(facts):
        return _ROW_UNFINISHED
    if facts.exit_code == _FAILED_RUN_EXIT_CODE:
        return _ROW_FAILED
    return _ROW_PASSED if _passed(facts) else _ROW_UNFINISHED


def _result_facts(result: Any, reruns: Iterable[Mapping[str, bool]] = (), required_reruns: int = 0) -> _Facts:
    measured = result.measurement
    return _Facts(
        measured.rate,
        measured.failed,
        measured.errored,
        measured.exit_code,
        measured.run_error,
        tuple(result.failing_ids),
        tuple(reruns),
        required_reruns,
        bool(result.rerun_failed_ids),
    )


def _same_run(row: Mapping[str, Any], facts: _Facts) -> bool:
    recorded = _own_facts(row)
    if any(key in row for key in _LINK_ROW_KEYS) or not _measured(recorded):
        return False
    values = (recorded.rate, recorded.failed, recorded.errored, recorded.exit_code)
    return values == (facts.rate, facts.failed, facts.errored, facts.exit_code)


def _record_counts_match(measurement: Any, outcomes: Mapping[str, str]) -> bool:
    values = list(outcomes.values())
    rec_counts = (values.count("passed"), values.count("failed"), values.count("error"))
    return rec_counts == (measurement.passed, measurement.failed, measurement.errored)


def _record_failures_reason(measurement: Any, record: Any, recorded_failure_ids: tuple[str, ...]) -> str | None:
    rec_failing = {nodeid for nodeid, outcome in record.outcomes.items() if outcome in ("failed", "error")}
    if measurement.exit_code == _PASS_EXIT_CODE and (rec_failing or recorded_failure_ids):
        return "the runner record or output reports failures despite exit code 0"
    if measurement.exit_code == _FAILED_RUN_EXIT_CODE and (
        not rec_failing or not (set(recorded_failure_ids) <= rec_failing)
    ):
        return "the runner record failures disagree with the test output"
    return None


def _record_incomplete_reason(
    measurement: Any,
    record: Any,
    recorded_failure_ids: tuple[str, ...],
    extra_summary_disagreement: bool = False,
) -> str | None:
    if measurement.run_error:
        return None
    if record is None:
        return "the background runner record is missing or invalid"
    checks = (
        (record.tampered, "the background runner record was tampered with"),
        (extra_summary_disagreement, "the background test output has conflicting summary lines"),
        (
            not record.collected or set(record.collected) != set(record.outcomes),
            "not every collected test has an outcome in the runner record",
        ),
        (
            type(record.session_status) is not int or record.session_status != measurement.exit_code,
            "the runner record status disagrees with the process exit code",
        ),
        (
            not _record_counts_match(measurement, record.outcomes),
            "the runner record counts disagree with the test summary",
        ),
    )
    for broken, reason in checks:
        if broken:
            return reason
    return _record_failures_reason(measurement, record, recorded_failure_ids)
