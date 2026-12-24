import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import preflight_probe_cmd
from sandbox_executor.launcher import containers
from sandbox_executor.launcher.container_init import ENGINE_INIT_FLAG

from tests import test_container_resource_limits
from tests.docker_image_probe import docker_image_available
from tests.test_container_images import is_docker_available
from tests.test_container_resource_limits import _ROLE_CONTAINERS

recorded_docker_runs = test_container_resource_limits.recorded_docker_runs

_REAPING_IMAGE = "holon/agent-claude:latest"
_PROCESS_AND_RESOURCE_FLAGS = {"--pull", "--rm", "--init", "--memory", "--cpus", "--pids-limit"}
_REAPING_RUN_TIMEOUT_SECONDS = 120
_ORPHAN_REAPING_SCRIPT = """
import glob
import os
import time


def process_state(stat_path):
    try:
        with open(stat_path) as stat_file:
            return stat_file.read().rsplit(")", 1)[1].split()[0]
    except FileNotFoundError:
        return ""


def wait_until_gone(pid, attempts=50, interval=0.1):
    for _attempt in range(attempts):
        if not os.path.exists(f"/proc/{pid}"):
            return True
        time.sleep(interval)
    return False


with open("/proc/1/comm") as pid1_comm:
    print(pid1_comm.read().strip())
print(os.getpid())
read_end, write_end = os.pipe()
intermediate = os.fork()
if intermediate == 0:
    grandchild = os.fork()
    if grandchild == 0:
        time.sleep(0.2)
        os._exit(0)
    os.write(write_end, str(grandchild).encode())
    os._exit(0)
os.close(write_end)
os.waitpid(intermediate, 0)
orphan = int(os.read(read_end, 32))
print(wait_until_gone(orphan))
print(sum(process_state(path) == "Z" for path in glob.glob("/proc/[0-9]*/stat")))
"""


def _launched_role_argv(runs: dict[str, Any], tmp_path: Path, role: str, image: str, agent_id: str) -> list[str]:
    intent_file: str | None = None
    if role == "intent-creator":
        intent_path = tmp_path / "intent.json"
        intent_path.write_text("{}", encoding="utf-8")
        intent_file = str(intent_path)
    exit_code = containers.run_docker_container(
        role, image, ["--example"], agent_id=agent_id, target_worktree="/work/flow-init", intent_file=intent_file
    )
    assert exit_code == 0
    [docker_argv] = runs["runs"]
    return docker_argv


def _assert_engine_init_once_before(docker_argv: list[str], image: str) -> None:
    assert docker_argv.count(ENGINE_INIT_FLAG) == 1
    assert docker_argv.index(ENGINE_INIT_FLAG) < docker_argv.index(image)


def test_engine_init_flag_is_the_docker_init_option() -> None:
    assert ENGINE_INIT_FLAG == "--init"


@pytest.mark.parametrize(("role", "image", "agent_id"), _ROLE_CONTAINERS)
def test_every_role_launches_with_the_engine_init_before_the_image(
    recorded_docker_runs: dict[str, Any], tmp_path: Path, role: str, image: str, agent_id: str
) -> None:
    docker_argv = _launched_role_argv(recorded_docker_runs, tmp_path, role, image, agent_id)

    _assert_engine_init_once_before(docker_argv, image)
    assert "--pids-limit=4096" in docker_argv
    assert docker_argv[2] == "--env-file"


def test_readiness_probe_launches_with_the_engine_init_before_the_image(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("HOLON_"):
            monkeypatch.delenv(name)
    monkeypatch.setattr("sandbox_executor.launcher.mounts.build_network_isolation_args", lambda *_a, **_kw: [])

    cmd, _secret_env = preflight_probe_cmd.build_probe_docker_cmd("claude", "m", "holon/agent-claude", "probe", [])

    _assert_engine_init_once_before(cmd, "holon/agent-claude")


def _process_and_resource_flags(docker_argv: list[str], image: str) -> list[str]:
    launch_flags = docker_argv[: docker_argv.index(image)]
    return [flag for flag in launch_flags if flag.split("=", 1)[0] in _PROCESS_AND_RESOURCE_FLAGS]


@pytest.mark.integration_test
@pytest.mark.skipif(not is_docker_available(), reason="Docker daemon unavailable in execution environment")
def test_orphaned_child_is_reaped_under_the_launch_flags(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    if not docker_image_available(_REAPING_IMAGE):
        pytest.skip(f"{_REAPING_IMAGE} is not built locally")
    runs = request.getfixturevalue("recorded_docker_runs")
    docker_argv = _launched_role_argv(runs, tmp_path, "planner", _REAPING_IMAGE, "claude")
    monkeypatch.undo()
    launch_flags = _process_and_resource_flags(docker_argv, _REAPING_IMAGE)
    assert ENGINE_INIT_FLAG in launch_flags
    assert "--pull=never" in launch_flags

    reaping_command = ["docker", "run", *launch_flags, "--network=none", "--entrypoint", "python3", _REAPING_IMAGE]
    reaping_run = subprocess.run(
        [*reaping_command, "-c", _ORPHAN_REAPING_SCRIPT],
        capture_output=True,
        text=True,
        timeout=_REAPING_RUN_TIMEOUT_SECONDS,
        check=False,
    )

    assert reaping_run.returncode == 0, reaping_run.stderr
    pid1_comm, entrypoint_pid, orphan_reaped, zombie_count = reaping_run.stdout.split()
    assert pid1_comm == "docker-init"
    assert entrypoint_pid != "1"
    assert orphan_reaped == "True"
    assert zombie_count == "0"
