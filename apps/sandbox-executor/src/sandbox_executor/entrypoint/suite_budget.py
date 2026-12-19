from __future__ import annotations

import math
from pathlib import Path
from typing import Any

SUITE_DURATION_BUDGET_FRACTION = 0.8
PEAK_MEMORY_BUDGET_FRACTION = 0.85
TIMEOUT_HEADROOM_FACTOR = 1.25
TIMEOUT_STEP_SECONDS = 60
CGROUP_DIR = "/sys/fs/cgroup"
# why: 17476 tests took 975.77 s at 4 xdist workers on 2026-12-18; scaled by 4/3 for the 3-worker memory-sized default.
REFERENCE_FULL_SUITE_SECONDS = 1301.0


def scaled_suite_timeout(floor: float) -> float:
    steps = math.ceil(REFERENCE_FULL_SUITE_SECONDS * TIMEOUT_HEADROOM_FACTOR / TIMEOUT_STEP_SECONDS)
    return max(floor, float(steps * TIMEOUT_STEP_SECONDS))


def duration_over_budget(seconds: float, timeout: float) -> bool:
    return seconds > SUITE_DURATION_BUDGET_FRACTION * timeout


def peak_memory_over_budget(fraction: float) -> bool:
    return fraction > PEAK_MEMORY_BUDGET_FRACTION


def _cgroup_bytes(cgroup_dir: str, name: str) -> int | None:
    try:
        text = Path(cgroup_dir, name).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return int(text) if text.isdigit() else None


def peak_memory_fraction(cgroup_dir: str = CGROUP_DIR) -> float | None:
    peak = _cgroup_bytes(cgroup_dir, "memory.peak")
    limit = _cgroup_bytes(cgroup_dir, "memory.max")
    if peak is None or not limit:
        return None
    return peak / limit


def suite_budget_fields(seconds: float, timeout: float, peak_fraction: float | None) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "test_duration_seconds": round(seconds, 2),
        "test_timeout_seconds": timeout,
        "test_duration_fraction_of_timeout": round(seconds / timeout, 4),
        "test_duration_over_budget": duration_over_budget(seconds, timeout),
    }
    if peak_fraction is not None:
        fields["test_peak_memory_fraction"] = round(peak_fraction, 4)
        fields["test_peak_memory_over_budget"] = peak_memory_over_budget(peak_fraction)
    return fields
