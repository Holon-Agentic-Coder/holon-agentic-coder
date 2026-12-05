from __future__ import annotations

import ast
import re
import socket
import subprocess
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sandbox_executor.benchmark import evaluate_held_out_task, held_out_defect_tasks, report_to_json, run_held_out_suite
from sandbox_executor.benchmark.held_out_flow import FLOW_HANDLERS
from sandbox_executor.benchmark.held_out_planning import PLANNING_HANDLERS
from sandbox_executor.benchmark.held_out_review import REVIEW_HANDLERS
from sandbox_executor.benchmark.held_out_safety import SAFETY_HANDLERS
from sandbox_executor.benchmark.held_out_suite import merge_handler_maps
from sandbox_executor.benchmark.held_out_tasks import DEFECT_PROVENANCE_PREFIX, DOMAINS, HELD_OUT_TASKS
from sandbox_executor.benchmark.pass_at_1 import DIFFICULTY_TIERS, OPEN_DEFECT, REGRESSION, TASK_KINDS, BenchmarkTask

COMMIT_SHA = "0123456789abcdef0123456789abcdef01234567"
SRC_DIR = Path(__file__).resolve().parents[1] / "src"
BENCHMARK_PACKAGE = "sandbox_executor.benchmark"
BENCHMARK_DIR = SRC_DIR / "sandbox_executor" / "benchmark"
REGRESSION_PROVENANCE = re.compile(r"^#\d+ [0-9a-f]{7,40}$")
MINIMUM_TASKS = 30
MINIMUM_OPEN_DEFECT_TASKS = 8
DOMAIN_HANDLER_MAPS = (PLANNING_HANDLERS, REVIEW_HANDLERS, SAFETY_HANDLERS, FLOW_HANDLERS)

REGRESSION_TASKS = tuple(task for task in HELD_OUT_TASKS if task.kind == REGRESSION)
OPEN_DEFECT_TASKS = tuple(task for task in HELD_OUT_TASKS if task.kind == OPEN_DEFECT)


def fixed_clock() -> datetime:
    return datetime(2026, 12, 4, 0, 0, 0, tzinfo=UTC)


def is_benchmark_module(module_name: str) -> bool:
    return module_name == BENCHMARK_PACKAGE or module_name.startswith(f"{BENCHMARK_PACKAGE}.")


def absolute_import_base(node: ast.ImportFrom, package: str) -> str:
    if not node.level:
        return node.module or ""
    package_parts = package.split(".")
    anchor = package_parts[: len(package_parts) - (node.level - 1)]
    return ".".join([*anchor, node.module] if node.module else anchor)


def imported_module_names(node: ast.AST, package: str) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom):
        base = absolute_import_base(node, package)
        return [base, *(f"{base}.{alias.name}" for alias in node.names)]
    if isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", "")) == "import_module":
        return [arg.value for arg in node.args if isinstance(arg, ast.Constant) and isinstance(arg.value, str)]
    return []


def benchmark_imports(source: str, package: str) -> list[str]:
    tree = ast.parse(source)
    names = (name for node in ast.walk(tree) for name in imported_module_names(node, package))
    return sorted({name for name in names if is_benchmark_module(name)})


def package_of(path: Path) -> str:
    return ".".join(path.relative_to(SRC_DIR).parent.parts)


def test_catalogue_has_at_least_thirty_unique_tasks() -> None:
    task_ids = [task.task_id for task in HELD_OUT_TASKS]

    assert len(task_ids) >= MINIMUM_TASKS
    assert len(task_ids) == len(set(task_ids))
    assert task_ids == sorted(task_ids)


@pytest.mark.parametrize("task", HELD_OUT_TASKS, ids=lambda task: task.task_id)
def test_task_records_provenance_tier_domain_and_kind(task: BenchmarkTask) -> None:
    assert task.prompt
    assert task.difficulty in DIFFICULTY_TIERS
    assert task.domain in DOMAINS
    assert task.kind in TASK_KINDS
    if task.kind == OPEN_DEFECT:
        assert task.provenance.startswith(DEFECT_PROVENANCE_PREFIX)
        assert len(task.provenance) > len(DEFECT_PROVENANCE_PREFIX)
    else:
        assert REGRESSION_PROVENANCE.match(task.provenance)


