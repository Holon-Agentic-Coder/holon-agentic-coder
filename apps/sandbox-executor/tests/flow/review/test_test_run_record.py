from __future__ import annotations

import dataclasses
import functools
import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint.failed_test_names import NO_COMMIT
from sandbox_executor.entrypoint.test_failure_loop import LoopOutcome
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.pipeline_failed_tests import _attach_failed_tests
from sandbox_executor.flow.review import local_tests
from sandbox_executor.flow.review.consolidated_verification import _ConsolidatedTreeVerdict
from sandbox_executor.flow.review.head_test_evidence import (
    _LocalTestOutcome,
    _record_diagnosed_run,
    _record_stage_3_failure,
)
from sandbox_executor.flow.review.loop_runtime import _build_iteration_action_record
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.review.resolver import ResolverInput, _dispatch_review_resolver
from sandbox_executor.flow.review.targeted_local_tests import (
    _attach_test_run,
    _iteration_test_run,
    _record_iteration_row,
    _recording_gate_runs,
)
from sandbox_executor.flow.review.test_run_record import (
    _SOURCE_CONFLICT_VERIFICATION,
    _SOURCE_CONSOLIDATED_TREE,
    _SOURCE_RESOLVER_PRE_PUSH,
    _SOURCE_TEST_GATE,
    _counts_measurement_once,
    _join_recording_window,
    _mode_and_seconds_text,
    _note_reported_test_runs,
    _note_test_run,
    _recording_test_runs,
    _run_ledger_fields,
    _started_test_run,
    _StartedTestRun,
)
from sandbox_executor.last_test_run import (
    KIND_LOCAL,
    NO_FAILED_TEST_NAMED,
    SuiteRun,
    forget_test_runs,
    last_failed_tests,
    record_suite_run,
)
from sandbox_executor.ledger.merged import read_merged_rows
from sandbox_executor.resolver_result import RESOLVER_RESULT_MARKER, TEST_RUNS_KEY
from sandbox_executor.review_target import ReviewTarget

REVIEW_TARGET = "https://example.test/pull/7"
HEAD = "review-head"
ROW_KEYS = (
    "action_id execution_id action category target outcome entry_type action_origin review_iteration "
    "test_run_source test_mode test_seconds labels created_at"
)
FULL = {"test_mode": "full", "test_seconds": 4}
PASSING_CI_REJECTION = [
    {"id": "FIND-CI-001", "disposition": "rejected", "evidence": "tests/test_app.py::test_ok passed"}
]

_pre_push = functools.partial(_started_test_run, _SOURCE_RESOLVER_PRE_PUSH)


def _runtime(tmp_path: Path, *, dry_run: bool = False) -> SimpleNamespace:
    context = FlowContext(repo_dir=str(tmp_path), execution_branch="I-1-x/P-2-a-b/E-3-a-b/_")
    return SimpleNamespace(
        context=context,
        exec_file=str(tmp_path / "executions.jsonl"),
        review_target=REVIEW_TARGET,
        effective_dry_run=dry_run,
    )


def _test_run_rows(rt: SimpleNamespace) -> list[dict[str, Any]]:
    return [row for row in read_merged_rows(rt.exec_file) if "test_run_source" in row]


def _iteration_row(iteration: int, ci_status: dict[str, Any]) -> dict[str, Any]:
    state = _ReviewLoopState(first_label=1, last_label=9, budget=9, iteration=iteration)
    state.last_ci_status = ci_status
    return _build_iteration_action_record(state, REVIEW_TARGET, "", f"ACT-REV-{iteration}", f"REV-{iteration}")


def _recorded_runs(rt: SimpleNamespace) -> list[tuple[str, str, float, int]]:
    rows = _test_run_rows(rt)
    return [(r["test_run_source"], r["test_mode"], r["test_seconds"], r["review_iteration"]) for r in rows]


def _test_run_logs(context: FlowContext) -> list[str]:
    return [line.split("] ", 1)[1] for line in context.logs if "test_mode=" in line]


