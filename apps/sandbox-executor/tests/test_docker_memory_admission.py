from __future__ import annotations

import subprocess
from collections.abc import Sequence

import pytest
from sandbox_executor.launcher import docker_memory_admission, run_tracking
from sandbox_executor.launcher.docker_memory_admission import (
    FLOW_RUN_LABEL_FILTER,
    UNLISTABLE_CONTAINERS_REFUSAL,
    UNREADABLE_TOTAL_REFUSAL,
    docker_memory_bytes,
    memory_admission_refusal,
    memory_size_label,
)

GIB = 1024**3
LIMIT_3584M = 3584 * 1024**2
RUN_CMD = ["docker", "run", "--rm", "--name", "holon-new-executor-r-9", "--memory=3584m", "img"]
READ_ONLY_SUBCOMMANDS = {"info", "ps", "inspect"}


class FakeDocker:
    def __init__(self, total: str, names: Sequence[str], limits: dict[str, int], info_code: int = 0) -> None:
        self.total = total
        self.names = list(names)
        self.limits = limits
        self.info_code = info_code
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        assert kwargs["timeout"] == docker_memory_admission.DOCKER_QUERY_TIMEOUT_SECONDS
        subcommand = argv[1]
        if subcommand == "info":
            return subprocess.CompletedProcess(argv, self.info_code, f"{self.total}\n", "")
        if subcommand == "ps":
            return subprocess.CompletedProcess(argv, 0, "".join(f"{name}\n" for name in self.names), "")
        return self._inspect(argv)

    def _inspect(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        asked = argv[4:]
        lines = [f"/{name}|{self.limits[name]}\n" for name in asked if name in self.limits]
        missing = [name for name in asked if name not in self.limits]
        stderr = "".join(f"Error: No such object: {name}\n" for name in missing)
        return subprocess.CompletedProcess(argv, 1 if missing else 0, "".join(lines), stderr)

    def subcommands(self) -> list[str]:
        return [argv[1] for argv in self.calls]


def _holders(count: int) -> list[str]:
    return [f"holon-flow{index}-executor-r{index}-1" for index in range(count)]


def _install(monkeypatch: pytest.MonkeyPatch, fake: FakeDocker) -> FakeDocker:
    monkeypatch.setattr(docker_memory_admission.subprocess, "run", fake)
    return fake


def test_admits_a_container_that_fits_the_vm_total(monkeypatch: pytest.MonkeyPatch) -> None:
    names = _holders(7)
    fake = _install(monkeypatch, FakeDocker(str(32 * GIB), names, dict.fromkeys(names, LIMIT_3584M)))

    assert memory_admission_refusal("docker", RUN_CMD, None) is None
    assert fake.subcommands() == ["info", "ps", "inspect"]


def test_refuses_and_names_every_holder_when_the_vm_total_is_exceeded(monkeypatch: pytest.MonkeyPatch) -> None:
    names = _holders(8)
    _install(monkeypatch, FakeDocker(str(31 * GIB), names, dict.fromkeys(names, LIMIT_3584M)))

    refusal = memory_admission_refusal("docker", RUN_CMD, None)

    assert refusal is not None
    assert all(f"{name} 3584 MiB" in refusal for name in names)
    assert "hold 28 GiB" in refusal and "needs 3584 MiB" in refusal
    assert "Docker VM total of 31 GiB" in refusal
    assert "no container was started or changed" in refusal


@pytest.mark.parametrize(("total", "info_code"), [("", 0), ("<no value>", 0), (str(32 * GIB), 1), ("0", 0)])
def test_refuses_fail_closed_when_the_vm_total_is_unreadable(
    monkeypatch: pytest.MonkeyPatch, total: str, info_code: int
) -> None:
    fake = _install(monkeypatch, FakeDocker(total, [], {}, info_code=info_code))

    assert memory_admission_refusal("docker", RUN_CMD, None) == UNREADABLE_TOTAL_REFUSAL
    assert fake.subcommands() == ["info"]


def test_refuses_fail_closed_when_docker_cannot_be_queried(monkeypatch: pytest.MonkeyPatch) -> None:
    def stalled_daemon(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(argv, docker_memory_admission.DOCKER_QUERY_TIMEOUT_SECONDS)

    monkeypatch.setattr(docker_memory_admission.subprocess, "run", stalled_daemon)

    refusal = memory_admission_refusal("docker", RUN_CMD, None)

    assert refusal is not None and "could not query Docker" in refusal


def test_refuses_fail_closed_when_the_containers_cannot_be_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    def failing_ps(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if argv[1] == "info":
            return subprocess.CompletedProcess(argv, 0, str(32 * GIB), "")
        return subprocess.CompletedProcess(argv, 1, "", "Cannot connect to the Docker daemon")

    monkeypatch.setattr(docker_memory_admission.subprocess, "run", failing_ps)

    assert memory_admission_refusal("docker", RUN_CMD, None) == UNLISTABLE_CONTAINERS_REFUSAL


def test_a_holder_without_a_memory_limit_counts_at_the_new_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    names = _holders(2)
    limits = {names[0]: LIMIT_3584M, names[1]: 0}
    _install(monkeypatch, FakeDocker(str(10 * GIB), names, limits))

    refusal = memory_admission_refusal("docker", RUN_CMD, None)

    assert refusal is not None and f"{names[1]} 3584 MiB" in refusal and "hold 7 GiB" in refusal


def test_a_holder_gone_between_ps_and_inspect_is_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    names = _holders(3)
    _install(monkeypatch, FakeDocker(str(10 * GIB), names, {names[0]: LIMIT_3584M, names[1]: LIMIT_3584M}))

    refusal = memory_admission_refusal("docker", RUN_CMD, None)

    assert refusal is not None and names[2] not in refusal and "hold 7 GiB" in refusal


def test_no_running_containers_skips_the_inspect(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch, FakeDocker(str(8 * GIB), [], {}))

    assert memory_admission_refusal("docker", RUN_CMD, None) is None
    assert fake.subcommands() == ["info", "ps"]


def test_a_run_without_a_memory_limit_is_not_sized(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch, FakeDocker(str(GIB), [], {}))

    assert memory_admission_refusal("docker", ["docker", "run", "--memory-swap=1g", "img"], None) is None
    assert fake.calls == []


def test_the_separate_memory_argument_form_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, FakeDocker(str(GIB), [], {}))

    refusal = memory_admission_refusal("docker", ["docker", "run", "--memory", "2g", "img"], None)

    assert refusal is not None and "needs 2 GiB" in refusal


def test_admission_only_reads_docker_state(monkeypatch: pytest.MonkeyPatch) -> None:
    names = _holders(9)
    fake = _install(monkeypatch, FakeDocker(str(31 * GIB), names, dict.fromkeys(names, LIMIT_3584M)))

    memory_admission_refusal("docker", RUN_CMD, None)

    assert set(fake.subcommands()) <= READ_ONLY_SUBCOMMANDS
    assert not {"kill", "stop", "rm", "update", "pause"} & {arg for argv in fake.calls for arg in argv}


@pytest.mark.parametrize(
    ("size", "expected"),
    [
        ("3584m", LIMIT_3584M),
        ("4g", 4 * GIB),
        ("4G", 4 * GIB),
        ("512k", 512 * 1024),
        ("1024b", 1024),
        ("3758096384", LIMIT_3584M),
        ("2gb", 2 * GIB),
        ("", None),
        ("max", None),
        ("-1", None),
        ("1.5g", None),
    ],
)
def test_docker_memory_bytes_parses_docker_sizes(size: str, expected: int | None) -> None:
    assert docker_memory_bytes(size) == expected


@pytest.mark.parametrize(
    ("size_bytes", "expected"),
    [(LIMIT_3584M, "3584 MiB"), (4 * GIB, "4 GiB"), (256 * 1024**2, "256 MiB"), (0, "0 MiB")],
)
def test_memory_size_label_renders_whole_gib_or_mib(size_bytes: int, expected: str) -> None:
    assert memory_size_label(size_bytes) == expected


def test_label_filter_matches_the_flow_run_label() -> None:
    assert f"label={run_tracking.FLOW_RUN_LABEL}" == FLOW_RUN_LABEL_FILTER
