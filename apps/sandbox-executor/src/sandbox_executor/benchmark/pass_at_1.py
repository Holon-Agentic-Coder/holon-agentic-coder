from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

METRIC_NAME = "held_out_pass_at_1"
REPORT_SCHEMA_VERSION = 1
COMMIT_SHA_PATTERN = re.compile(r"^[0-9a-f]{7,40}$")
PASS_AT_1_PRECISION = 6
REGRESSION = "regression"
OPEN_DEFECT = "open_defect"
TASK_KINDS = (REGRESSION, OPEN_DEFECT)
DIFFICULTY_TIERS = ("easy", "medium", "hard")


@dataclass(frozen=True, slots=True)
class BenchmarkTask:
    task_id: str
    prompt: str
    expected: str
    provenance: str = ""
    difficulty: str = "easy"
    domain: str = ""
    kind: str = REGRESSION


@dataclass(frozen=True, slots=True)
class TaskResult:
    task_id: str
    passed: bool


@dataclass(frozen=True, slots=True)
class PassAtOneReport:
    commit_sha: str
    created_at: str
    total: int
    passed: int
    pass_at_1: float
    results: tuple[TaskResult, ...]
    metric: str = METRIC_NAME
    schema_version: int = REPORT_SCHEMA_VERSION


Evaluator = Callable[[BenchmarkTask], bool]
TaskHandler = Callable[[BenchmarkTask], str]
Clock = Callable[[], datetime]


def utc_now() -> datetime:
    return datetime.now(UTC)


def score_task(task: BenchmarkTask, evaluator: Evaluator) -> TaskResult:
    return TaskResult(task_id=task.task_id, passed=bool(evaluator(task)))


def require_commit_sha(commit_sha: str) -> str:
    normalised_sha = commit_sha.lower()
    if not COMMIT_SHA_PATTERN.match(normalised_sha):
        raise ValueError(f"commit_sha must be 7-40 hex characters, got {commit_sha!r}")
    return normalised_sha


def require_unique_tasks(tasks: Iterable[BenchmarkTask]) -> tuple[BenchmarkTask, ...]:
    ordered_tasks = tuple(sorted(tasks, key=lambda task: task.task_id))
    if not ordered_tasks:
        raise ValueError("benchmark needs at least one task")
    task_ids = [task.task_id for task in ordered_tasks]
    duplicate_ids = sorted({task_id for task_id in task_ids if task_ids.count(task_id) > 1})
    if duplicate_ids:
        raise ValueError(f"duplicate task_id values: {', '.join(duplicate_ids)}")
    return ordered_tasks


def utc_timestamp(moment: datetime) -> str:
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("clock must return a timezone-aware datetime")
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def pass_at_1_ratio(passed: int, total: int) -> float:
    # why: a fixed precision keeps the JSON report byte-stable across platforms and Python float repr changes
    return round(passed / total, PASS_AT_1_PRECISION)


def run_pass_at_1(
    tasks: Iterable[BenchmarkTask],
    evaluator: Evaluator,
    commit_sha: str,
    clock: Clock = utc_now,
) -> PassAtOneReport:
    normalised_sha = require_commit_sha(commit_sha)
    ordered_tasks = require_unique_tasks(tasks)
    results = tuple(score_task(task, evaluator) for task in ordered_tasks)
    passed = sum(1 for result in results if result.passed)
    return PassAtOneReport(
        commit_sha=normalised_sha,
        created_at=utc_timestamp(clock()),
        total=len(results),
        passed=passed,
        pass_at_1=pass_at_1_ratio(passed, len(results)),
        results=results,
    )


def report_to_dict(report: PassAtOneReport) -> dict[str, object]:
    return asdict(report)


def report_to_json(report: PassAtOneReport) -> str:
    return json.dumps(report_to_dict(report), sort_keys=True, indent=2) + "\n"


def report_from_json(text: str) -> PassAtOneReport:
    report_fields = json.loads(text)
    results = tuple(TaskResult(task_id=item["task_id"], passed=item["passed"]) for item in report_fields["results"])
    return PassAtOneReport(
        commit_sha=report_fields["commit_sha"],
        created_at=report_fields["created_at"],
        total=report_fields["total"],
        passed=report_fields["passed"],
        pass_at_1=report_fields["pass_at_1"],
        results=results,
        metric=report_fields["metric"],
        schema_version=report_fields["schema_version"],
    )


def write_report(report: PassAtOneReport, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(report_to_json(report), encoding="utf-8")
    return path