def test_window_writes_one_row_and_one_log_line_for_each_full_and_targeted_run(tmp_path):
    rt = _runtime(tmp_path)

    with _recording_test_runs(rt, 3):
        _note_test_run(rt.context, _pre_push({"test_mode": "full", "test_seconds": 61}))
        targeted = _ConsolidatedTreeVerdict(True, True, test_mode="targeted", test_seconds=0.75049).reported_test_run()
        _note_test_run(rt.context, _started_test_run(_SOURCE_CONSOLIDATED_TREE, targeted))
        conflict_verdict = {"verdict": "resolved", "test_mode": "full", "test_seconds": 30.25}
        _note_test_run(rt.context, _started_test_run(_SOURCE_CONFLICT_VERIFICATION, conflict_verdict))
        assert _test_run_logs(rt.context) == []

    rows = _test_run_rows(rt)
    assert [" ".join(row) for row in rows] == [ROW_KEYS, ROW_KEYS, ROW_KEYS]
    assert [(row["test_run_source"], row["test_mode"], row["test_seconds"]) for row in rows] == [
        ("resolver_pre_push", "full", 61.0),
        ("consolidated_tree", "targeted", 0.75),
        ("conflict_verification", "full", 30.25),
    ]
    assert rows[0]["action"] == "Review Loop iteration 3 test run (resolver_pre_push)"
    assert rows[0]["action_id"].startswith("ACT-TESTRUN-")
    assert rows[0]["execution_id"].startswith("REV-TESTRUN-3-")
    assert {(row["category"], row["outcome"], row["entry_type"], row["action_origin"]) for row in rows} == {
        ("code", "success", "action", "pr_review")
    }
    assert {(row["target"], row["review_iteration"]) for row in rows} == {(REVIEW_TARGET, 3)}
    assert rows[1]["labels"] == ["review", "test-run", "iteration-3"]
    assert _test_run_logs(rt.context) == [
        "[Review Loop] Test run: iteration 3, source resolver_pre_push, test_mode=full, test_seconds=61.000.",
        "[Review Loop] Test run: iteration 3, source consolidated_tree, test_mode=targeted, test_seconds=0.750.",
        "[Review Loop] Test run: iteration 3, source conflict_verification, test_mode=full, test_seconds=30.250.",
    ]


def test_run_that_names_its_own_iteration_is_recorded_under_that_iteration(tmp_path):
    rt = _runtime(tmp_path)

    with _recording_test_runs(rt, 3):
        _note_test_run(rt.context, _pre_push({"test_mode": "full", "test_seconds": 9}, 5))

    (row,) = _test_run_rows(rt)
    assert (row["review_iteration"], row["labels"][-1]) == (5, "iteration-5")
    assert row["execution_id"].startswith("REV-TESTRUN-5-")
    assert _test_run_logs(rt.context) == [
        "[Review Loop] Test run: iteration 5, source resolver_pre_push, test_mode=full, test_seconds=9.000."
    ]


def test_run_covered_by_the_iteration_row_is_logged_once_and_writes_no_row_even_when_noted_twice(tmp_path):
    rt = _runtime(tmp_path)
    gate_run = {"test_mode": "targeted", "test_seconds": 2.5}

    with _recording_test_runs(rt, 2):
        for _attach in range(2):
            _note_test_run(rt.context, _started_test_run(_SOURCE_TEST_GATE, gate_run, covered_by_action_row=True))
        _record_iteration_row(rt, _iteration_row(2, gate_run))

    assert _test_run_rows(rt) == []
    assert _test_run_logs(rt.context) == [
        "[Review Loop] Test run: iteration 2, source test_gate, test_mode=targeted, test_seconds=2.500."
    ]


def test_two_equal_runs_without_an_iteration_row_are_two_rows(tmp_path):
    rt = _runtime(tmp_path)

    with _recording_test_runs(rt, 2):
        for _pass in range(2):
            _note_test_run(rt.context, _pre_push(FULL))

    assert len(_test_run_rows(rt)) == 2
    assert len(_test_run_logs(rt.context)) == 2


