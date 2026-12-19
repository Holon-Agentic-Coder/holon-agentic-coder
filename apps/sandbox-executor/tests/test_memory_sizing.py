import pytest
from sandbox_executor.entrypoint import suite_budget
from sandbox_executor.launcher import containers, memory_sizing
from sandbox_executor.launcher.memory_sizing import xdist_workers_for_limit

MIB = 1024**2
GIB = 1024**3


def test_constants_hold_the_measured_figures() -> None:
    assert memory_sizing.DEFAULT_MEMORY_LIMIT == "3584m"
    assert memory_sizing.ENV_CONTAINER_MEMORY_LIMIT == "HOLON_CONTAINER_MEMORY_LIMIT"
    assert (memory_sizing.BASELINE_MIB, memory_sizing.WORKER_MIB) == (1530, 487)


@pytest.mark.parametrize(
    ("limit_bytes", "ceiling", "workers"),
    [(3584 * MIB, 4, 3), (6 * GIB, 4, 4), (2 * GIB, 4, 1), (1 * GIB, 4, 1), (6 * GIB, 2, 2)],
)
def test_workers_follow_the_memory_limit(limit_bytes: int, ceiling: int, workers: int) -> None:
    assert xdist_workers_for_limit(limit_bytes, ceiling) == workers


def test_containers_keeps_the_memory_names_as_aliases() -> None:
    assert containers.DEFAULT_MEMORY_LIMIT is memory_sizing.DEFAULT_MEMORY_LIMIT
    assert containers.ENV_CONTAINER_MEMORY_LIMIT is memory_sizing.ENV_CONTAINER_MEMORY_LIMIT


def test_launcher_and_entrypoint_share_the_peak_memory_budget() -> None:
    assert memory_sizing.PEAK_MEMORY_BUDGET_FRACTION == suite_budget.PEAK_MEMORY_BUDGET_FRACTION
