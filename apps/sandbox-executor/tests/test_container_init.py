import os
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import preflight_probe_cmd
from sandbox_executor.launcher import containers
from sandbox_executor.launcher.container_init import ENGINE_INIT_FLAG

from tests import test_container_resource_limits
from tests.test_container_resource_limits import _ROLE_CONTAINERS

recorded_docker_runs = test_container_resource_limits.recorded_docker_runs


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