def test_dry_run_window_logs_the_run_and_writes_no_row(tmp_path):
    rt = _runtime(tmp_path, dry_run=True)

    with _recording_test_runs(rt, 1):
        _note_test_run(rt.context, _pre_push(FULL))

    assert _test_run_rows(rt) == []
    assert _test_run_logs(rt.context) == [
        "[Review Loop] Test run: iteration 1, source resolver_pre_push, test_mode=full, test_seconds=4.000."
    ]


def test_run_noted_outside_a_window_is_logged_at_once_and_writes_no_row(tmp_path):
    rt = _runtime(tmp_path)

    _note_test_run(
        rt.context, _started_test_run(_SOURCE_CONFLICT_VERIFICATION, {"test_mode": "targeted", "test_seconds": 1})
    )
    _note_test_run(rt.context, _pre_push({"test_mode": "full", "test_seconds": 8}, 4))
    _note_test_run(rt.context, None)

    assert _test_run_rows(rt) == []
    assert _test_run_logs(rt.context) == [
        "[Test Run] source conflict_verification, test_mode=targeted, test_seconds=1.000.",
        "[Review Loop] Test run: iteration 4, source resolver_pre_push, test_mode=full, test_seconds=8.000.",
    ]


def test_window_restores_the_window_it_replaced_and_records_a_run_noted_before_a_failure(tmp_path):
    rt = _runtime(tmp_path)

    with _recording_test_runs(rt, 1):
        with pytest.raises(RuntimeError), _recording_test_runs(rt, 2):
            _note_test_run(rt.context, _pre_push(FULL))
            raise RuntimeError("iteration failed")
        _note_test_run(rt.context, _started_test_run(_SOURCE_CONSOLIDATED_TREE, FULL))

    assert [(row["review_iteration"], row["test_run_source"]) for row in _test_run_rows(rt)] == [
        (2, "resolver_pre_push"),
        (1, "consolidated_tree"),
    ]


@pytest.mark.parametrize(
    "reported",
    [
        {},
        {"test_seconds": 3.0},
        {"test_mode": "smoke", "test_seconds": 3.0},
        {"test_mode": "full"},
        {"test_mode": "full", "test_seconds": True},
        {"test_mode": "full", "test_seconds": -1.0},
        {"test_mode": "full", "test_seconds": "3.0"},
        {"test_mode": "targeted", "test_seconds": 0.0, "test_run_error": "no targeted tests selected"},
    ],
)
def test_reported_fields_that_name_no_started_run_build_nothing(reported):
    assert _pre_push(reported) is None
    assert _run_ledger_fields(None) == {}


def test_run_that_started_and_then_reported_an_error_still_counts_its_seconds():
    reported = {"test_mode": "full", "test_seconds": 12.34567, "test_run_error": "no summary line"}

    run = _pre_push(reported, 2)

    assert run == _StartedTestRun("resolver_pre_push", "full", 12.346, 2)
    assert _run_ledger_fields(run) == {"test_mode": "full", "test_seconds": 12.346}


def test_fragment_writes_not_measured_when_the_seconds_are_missing():
    assert _mode_and_seconds_text({"test_mode": "targeted"}) == "test_mode=targeted, test_seconds=not measured"
    assert _mode_and_seconds_text(FULL) == "test_mode=full, test_seconds=4.000"


def test_worker_context_copy_joins_the_window_of_the_loop_context(tmp_path):
    rt = _runtime(tmp_path)
    run = {"test_mode": "targeted", "test_seconds": 1.5}

    with _recording_test_runs(rt, 4):
        worker_context = dataclasses.replace(rt.context, skip_push=True)
        _note_test_run(worker_context, _pre_push(run, 4))
        assert len(_test_run_logs(rt.context)) == 1
        _join_recording_window(rt.context, worker_context)
        _note_test_run(worker_context, _pre_push(run, 4))

    assert [(row["review_iteration"], row["test_seconds"]) for row in _test_run_rows(rt)] == [(4, 1.5)]
    assert len(_test_run_logs(rt.context)) == 2