def test_catalogue_spreads_over_three_tiers_and_five_domains() -> None:
    assert len({task.difficulty for task in HELD_OUT_TASKS}) >= len(DIFFICULTY_TIERS)
    assert len({task.domain for task in HELD_OUT_TASKS}) >= len(DOMAINS)


def test_catalogue_holds_open_defect_tasks() -> None:
    assert OPEN_DEFECT_TASKS


def test_catalogue_holds_at_least_eight_open_defect_tasks() -> None:
    assert len(OPEN_DEFECT_TASKS) >= MINIMUM_OPEN_DEFECT_TASKS


def test_every_open_defect_task_is_defined_in_the_defect_module() -> None:
    assert set(OPEN_DEFECT_TASKS) == set(held_out_defect_tasks.OPEN_DEFECT_TASKS)
    assert {task.kind for task in held_out_defect_tasks.OPEN_DEFECT_TASKS} == {OPEN_DEFECT}


@pytest.mark.parametrize("task", REGRESSION_TASKS, ids=lambda task: task.task_id)
def test_regression_task_passes(task: BenchmarkTask) -> None:
    assert evaluate_held_out_task(task) is True


# why: an open defect's outcome is never pinned, so a later fix only raises pass@1 and breaks no test
@pytest.mark.parametrize("task", OPEN_DEFECT_TASKS, ids=lambda task: task.task_id)
def test_open_defect_task_is_scored_without_pinning_the_outcome(task: BenchmarkTask) -> None:
    assert isinstance(evaluate_held_out_task(task), bool)


def test_every_task_has_exactly_one_handler_and_none_is_orphaned() -> None:
    handler_counts = Counter(task_id for handler_map in DOMAIN_HANDLER_MAPS for task_id in handler_map)

    assert set(handler_counts) == {task.task_id for task in HELD_OUT_TASKS}
    assert set(handler_counts.values()) == {1}


def test_merge_handler_maps_refuses_a_task_id_defined_twice() -> None:
    with pytest.raises(RuntimeError, match="ev-positive-nominal"):
        merge_handler_maps(PLANNING_HANDLERS, {"ev-positive-nominal": lambda _task: ""})


def test_suite_runs_are_byte_identical_with_a_fixed_clock() -> None:
    first = report_to_json(run_held_out_suite(COMMIT_SHA, clock=fixed_clock))
    second = report_to_json(run_held_out_suite(COMMIT_SHA, clock=fixed_clock))

    assert first == second


def refuse_offline_breach(*_args: object, **_kwargs: object) -> None:
    raise AssertionError("held-out evaluators must stay offline and clock-free")


def test_suite_spawns_no_process_opens_no_socket_and_reads_no_wall_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", refuse_offline_breach)
    monkeypatch.setattr(subprocess, "Popen", refuse_offline_breach)
    monkeypatch.setattr(socket.socket, "connect", refuse_offline_breach)
    monkeypatch.setattr(time, "time", refuse_offline_breach)

    report = run_held_out_suite(COMMIT_SHA, clock=fixed_clock)

    assert report.total == len(HELD_OUT_TASKS)


def test_no_module_outside_the_benchmark_package_imports_it() -> None:
    offending = {
        str(path.relative_to(SRC_DIR)): found
        for path in sorted(SRC_DIR.rglob("*.py"))
        if BENCHMARK_DIR not in path.parents
        and (found := benchmark_imports(path.read_text(encoding="utf-8"), package_of(path)))
    }

    assert offending == {}


@pytest.mark.parametrize(
    "source",
    [
        "from sandbox_executor.benchmark.held_out_tasks import HELD_OUT_TASKS\n",
        "import sandbox_executor.benchmark\n",
        "from sandbox_executor import benchmark\n",
        "from ..benchmark import held_out_planning\n",
        "importlib.import_module('sandbox_executor.benchmark.held_out_flow')\n",
    ],
)
def test_import_scanner_flags_benchmark_imports(source: str) -> None:
    assert benchmark_imports(source, "sandbox_executor.flow")


def test_import_scanner_ignores_unrelated_imports() -> None:
    source = "from sandbox_executor.benchmarking_notes import x\nfrom . import plan_paths\n"

    assert benchmark_imports(source, "sandbox_executor") == []
