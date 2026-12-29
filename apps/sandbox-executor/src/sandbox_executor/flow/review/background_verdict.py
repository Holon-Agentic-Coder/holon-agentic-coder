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
_SUITE_STARTED = "background_suite_started"
_RERUN_STARTED = "background_rerun_started"
_RERUN_PASSED = "background_rerun_passed"
_RERUN_FAILED = "background_rerun_failed"
_STATE_STARTED = "started"
_STATE_RERUN_INTERRUPTED = "rerun_interrupted"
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


def _every_failure_named(facts: _Facts) -> bool:
    ids = facts.failing_ids
    if ids is None or len(set(ids)) != len(ids):
        return False
    # why: a failing run whose rate reports no failure contradicts itself, so its names prove nothing.
    return len(ids) == facts.failed + facts.errored > 0 and facts.rate < _FULL_RATE


def _ids_not_passed(facts: _Facts) -> tuple[str, ...]:
    ids = facts.failing_ids or ()
    return tuple(test_id for test_id in ids if any(rerun.get(test_id) is not True for rerun in facts.reruns))


def _passed(facts: _Facts) -> bool:
    if not _measured(facts) or facts.rerun_failed:
        return False
    if facts.exit_code == _PASS_EXIT_CODE:
        return facts.rate == _FULL_RATE and facts.failed + facts.errored == 0
    if facts.exit_code != _FAILED_RUN_EXIT_CODE or not _every_failure_named(facts):
        return False
    return facts.flaky_linked or (0 < facts.required_reruns <= len(facts.reruns) and not _ids_not_passed(facts))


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
    return _Facts(row.get("test_pass_rate"), *counts, row.get("test_run_error"), _ids_of(row.get("test_failing_ids")))


def _flaky_link(failed_row: Mapping[str, Any], flaky_row: Mapping[str, Any]) -> bool:
    mid, flaky_ids = _measurement_id(failed_row), _ids_of(flaky_row.get("flaky_test_ids"))
    if not mid or not flaky_ids or flaky_row.get("test_outcome") != _PASSED_WITH_FLAKY:
        return False
    same_run = failed_row.get("head_sha") == flaky_row.get("head_sha") and flaky_row.get("flaky_of") == mid
    return same_run and _ids_of(failed_row.get("test_failing_ids")) == flaky_ids and _passed(_own_facts(flaky_row))


def _rerun_event_passed(event: Mapping[str, Any], failed_ids: tuple[str, ...]) -> str:
    rerun_id = event.get("rerun_id")
    if event.get("action") != _RERUN_PASSED or not isinstance(rerun_id, str) or not rerun_id:
        return ""
    if event.get("rerun_not_passed_ids") not in (None, []):
        return ""
    passed_ids = _ids_of(event.get("rerun_test_ids"))
    return "" if failed_ids and (passed_ids is None or not (set(failed_ids) <= set(passed_ids))) else rerun_id


def _failed_event_ids(event: Mapping[str, Any], passed_ids: set[str]) -> tuple[bool, tuple[str, ...]]:
    action, rerun_id = event.get("action"), event.get("rerun_id")
    if action == _RERUN_FAILED:
        return True, _ids_of(event.get("rerun_not_passed_ids")) or _ids_of(event.get("rerun_test_ids")) or ()
    if action == _RERUN_STARTED and (not isinstance(rerun_id, str) or rerun_id not in passed_ids):
        return True, _ids_of(event.get("rerun_test_ids")) or ()
    return False, ()


def _matching_rerun_events(
    failed_row: Mapping[str, Any], rerun_events: Iterable[Mapping[str, Any]]
) -> list[Mapping[str, Any]]:
    mid, head = _measurement_id(failed_row), failed_row.get("head_sha")
    return [e for e in rerun_events if mid and e.get("rerun_of") == mid and e.get("head_sha") == head]


def _event_failed_rerun_ids(
    failed_row: Mapping[str, Any], rerun_events: Iterable[Mapping[str, Any]]
) -> tuple[str, ...]:
    matching = _matching_rerun_events(failed_row, rerun_events)
    if not matching:
        return ()
    failed_ids = _ids_of(failed_row.get("test_failing_ids")) or ()
    passed_ids = {rid for event in matching if (rid := _rerun_event_passed(event, failed_ids))}
    recorded: list[str] = []
    any_failed = False
    for event in matching:
        failed, ids = _failed_event_ids(event, passed_ids)
        any_failed = any_failed or failed
        recorded.extend(ids)
    return (tuple(dict.fromkeys(recorded)) or failed_ids or (_UNNAMED_ID,)) if any_failed else ()


