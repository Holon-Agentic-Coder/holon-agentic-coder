from __future__ import annotations

import re
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

DOCKER_QUERY_TIMEOUT_SECONDS = 5.0
# why: must equal run_tracking.FLOW_RUN_LABEL; importing run_tracking would pull this leaf into the launch hot path.
FLOW_RUN_LABEL_FILTER = "label=holon.flow.run"
REFUSAL_PREFIX = "Stage 3 memory admission refused"
UNREADABLE_TOTAL_REFUSAL = (
    f"{REFUSAL_PREFIX}: could not read the Docker VM memory total (docker info MemTotal); "
    "refusing to start a role container"
)
UNLISTABLE_CONTAINERS_REFUSAL = (
    f"{REFUSAL_PREFIX}: could not list the running role containers (docker ps); refusing to start a role container"
)

_DOCKER_SIZE = re.compile(r"^(\d+)\s*([kmgt]?)(?:i?b)?$")
_UNIT_EXPONENTS = {"": 0, "k": 1, "m": 2, "g": 3, "t": 4}
_MIB = 1024**2
_GIB = 1024**3


def docker_memory_bytes(size: str) -> int | None:
    match = _DOCKER_SIZE.match(size.strip().lower())
    if match is None:
        return None
    return int(match.group(1)) * 1024 ** _UNIT_EXPONENTS[match.group(2)]


def memory_size_label(size_bytes: int) -> str:
    if size_bytes > 0 and size_bytes % _GIB == 0:
        return f"{size_bytes // _GIB} GiB"
    return f"{round(size_bytes / _MIB)} MiB"


@dataclass(frozen=True)
class HeldContainer:
    name: str
    memory_bytes: int


@dataclass(frozen=True)
class MemoryAdmission:
    total_bytes: int
    new_bytes: int
    held: tuple[HeldContainer, ...]

    @property
    def held_bytes(self) -> int:
        return sum(container.memory_bytes for container in self.held)

    @property
    def fits(self) -> bool:
        return self.held_bytes + self.new_bytes <= self.total_bytes


def refusal_message(admission: MemoryAdmission) -> str:
    holders = ", ".join(f"{held.name} {memory_size_label(held.memory_bytes)}" for held in admission.held) or "none"
    return (
        f"{REFUSAL_PREFIX}: running role containers hold {memory_size_label(admission.held_bytes)} ({holders}) "
        f"and the new container needs {memory_size_label(admission.new_bytes)}, which exceeds the Docker VM total "
        f"of {memory_size_label(admission.total_bytes)}; no container was started or changed. "
        "Resume the flow once one of them exits."
    )


def _docker_query(docker_bin: str, args: Sequence[str], env: Mapping[str, str] | None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [docker_bin, *args],
        capture_output=True,
        text=True,
        timeout=DOCKER_QUERY_TIMEOUT_SECONDS,
        check=False,
        env=env,
    )


def docker_vm_memory_total(docker_bin: str, env: Mapping[str, str] | None) -> int | None:
    result = _docker_query(docker_bin, ["info", "--format", "{{.MemTotal}}"], env)
    if result.returncode != 0:
        return None
    return docker_memory_bytes(result.stdout) or None


def running_role_containers(docker_bin: str, env: Mapping[str, str] | None) -> list[str] | None:
    result = _docker_query(docker_bin, ["ps", "--filter", FLOW_RUN_LABEL_FILTER, "--format", "{{.Names}}"], env)
    if result.returncode != 0:
        return None
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def _held_container(inspect_line: str, fallback_bytes: int) -> HeldContainer:
    name, _, limit = inspect_line.strip().partition("|")
    return HeldContainer(name.lstrip("/"), docker_memory_bytes(limit) or fallback_bytes)


def role_container_limits(
    docker_bin: str, names: Sequence[str], fallback_bytes: int, env: Mapping[str, str] | None
) -> tuple[HeldContainer, ...]:
    if not names:
        return ()
    result = _docker_query(docker_bin, ["inspect", "--format", "{{.Name}}|{{.HostConfig.Memory}}", *names], env)
    reported = {
        held.name: held
        for held in (_held_container(line, fallback_bytes) for line in result.stdout.splitlines() if line.strip())
    }
    if result.returncode != 0 and "no such" not in result.stderr.lower():
        # why: an unexplained inspect failure must not shrink the held total, so unreported names count in full.
        return tuple(reported.get(name, HeldContainer(name, fallback_bytes)) for name in names)
    return tuple(reported.values())


def _requested_memory(run_cmd: Sequence[str]) -> str | None:
    for position, arg in enumerate(run_cmd):
        if arg.startswith("--memory="):
            return arg.removeprefix("--memory=")
        if arg == "--memory" and position + 1 < len(run_cmd):
            return run_cmd[position + 1]
    return None


def _admission_verdict(docker_bin: str, new_bytes: int, env: Mapping[str, str] | None) -> str | None:
    total = docker_vm_memory_total(docker_bin, env)
    if total is None:
        return UNREADABLE_TOTAL_REFUSAL
    names = running_role_containers(docker_bin, env)
    if names is None:
        return UNLISTABLE_CONTAINERS_REFUSAL
    admission = MemoryAdmission(total, new_bytes, role_container_limits(docker_bin, names, new_bytes, env))
    return None if admission.fits else refusal_message(admission)


def memory_admission_refusal(docker_bin: str, run_cmd: Sequence[str], env: Mapping[str, str] | None) -> str | None:
    requested = _requested_memory(run_cmd)
    new_bytes = docker_memory_bytes(requested) if requested is not None else None
    if not new_bytes:
        return None
    try:
        return _admission_verdict(docker_bin, new_bytes, env)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"{REFUSAL_PREFIX}: could not query Docker ({exc}); refusing to start a role container"
