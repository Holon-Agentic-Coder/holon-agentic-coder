from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
import sandbox_executor.benchmark as benchmark_pkg
import sandbox_executor.benchmark.__main__ as benchmark_cli
from sandbox_executor.benchmark import (
    HELD_OUT_TASKS,
    METRIC_NAME,
    REPORT_SCHEMA_VERSION,
    BenchmarkTask,
    Evaluator,
    evaluate_held_out_task,
    report_from_json,
    report_to_json,
    run_held_out_suite,
    run_pass_at_1,
    write_report,
)
from sandbox_executor.benchmark.pass_at_1 import REGRESSION

COMMIT_SHA = "0123456789abcdef0123456789abcdef01234567"
SRC_DIR = Path(__file__).resolve().parents[1] / "src"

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


def test_task_passes_when_evaluator_accepts() -> None:
    report = run_pass_at_1([TASKS[0]], lambda _task: True, COMMIT_SHA, clock=fixed_clock)

    assert report.results[0].passed is True


def test_task_fails_when_evaluator_rejects() -> None:
    report = run_pass_at_1([TASKS[0]], lambda _task: False, COMMIT_SHA, clock=fixed_clock)

    assert report.results[0].passed is False


def test_task_calls_evaluator_exactly_once() -> None:
    evaluated_task_ids: list[str] = []

    def counting_evaluator(task: BenchmarkTask) -> bool:
        evaluated_task_ids.append(task.task_id)
        return True

    run_pass_at_1([TASKS[1]], counting_evaluator, COMMIT_SHA, clock=fixed_clock)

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


def test_held_out_tasks_are_non_empty_unique_and_cover_core_domains() -> None:
    task_ids = [task.task_id for task in HELD_OUT_TASKS]

    assert task_ids
    assert len(task_ids) == len(set(task_ids))
    assert task_ids == sorted(task_ids)
    for prefix in ("ev-", "redaction-", "review-consensus-", "touch-set-"):
        assert any(task_id.startswith(prefix) for task_id in task_ids)


def test_evaluate_held_out_task_accepts_suite_and_rejects_unknown_or_mismatched() -> None:
    assert all(evaluate_held_out_task(task) for task in HELD_OUT_TASKS if task.kind == REGRESSION)
    unknown = BenchmarkTask(task_id="unknown-task", prompt="none", expected="x")
    mismatched = BenchmarkTask(task_id=HELD_OUT_TASKS[0].task_id, prompt="mismatch", expected="wrong-output")

    assert evaluate_held_out_task(unknown) is False
    assert evaluate_held_out_task(mismatched) is False


def test_run_held_out_suite_is_deterministic_and_scores_every_task() -> None:
    first = run_held_out_suite(COMMIT_SHA, clock=fixed_clock)
    second = run_held_out_suite(COMMIT_SHA, clock=fixed_clock)

    assert first.total == len(HELD_OUT_TASKS)
    assert first.passed == sum(1 for task in HELD_OUT_TASKS if evaluate_held_out_task(task))
    assert first.pass_at_1 == round(first.passed / first.total, 6)
    assert report_to_json(first) == report_to_json(second)


def test_benchmark_package_reexports_held_out_suite_api() -> None:
    assert benchmark_pkg.HELD_OUT_TASKS is HELD_OUT_TASKS
    assert benchmark_pkg.evaluate_held_out_task is evaluate_held_out_task
    assert benchmark_pkg.run_held_out_suite is run_held_out_suite


def test_cli_main_writes_normalised_report_json(tmp_path: Path) -> None:
    out_path = tmp_path / "reports" / "pass_at_1.json"

    exit_code = benchmark_cli.main(
        ["--commit-sha", COMMIT_SHA.upper(), "--out", str(out_path)],
        clock=fixed_clock,
    )

    assert exit_code == 0
    assert out_path.is_file()
    report = report_from_json(out_path.read_text(encoding="utf-8"))
    assert report.commit_sha == COMMIT_SHA
    assert report.created_at == "2026-12-03T00:00:00+00:00"
    assert report.metric == METRIC_NAME
    assert report.total == len(HELD_OUT_TASKS)
    assert report.pass_at_1 == round(report.passed / report.total, 6)


def test_cli_subprocess_writes_valid_pass_at_1_report(tmp_path: Path) -> None:
    out_path = tmp_path / "cli_report.json"
    # why: sandbox containers may set PYTHONPATH to an image-baked src tree ahead of the workspace editable package
    env = {**os.environ, "PYTHONPATH": str(SRC_DIR)}

    completed = subprocess.run(
        [sys.executable, "-m", "sandbox_executor.benchmark", "--commit-sha", COMMIT_SHA, "--out", str(out_path)],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )

    assert completed.returncode == 0, completed.stderr
    report = report_from_json(out_path.read_text(encoding="utf-8"))
    assert report.commit_sha == COMMIT_SHA
    assert report.metric == "held_out_pass_at_1"
    assert report.total == len(HELD_OUT_TASKS)
    assert report.pass_at_1 == round(report.passed / report.total, 6)


def test_cli_rejects_invalid_commit_sha_without_writing_output(tmp_path: Path) -> None:
    out_path = tmp_path / "invalid_report.json"

    with pytest.raises(SystemExit) as exc_info:
        benchmark_cli.main(["--commit-sha", "not-a-sha", "--out", str(out_path)], clock=fixed_clock)

    assert exc_info.value.code == 2
    assert not out_path.exists()


def test_cli_main_enforces_missing_handler_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sandbox_executor.benchmark.held_out_suite as held_out_suite_mod

    out_path = tmp_path / "missing_handler_report.json"
    monkeypatch.setattr(held_out_suite_mod, "_TASK_HANDLERS", {})

    with pytest.raises(RuntimeError, match="missing handlers"):
        benchmark_cli.main(["--commit-sha", COMMIT_SHA, "--out", str(out_path)], clock=fixed_clock)

    assert not out_path.exists()