def test_joining_without_an_open_window_leaves_the_worker_context_logging_at_once(tmp_path):
    rt = _runtime(tmp_path)
    worker_context = dataclasses.replace(rt.context, skip_push=True)

    _join_recording_window(rt.context, worker_context)
    _note_test_run(worker_context, _pre_push(FULL, 1))

    assert len(_test_run_logs(rt.context)) == 1


def test_measurement_counts_in_the_window_that_first_sees_it_and_never_in_a_later_window(tmp_path):
    rt = _runtime(tmp_path)
    measured, other = object(), object()

    with _recording_test_runs(rt, 1):
        first = [_counts_measurement_once(rt.context, measured), _counts_measurement_once(rt.context, measured)]
    with _recording_test_runs(rt, 1):
        later = [_counts_measurement_once(rt.context, measured), _counts_measurement_once(rt.context, other)]

    assert (first, later) == ([True, True], [False, True])
    assert _counts_measurement_once(rt.context, measured) is True


def test_window_without_a_noted_run_reads_no_ledger_field_of_the_runtime(tmp_path):
    context = FlowContext(repo_dir=str(tmp_path), execution_branch="I-1-x/P-2-a-b/E-3-a-b/_")

    with _recording_test_runs(SimpleNamespace(context=context), 1):
        _note_test_run(context, None)

    assert _test_run_logs(context) == []


def _gate_cache(mode: str, seconds: float) -> dict[str, _LocalTestOutcome]:
    measurement = TestMeasurement(1.0, 10, 0, 0, 0, None, "tail", mode=mode, seconds=seconds)
    return {HEAD: _LocalTestOutcome(1.0, False, measurement)}


def _attached(
    context: FlowContext, cache: dict[str, _LocalTestOutcome], source: str = "review_local"
) -> dict[str, Any]:
    ci_status = {"test_source": source, "test_head_sha": HEAD}
    _attach_test_run(ci_status, context, {}, cache)
    return ci_status


@pytest.mark.parametrize("mode", ["full", "targeted"])
def test_gate_run_is_stored_in_the_iteration_row_and_logged_once_without_an_additive_row(tmp_path, mode):
    rt, cache = _runtime(tmp_path), _gate_cache(mode, 12.3456)

    with _recording_test_runs(rt, 1):
        _attached(rt.context, cache)
        record = _iteration_row(1, _attached(rt.context, cache))
        _record_iteration_row(rt, record)

    position = list(record).index("review_convergence") + 1
    assert list(record.items())[position : position + 2] == [("test_mode", mode), ("test_seconds", 12.346)]
    assert _test_run_rows(rt) == []
    assert _test_run_logs(rt.context) == [
        f"[Review Loop] Test run: iteration 1, source test_gate, test_mode={mode}, test_seconds=12.346."
    ]


def test_later_iteration_that_rests_on_the_same_gate_run_counts_no_seconds_and_logs_nothing(tmp_path):
    rt, cache = _runtime(tmp_path), _gate_cache("full", 61.0)

    with _recording_test_runs(rt, 1):
        first = _attached(rt.context, cache)
    with _recording_test_runs(rt, 2):
        later = _attached(rt.context, cache)

    assert (first["test_seconds"], later["test_mode"], later["test_seconds"]) == (61.0, "full", 0.0)
    assert _iteration_test_run(later) == {}
    assert len(_test_run_logs(rt.context)) == 1


@pytest.mark.parametrize("mode", ["full", "targeted"])
def test_gate_run_that_a_later_evidence_read_drops_from_the_iteration_row_gets_a_row_of_its_own(tmp_path, mode):
    rt, cache = _runtime(tmp_path), _gate_cache(mode, 12.3456)

    with _recording_test_runs(rt, 1):
        _attached(rt.context, cache)
        from_ci = _attached(rt.context, cache, "ci_head")
        record = _iteration_row(1, from_ci)
        _record_iteration_row(rt, record)

    assert (from_ci["test_mode"], from_ci["test_seconds"]) == ("full", 0.0)
    assert "test_mode" not in record
    assert "test_seconds" not in record
    assert _recorded_runs(rt) == [("test_gate", mode, 12.346, 1)]
    assert _test_run_logs(rt.context) == [
        f"[Review Loop] Test run: iteration 1, source test_gate, test_mode={mode}, test_seconds=12.346."
    ]


