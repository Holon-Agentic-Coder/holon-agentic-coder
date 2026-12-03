from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from sandbox_executor.benchmark import (
    METRIC_NAME,
    REPORT_SCHEMA_VERSION,
    BenchmarkTask,
    Evaluator,
    report_from_json,
    report_to_json,
    run_pass_at_1,
    score_task,
    write_report,
)

COMMIT_SHA = "0123456789abcdef0123456789abcdef01234567"

TASKS = (
    BenchmarkTask(task_id="task-a", prompt="1 + 1", expected="2"),
    BenchmarkTask(task_id="task-b", prompt="2 * 3", expected="6"),
    BenchmarkTask(task_id="task-c", prompt="10 - 4", expected="6"),
)

ANSWERS = {"task-a": "2", "task-b": "6", "task-c": "5"}


def fixed_clock() -> datetime:
    return datetime(2026, 12, 3, 0, 0, 0, tzinfo=UTC)


def answer_key_evaluator(answers: dict[str, str]) -> Evaluator:
    def evaluate(task: BenchmarkTask) -> bool:
        return answers[task.task_id] == task.expected

    return evaluate


def run_reference_benchmark(tasks: tuple[BenchmarkTask, ...] = TASKS) -> str:
    report = run_pass_at_1(tasks, answer_key_evaluator(ANSWERS), COMMIT_SHA, clock=fixed_clock)
    return report_to_json(report)


def test_score_task_passes_when_evaluator_accepts() -> None:
    assert score_task(TASKS[0], lambda _task: True).passed is True


def test_score_task_fails_when_evaluator_rejects() -> None:
    assert score_task(TASKS[0], lambda _task: False).passed is False


def test_score_task_calls_evaluator_exactly_once() -> None:
    evaluated_task_ids: list[str] = []

    def counting_evaluator(task: BenchmarkTask) -> bool:
        evaluated_task_ids.append(task.task_id)
        return True

    score_task(TASKS[1], counting_evaluator)

    assert evaluated_task_ids == ["task-b"]


def test_pass_at_1_is_passed_over_total() -> None:
    report = run_pass_at_1(TASKS, answer_key_evaluator(ANSWERS), COMMIT_SHA, clock=fixed_clock)

    assert (report.passed, report.total) == (2, 3)
    assert report.pass_at_1 == round(2 / 3, 6)


def test_results_ordered_by_task_id_regardless_of_input_order() -> None:
    reversed_report = report_from_json(run_reference_benchmark(tuple(reversed(TASKS))))

    assert [result.task_id for result in reversed_report.results] == ["task-a", "task-b", "task-c"]
    assert run_reference_benchmark(tuple(reversed(TASKS))) == run_reference_benchmark()


def test_repeated_runs_produce_identical_json() -> None:
    assert run_reference_benchmark() == run_reference_benchmark()


def test_report_records_commit_sha_and_utc_created_at() -> None:
    def tokyo_clock() -> datetime:
        return datetime(2026, 12, 3, 9, 0, 0, tzinfo=timezone(timedelta(hours=9)))

    report = run_pass_at_1(TASKS, answer_key_evaluator(ANSWERS), COMMIT_SHA.upper(), clock=tokyo_clock)

    assert report.commit_sha == COMMIT_SHA
    assert report.created_at == "2026-12-03T00:00:00+00:00"


def test_naive_clock_rejected() -> None:
    def naive_clock() -> datetime:
        return datetime(2026, 12, 3, 0, 0, 0)

    with pytest.raises(ValueError, match="timezone-aware"):
        run_pass_at_1(TASKS, answer_key_evaluator(ANSWERS), COMMIT_SHA, clock=naive_clock)


@pytest.mark.parametrize("commit_sha", ["", "xyz", "a" * 41])
def test_invalid_commit_sha_rejected(commit_sha: str) -> None:
    with pytest.raises(ValueError, match="commit_sha"):
        run_pass_at_1(TASKS, answer_key_evaluator(ANSWERS), commit_sha, clock=fixed_clock)


def test_empty_task_set_rejected() -> None:
    with pytest.raises(ValueError, match="at least one task"):
        run_pass_at_1((), answer_key_evaluator(ANSWERS), COMMIT_SHA, clock=fixed_clock)


def test_duplicate_task_ids_rejected() -> None:
    with pytest.raises(ValueError, match="task-a"):
        run_pass_at_1((*TASKS, TASKS[0]), answer_key_evaluator(ANSWERS), COMMIT_SHA, clock=fixed_clock)


def test_json_has_audit_keys() -> None:
    report_fields = json.loads(run_reference_benchmark())

    assert set(report_fields) == {
        "metric",
        "schema_version",
        "commit_sha",
        "created_at",
        "total",
        "passed",
        "pass_at_1",
        "results",
    }
    assert report_fields["metric"] == METRIC_NAME == "held_out_pass_at_1"
    assert report_fields["schema_version"] == REPORT_SCHEMA_VERSION
    assert report_fields["results"][2] == {"task_id": "task-c", "passed": False}


def test_report_round_trips_through_json() -> None:
    report = run_pass_at_1(TASKS, answer_key_evaluator(ANSWERS), COMMIT_SHA, clock=fixed_clock)

    assert report_from_json(report_to_json(report)) == report


def test_write_report_creates_parent_dirs(tmp_path: Path) -> None:
    report = run_pass_at_1(TASKS, answer_key_evaluator(ANSWERS), COMMIT_SHA, clock=fixed_clock)
    report_path = tmp_path / "benchmarks" / COMMIT_SHA / "pass_at_1.json"

    written_path = write_report(report, report_path)

    assert written_path == report_path
    assert report_path.read_text(encoding="utf-8") == report_to_json(report)
