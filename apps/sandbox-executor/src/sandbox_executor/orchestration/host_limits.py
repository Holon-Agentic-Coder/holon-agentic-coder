from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import dataclass

from sandbox_executor.orchestration.slot_table import SlotRow


@dataclass(frozen=True)
class HostReading:
    cpu_load: float
    free_memory_mb: float


def _meminfo_lines() -> list[str]:
    # why: /proc/meminfo is the only stdlib-readable free-memory source on Linux hosts; other hosts fall back to zero
    with open("/proc/meminfo", encoding="utf-8") as handle:
        return handle.readlines()


def _mem_available_mb(lines: Iterable[str]) -> float | None:
    for line in lines:
        key, _, value = line.partition(":")
        if key == "MemAvailable":
            return int(value.split()[0]) / 1024.0
    return None


def stdlib_host_reading() -> HostReading:
    cpu_load = os.getloadavg()[0]
    try:
        free_memory_mb = _mem_available_mb(_meminfo_lines())
    except (OSError, ValueError):
        free_memory_mb = None
    return HostReading(cpu_load=cpu_load, free_memory_mb=free_memory_mb if free_memory_mb is not None else 0.0)


@dataclass(frozen=True)
class RunnerClassLimit:
    runner_class: str
    max_cpu_load: float | None
    min_free_memory_mb: float | None


def aggregate_limits(rows: Iterable[SlotRow]) -> tuple[RunnerClassLimit, ...]:
    per_class: dict[str, list[SlotRow]] = {}
    for row in rows:
        per_class.setdefault(row.runner_class, []).append(row)
    limits = []
    for runner_class, class_rows in sorted(per_class.items()):
        cpu_caps = [row.max_cpu_load for row in class_rows if row.max_cpu_load is not None]
        memory_floors = [row.min_free_memory_mb for row in class_rows if row.min_free_memory_mb is not None]
        # why: the strictest cap per class governs: the lowest CPU ceiling and the HIGHEST free-memory floor, so a
        # why: weak row can never halve the guard declared by a stricter row of the same runner class
        limits.append(
            RunnerClassLimit(
                runner_class=runner_class,
                max_cpu_load=min(cpu_caps) if cpu_caps else None,
                min_free_memory_mb=max(memory_floors) if memory_floors else None,
            )
        )
    return tuple(limits)


def _limit_satisfied(limit: RunnerClassLimit, reading: HostReading) -> bool:
    cpu_ok = limit.max_cpu_load is None or reading.cpu_load <= limit.max_cpu_load
    memory_ok = limit.min_free_memory_mb is None or reading.free_memory_mb >= limit.min_free_memory_mb
    return cpu_ok and memory_ok


def admissible_runner_classes(rows: Iterable[SlotRow], reading: HostReading) -> frozenset[str]:
    return frozenset(limit.runner_class for limit in aggregate_limits(rows) if _limit_satisfied(limit, reading))