def test_gate_run_whose_iteration_row_did_not_reach_the_ledger_gets_a_row_of_its_own(tmp_path):
    rt, cache = _runtime(tmp_path), _gate_cache("targeted", 2.5)

    with _recording_test_runs(rt, 3):
        malformed_row = {"action_id": "ACT-REV-3", **_iteration_test_run(_attached(rt.context, cache))}
        _record_iteration_row(rt, malformed_row)

    assert _recorded_runs(rt) == [("test_gate", "targeted", 2.5, 3)]


def test_gate_run_of_an_iteration_that_ends_before_its_row_is_built_gets_a_row_of_its_own(tmp_path):
    rt, cache = _runtime(tmp_path), _gate_cache("targeted", 2.5)

    with pytest.raises(RuntimeError), _recording_test_runs(rt, 3):
        _attached(rt.context, cache)
        raise RuntimeError("iteration failed")

    assert _recorded_runs(rt) == [("test_gate", "targeted", 2.5, 3)]
    assert len(_test_run_logs(rt.context)) == 1


@pytest.mark.parametrize("source", ["ci_head", "stage_3", "resolver_evidence"])
def test_evidence_the_gate_did_not_measure_when_it_read_it_costs_no_seconds(tmp_path, source):
    rt, cache = _runtime(tmp_path), _gate_cache("full", 61.0)

    with _recording_test_runs(rt, 1):
        first = _attached(rt.context, cache, source)
    with _recording_test_runs(rt, 2):
        later = _attached(rt.context, cache, source)

    assert (first["test_seconds"], later["test_seconds"]) == (0.0, 0.0)
    assert _test_run_logs(rt.context) == []


def _git_at(head: str) -> Any:
    checked_out = SimpleNamespace(returncode=0, stdout=f"{head}\n")
    return lambda *_args, **_kwargs: checked_out


def _gated_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rate: float, exit_code: int) -> SimpleNamespace:
    measurement = TestMeasurement(rate, 10, 0, 0, exit_code, None, "tail", seconds=42.5)
    monkeypatch.setattr(local_tests, "run_measurement", lambda *_a, **_k: measurement)
    monkeypatch.setattr(local_tests, "_review_failure_loop", lambda *_a: None)
    monkeypatch.setattr(local_tests, "run_git", _git_at(HEAD))
    rt = _runtime(tmp_path)
    rt.test_gate = local_tests._ReviewTestGate(rt.context, str(tmp_path), pr_head=lambda _target: None)
    return rt


@pytest.mark.parametrize(
    ("rate", "exit_code", "later_source"), [(1.0, 0, "resolver_evidence"), (0.5, 1, "review_local")]
)
def test_run_the_gate_starts_to_check_resolver_evidence_is_recorded_in_the_iteration_that_started_it(
    tmp_path, monkeypatch, rate, exit_code, later_source
):
    rt = _gated_runtime(tmp_path, monkeypatch, rate, exit_code)
    gate_run = ("test_gate", "full", 42.5, 1)

    with _recording_gate_runs(rt, 1):
        rt.test_gate.accept_resolver_evidence(HEAD, PASSING_CI_REJECTION)
    recorded_without_a_later_iteration = _recorded_runs(rt)
    rt.test_gate.advance_ledger_head(HEAD, "ledger-head")
    monkeypatch.setattr(local_tests, "run_git", _git_at("ledger-head"))
    later = {"source": "local_tests"}
    with _recording_gate_runs(rt, 2):
        rt.test_gate.evidence(later)
        _record_iteration_row(rt, _iteration_row(2, later))

    assert (recorded_without_a_later_iteration, _recorded_runs(rt)) == ([gate_run], [gate_run])
    assert (later["test_source"], later["test_mode"], later["test_seconds"]) == (later_source, "full", 0.0)
    assert _test_run_logs(rt.context) == [
        "[Review Loop] Test run: iteration 1, source test_gate, test_mode=full, test_seconds=42.500."
    ]


