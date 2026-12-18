import math

# why: 12g per container over-committed the 31.4 GiB Docker VM and OOM-killed seven executors on 2026-12-05; 8 x 3.5 GiB
# why: role containers + 8 x 256 MiB sidecars = 30 GiB fits only because pytest-xdist is memory-sized (3 workers at 3584m).
DEFAULT_MEMORY_LIMIT = "3584m"
ENV_CONTAINER_MEMORY_LIMIT = "HOLON_CONTAINER_MEMORY_LIMIT"
# why: measured 2026-12-18, 4 xdist workers peaked at 3476 of 3584 MiB, so 1946 MiB for 4 workers on a 1530 MiB baseline.
BASELINE_MIB = 1530
WORKER_MIB = 487
PEAK_MEMORY_BUDGET_FRACTION = 0.85
_MIB = 1024**2


def xdist_workers_for_limit(limit_bytes: int, ceiling: int) -> int:
    budget_bytes = PEAK_MEMORY_BUDGET_FRACTION * limit_bytes - BASELINE_MIB * _MIB
    return min(ceiling, max(1, math.floor(budget_bytes / (WORKER_MIB * _MIB))))