def _failed_rerun_ids(
    failed_row: Mapping[str, Any], rows: Iterable[Mapping[str, Any]], rerun_events: Iterable[Mapping[str, Any]] = ()
) -> tuple[str, ...]:
    mid = _measurement_id(failed_row)
    linked = [row for row in rows if mid and row.get(_FAILED_RERUN_OF) == mid]
    row_recorded = [test_id for row in linked for test_id in _ids_of(row.get(_FAILED_RERUN_IDS)) or ()]
    event_recorded = _event_failed_rerun_ids(failed_row, rerun_events)
    if not linked and not event_recorded:
        return ()
    # why: a link without readable ids still records a failed re-run, so the failed run's own ids stand in.
    return (
        tuple(dict.fromkeys((*row_recorded, *event_recorded)))
        or _ids_of(failed_row.get("test_failing_ids"))
        or (_UNNAMED_ID,)
    )


def _row_facts(
    row: Mapping[str, Any], linked: Iterable[Mapping[str, Any]] = (), rerun_events: Iterable[Mapping[str, Any]] = ()
) -> _Facts:
    others = tuple(linked)
    flaky_linked = any(_flaky_link(row, other) for other in others)
    rerun_failed = bool(_failed_rerun_ids(row, others, rerun_events))
    return dataclasses.replace(_own_facts(row), flaky_linked=flaky_linked, rerun_failed=rerun_failed)