def test_gate_run_the_iteration_row_carries_is_not_recorded_again_when_the_iteration_ends(tmp_path, monkeypatch):
    rt = _gated_runtime(tmp_path, monkeypatch, 1.0, 0)
    ci_status = {"source": "local_tests"}

    with _recording_gate_runs(rt, 1):
        rt.test_gate.evidence(ci_status)
        _record_iteration_row(rt, _iteration_row(1, ci_status))
        rt.test_gate.accept_resolver_evidence(HEAD, PASSING_CI_REJECTION)

    assert _iteration_test_run(ci_status) == {"test_mode": "full", "test_seconds": 42.5}
    assert _recorded_runs(rt) == []
    assert len(_test_run_logs(rt.context)) == 1


@pytest.mark.parametrize("stand_in", [None, SimpleNamespace(advance_ledger_head=print)])
def test_window_of_a_gate_without_a_measurement_cache_still_records_the_noted_runs(tmp_path, stand_in):
    rt = _runtime(tmp_path)
    rt.test_gate = stand_in

    with _recording_gate_runs(rt, 1):
        _note_test_run(rt.context, _pre_push(FULL))

    assert _recorded_runs(rt) == [("resolver_pre_push", "full", 4.0, 1)]


def _script_resolver_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, test_run: dict[str, Any]) -> None:
    def fake_dispatch(_ctx: FlowContext, _role: str, _args: list[str], *, result_file: str) -> int:
        result = {RESOLVER_RESULT_MARKER: True, "dispositions": [], "head_sha": "new-head", "tests_passed": True}
        Path(result_file).write_text(json.dumps({**result, **test_run}), encoding="utf-8")
        return 0

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("sandbox_executor.flow.review.resolver._dispatch_role", fake_dispatch)


@pytest.mark.parametrize(
    ("test_run", "recorded"),
    [
        ({"test_mode": "full", "test_seconds": 90.5}, [("resolver_pre_push", "full", 90.5, 2)]),
        ({"test_mode": "targeted", "test_seconds": 1.5}, [("resolver_pre_push", "targeted", 1.5, 2)]),
        ({"test_mode": "full"}, []),
    ],
)
def test_resolver_pass_without_dispositions_leaves_one_row_and_one_line_for_its_pre_push_run(
    tmp_path, monkeypatch, test_run, recorded
):
    _script_resolver_result(tmp_path, monkeypatch, test_run)
    monkeypatch.setattr("sandbox_executor.flow.review.resolver._push_resolver_head", lambda *_a: (True, None))
    rt, target = _runtime(tmp_path), ReviewTarget(raw="feature", head_branch="feature", head_sha="old-head")

    with _recording_test_runs(rt, 2):
        outcome = _dispatch_review_resolver(rt.context, target, 2, ResolverInput(findings=[]))

    assert (outcome.error, outcome.dispositions) == (None, ())
    assert _recorded_runs(rt) == recorded
    assert len(_test_run_logs(rt.context)) == len(recorded)


def test_resolver_pass_that_fails_after_its_result_was_read_still_records_its_pre_push_run(tmp_path, monkeypatch):
    def failing_push(*_args: Any) -> tuple[bool, str | None]:
        raise OSError("push failed")

    _script_resolver_result(tmp_path, monkeypatch, {"test_mode": "full", "test_seconds": 90.5})
    monkeypatch.setattr("sandbox_executor.flow.review.resolver._push_resolver_head", failing_push)
    rt, target = _runtime(tmp_path), ReviewTarget(raw="feature", head_branch="feature", head_sha="old-head")

    with _recording_test_runs(rt, 2):
        outcome = _dispatch_review_resolver(rt.context, target, 2, ResolverInput(findings=[]))

    assert "push failed" in (outcome.error or "")
    assert _recorded_runs(rt) == [("resolver_pre_push", "full", 90.5, 2)]
    assert len(_test_run_logs(rt.context)) == 1


