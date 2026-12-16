from __future__ import annotations

from pathlib import Path

SIGKILL_RETURN_CODE = -9
# why: cgroup v2 is the Docker Desktop and modern-engine layout, where the container sees its own cgroup at the root.
CGROUP_DIR = "/sys/fs/cgroup"
_MIB = 1024**2


def oom_kill_count(cgroup_dir: str) -> int:
    try:
        events = Path(cgroup_dir, "memory.events").read_text(encoding="utf-8")
        counts = (line.split() for line in events.splitlines())
        return next((int(fields[1]) for fields in counts if len(fields) == 2 and fields[0] == "oom_kill"), 0)
    except (OSError, ValueError):
        return 0


def memory_max_bytes(cgroup_dir: str) -> int | None:
    try:
        limit = Path(cgroup_dir, "memory.max").read_text(encoding="utf-8").strip()
        return int(limit) if limit.isdigit() else None
    except OSError:
        return None


def container_oom_cause(returncode: int, cgroup_dir: str = CGROUP_DIR) -> str | None:
    if returncode != SIGKILL_RETURN_CODE or oom_kill_count(cgroup_dir) <= 0:
        return None
    limit = memory_max_bytes(cgroup_dir)
    if limit is None:
        return "the agent was OOM-killed by the kernel"
    return f"the agent was OOM-killed at the container's {round(limit / _MIB)} MiB memory limit"