def _latest_of(rows: Iterable[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    items = list(enumerate(rows))
    if not items:
        return None
    return max(items, key=lambda p: (r if type(r := p[1].get("ledger_revision")) is int else 0, p[0]))[1]


def _blocked_start_row(commit: str, base: Mapping[str, Any] | None = None) -> dict[str, Any]:
    sha = commit[:7] if commit else "this commit"
    msg = (
        f"the background test measurement of {sha} already started without a recorded complete pass; "
        "commit a new code state to run a fresh measurement"
    )
    if base is not None:
        return {**base, "test_run_error": msg}
    blanks = dict.fromkeys(("test_pass_rate", "tests_passed", "tests_failed", "tests_errored"))
    return {**blanks, "head_sha": commit, "test_measurement": "background", "test_exit_code": 1, "test_run_error": msg}


def _partition_rows(all_rows: list[Mapping[str, Any]]) -> tuple[list[Any], list[Any], list[Any]]:
    buckets: dict[str, list[Any]] = {_ROW_UNFINISHED: [], _ROW_FAILED: [], _ROW_PASSED: []}
    for row in all_rows:
        if not any(k in row for k in _LINK_ROW_KEYS):
            buckets[_row_class(row)].append(row)
    return buckets[_ROW_UNFINISHED], buckets[_ROW_FAILED], buckets[_ROW_PASSED]


def _resolved_or_blocked_failure(
    failed_rows: list[Mapping[str, Any]],
    all_rows: list[Mapping[str, Any]],
    events: tuple[Mapping[str, Any], ...],
    has_passing: bool,
) -> _CommitDecision | None:
    unresolved = [row for row in failed_rows if not _passed(_row_facts(row, all_rows, events))]
    if (latest := _latest_of(unresolved)) is not None:
        has_reruns = any(_matching_rerun_events(row, events) for row in unresolved)
        # why: a passing row or prior rerun events next to an unresolved failed row never allow another pass or rerun.
        blocked = (_ids_of(latest.get("test_failing_ids")) or (_UNNAMED_ID,)) if (has_passing or has_reruns) else ()
        row = _blocked_start_row(str(latest.get("head_sha") or ""), latest) if has_reruns else latest
        return _CommitDecision(row, passed=False, rerun_failed_ids=blocked)
    flaky = _latest_of(row for row in all_rows if any(_flaky_link(failed, row) for failed in failed_rows))
    if flaky is None:
        return None
    return _CommitDecision(flaky, passed=True, flaky_ids=_ids_of(flaky.get("flaky_test_ids")) or ())


def _failed_commit_decision(
    failed_rows: list[Mapping[str, Any]],
    all_rows: list[Mapping[str, Any]],
    events: tuple[Mapping[str, Any], ...],
    run_state: str | None,
    has_passing: bool,
) -> _CommitDecision | None:
    failed_reruns = {id(row): (row, ids) for row in failed_rows if (ids := _failed_rerun_ids(row, all_rows, events))}
    if failed_reruns:
        latest = _latest_of(row for row, _ids in failed_reruns.values())
        assert latest is not None
        return _CommitDecision(latest, passed=False, rerun_failed_ids=failed_reruns[id(latest)][1])
    if run_state == _STATE_RERUN_INTERRUPTED and (latest := _latest_of(failed_rows)) is not None:
        blocked = _ids_of(latest.get("test_failing_ids")) or (_UNNAMED_ID,)
        return _CommitDecision(latest, passed=False, rerun_failed_ids=blocked)
    return _resolved_or_blocked_failure(failed_rows, all_rows, events, has_passing)


def _commit_verdict(
    rows: Iterable[Mapping[str, Any]],
    rerun_events: Iterable[Mapping[str, Any]] = (),
    run_state: str | None = None,
    commit: str = "",
) -> _CommitDecision | None:
    all_rows, events = list(rows), tuple(rerun_events)
    unfinished, failed_rows, passing_rows = _partition_rows(all_rows)
    if (latest := _latest_of(unfinished)) is not None:
        return _CommitDecision(latest, passed=False)
    if failed_rows:
        return _failed_commit_decision(failed_rows, all_rows, events, run_state, bool(passing_rows))
    if run_state != _STATE_RERUN_INTERRUPTED and (latest := _latest_of(passing_rows)) is not None:
        return _CommitDecision(latest, passed=True)
    started = run_state in (_STATE_STARTED, _STATE_RERUN_INTERRUPTED) or any(
        event.get("action") == _SUITE_STARTED for event in events
    )
    return _CommitDecision(_blocked_start_row(commit), passed=False) if started else None


def _row_class(row: Mapping[str, Any]) -> str:
    facts = _own_facts(row)
    # why: a linked row is judged only together with the failed row it links to, never on its own fields.
    if any(k in row for k in _LINK_ROW_KEYS) or not _measured(facts):
        return _ROW_UNFINISHED
    if facts.exit_code == _FAILED_RUN_EXIT_CODE:
        return _ROW_FAILED
    return _ROW_PASSED if _passed(facts) else _ROW_UNFINISHED


def _result_facts(result: Any, reruns: Iterable[Mapping[str, bool]] = (), required_reruns: int = 0) -> _Facts:
    m = result.measurement
    counts = (m.rate, m.failed, m.errored, m.exit_code, m.run_error)
    return _Facts(*counts, tuple(result.failing_ids), tuple(reruns), required_reruns, bool(result.rerun_failed_ids))


def _same_run(row: Mapping[str, Any], facts: _Facts) -> bool:
    rec = _own_facts(row)
    if any(k in row for k in _LINK_ROW_KEYS):
        return False
    if not _measured(rec) and not _measured(facts):
        return (rec.exit_code, rec.run_error) == (facts.exit_code, facts.run_error)
    if not _measured(rec) or not _measured(facts):
        return False
    rec_key = (rec.rate, rec.failed, rec.errored, rec.exit_code)
    return rec_key == (facts.rate, facts.failed, facts.errored, facts.exit_code)


def _record_counts_match(m: Any, outcomes: Mapping[str, str]) -> bool:
    vals = list(outcomes.values())
    return (vals.count("passed"), vals.count("failed"), vals.count("error")) == (m.passed, m.failed, m.errored)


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
    measurement: Any, record: Any, recorded_failure_ids: tuple[str, ...], extra_summary_disagreement: bool = False
) -> str | None:
    if measurement.run_error:
        return None
    if record is None:
        return "the background runner record is missing or invalid"
    incomplete = not record.collected or set(record.collected) != set(record.outcomes)
    bad_status = type(record.session_status) is not int or record.session_status != measurement.exit_code
    checks = (
        (record.tampered, "the background runner record was tampered with"),
        (extra_summary_disagreement, "the background test output has conflicting summary lines"),
        (incomplete, "not every collected test has an outcome in the runner record"),
        (bad_status, "the runner record status disagrees with the process exit code"),
        (
            not _record_counts_match(measurement, record.outcomes),
            "the runner record counts disagree with the test summary",
        ),
    )
    return next(
        (reason for broken, reason in checks if broken),
        _record_failures_reason(measurement, record, recorded_failure_ids),
    )