def test_reported_entries_are_noted_after_the_primary_run_and_unknown_entries_are_skipped(tmp_path):
    rt = _runtime(tmp_path)
    serial = {"source": "serial_rerun", "test_mode": "targeted", "test_seconds": 4}
    reported = {**FULL, TEST_RUNS_KEY: [serial, {"source": "lint", "test_mode": "full", "test_seconds": 9}, "x", {}]}

    with _recording_test_runs(rt, 2):
        _note_reported_test_runs(rt.context, _SOURCE_RESOLVER_PRE_PUSH, reported)
        _note_reported_test_runs(rt.context, _SOURCE_RESOLVER_PRE_PUSH, {TEST_RUNS_KEY: "not a list"})

    assert _recorded_runs(rt) == [
        ("resolver_pre_push", "full", 4.0, 2),
        ("resolver_pre_push.serial_rerun", "targeted", 4.0, 2),
    ]
    assert len(_test_run_logs(rt.context)) == 2


def test_c12_resolver_reruns_reported_on_the_result_are_each_recorded_as_a_row(tmp_path, monkeypatch):
    reruns = [
        {"source": "selection_rerun", "test_mode": "full", "test_seconds": 40.0},
        {"source": "serial_rerun", "test_mode": "targeted", "test_seconds": 4.0},
    ]
    _script_resolver_result(tmp_path, monkeypatch, {"test_mode": "full", "test_seconds": 90.5, TEST_RUNS_KEY: reruns})
    monkeypatch.setattr("sandbox_executor.flow.review.resolver._push_resolver_head", lambda *_a: (True, None))
    rt, target = _runtime(tmp_path), ReviewTarget(raw="feature", head_branch="feature", head_sha="old-head")

    with _recording_test_runs(rt, 2):
        _dispatch_review_resolver(rt.context, target, 2, ResolverInput(findings=[]))

    assert _recorded_runs(rt) == [
        ("resolver_pre_push", "full", 90.5, 2),
        ("resolver_pre_push.selection_rerun", "full", 40.0, 2),
        ("resolver_pre_push.serial_rerun", "targeted", 4.0, 2),
    ]


def test_reported_cleared_and_refused_failures_are_recorded_on_additive_rows(tmp_path):
    rt = _runtime(tmp_path)
    reported = {
        **FULL,
        TEST_RUNS_KEY: [
            {
                "source": "rerun_base_snapshot",
                "test_mode": "targeted",
                "test_seconds": 1.25,
                "cleared_failures": ["tests/test_pre.py::test_known"],
                "refused_failures": ["tests/test_new.py::test_regressed"],
            },
            {"source": "serial_rerun", "test_mode": "targeted", "test_seconds": 0.5},
        ],
    }

    with _recording_test_runs(rt, 4):
        _note_reported_test_runs(rt.context, _SOURCE_RESOLVER_PRE_PUSH, reported)

    rows = _test_run_rows(rt)
    by_source = {row["test_run_source"]: row for row in rows}
    assert by_source["resolver_pre_push.rerun_base_snapshot"]["cleared_failures"] == ["tests/test_pre.py::test_known"]
    assert by_source["resolver_pre_push.rerun_base_snapshot"]["refused_failures"] == [
        "tests/test_new.py::test_regressed"
    ]
    assert "cleared_failures" not in by_source["resolver_pre_push.serial_rerun"]
    assert "refused_failures" not in by_source["resolver_pre_push.serial_rerun"]


def test_a_refusal_before_any_rerun_names_its_failures_on_the_pre_push_row_and_adds_no_row(tmp_path):
    rt = _runtime(tmp_path)
    reported = {**FULL, TEST_RUNS_KEY: [{"refused_failures": ["tests/test_a.py::test_alpha"]}]}

    with _recording_test_runs(rt, 4):
        _note_reported_test_runs(rt.context, _SOURCE_RESOLVER_PRE_PUSH, reported)

    rows = _test_run_rows(rt)
    assert [row["test_run_source"] for row in rows] == ["resolver_pre_push"]
    assert rows[0]["refused_failures"] == ["tests/test_a.py::test_alpha"]
    assert "cleared_failures" not in rows[0]
    assert len(_test_run_logs(rt.context)) == 1


STORED_NAMES = {"names": ["tests/test_app.py::test_a", "tests/test_app.py::test_b"], "omitted": 3}
NO_NAMES = {"names": [], "omitted": 0, "no_test_name_found": True}


@pytest.fixture
def no_earlier_runs() -> Iterator[None]:
    forget_test_runs()
    yield
    forget_test_runs()


def _resumed_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **stage_3: Any) -> local_tests._ReviewTestGate:
    monkeypatch.setattr(local_tests, "run_measurement", lambda *_a, **_k: pytest.fail("the suite ran again"))
    monkeypatch.setattr(local_tests, "run_git", _git_at(HEAD))
    context = _runtime(tmp_path).context
    payload = {"head_sha": HEAD, "test_source": "stage_3", "exit_code": 0, **stage_3}
    context.stage_results["execute"] = StageResult(FlowStage.EXECUTE, StageStatus.SUCCESS, payload=payload)
    return local_tests._ReviewTestGate(context, str(tmp_path), pr_head=lambda _target: HEAD)


@pytest.mark.usefixtures("no_earlier_runs")
@pytest.mark.parametrize(
    ("stored", "at_the_halt"), [({"test_failed_names": STORED_NAMES}, STORED_NAMES), ({}, NO_NAMES)]
)
def test_a_review_that_rests_on_a_failing_stage_3_result_halts_with_its_stored_names(
    tmp_path, monkeypatch, stored, at_the_halt
):
    gate = _resumed_gate(tmp_path, monkeypatch, test_pass_rate=0.5, test_exit_code=1, **stored)
    ci_status = {"source": "local_tests"}

    for _iteration in range(2):
        _rate, failed = gate.evidence(ci_status)
    halted = StageResult(FlowStage.REVIEW, StageStatus.HALTED_FOR_HUMAN, payload={})
    _attach_failed_tests(gate._context, FlowStage.REVIEW, halted)

    assert (ci_status["test_source"], failed) == ("stage_3", True)
    assert halted.payload["failed_tests"] == at_the_halt


@pytest.mark.usefixtures("no_earlier_runs")
def test_a_review_that_rests_on_a_passing_stage_3_result_names_nothing(tmp_path, monkeypatch):
    gate = _resumed_gate(tmp_path, monkeypatch, test_pass_rate=1.0, test_exit_code=0)
    ci_status = {"source": "local_tests"}

    gate.evidence(ci_status)

    assert ci_status["test_source"] == "stage_3"
    assert last_failed_tests() is None


@pytest.mark.usefixtures("no_earlier_runs")
@pytest.mark.parametrize(("failed", "named"), [(True, ("tests/test_app.py::test_a",)), (False, None)])
def test_the_diagnosis_of_a_local_run_decides_which_names_stay(tmp_path, failed, named):
    failing = TestMeasurement(0.5, 1, 1, 0, 1, None, "")
    outcome = LoopOutcome("blocked", failing, "introduced", failing_ids=("tests/test_app.py::test_a",))
    record_suite_run(SuiteRun(KIND_LOCAL, NO_COMMIT, NO_COMMIT, False, ("tests/test_app.py::test_a",)))

    _record_diagnosed_run(str(tmp_path), outcome, failed)

    recorded = last_failed_tests()
    assert (recorded.names if recorded else None) == named


@pytest.mark.usefixtures("no_earlier_runs")
def test_a_later_head_of_the_same_kind_never_reads_the_stored_names_of_the_head_before(tmp_path):
    _record_stage_3_failure("head-1", {"test_failed_names": STORED_NAMES}, True)
    _record_stage_3_failure("head-2", {}, True)

    assert last_failed_tests() == NO_FAILED_TEST_NAMED
