from __future__ import annotations

import os
import uuid
from collections.abc import Mapping

from sandbox_executor.agent_defaults import normalise_agent_id
from sandbox_executor.claude_credential import pin_claude_credential
from sandbox_executor.config_env_keys import HOST_ONLY_KEYS
from sandbox_executor.config_env_keys import PREFLIGHT_SKIP_ENV_VAR as SKIP_ENV_VAR
from sandbox_executor.preflight_secret_args import reference_secret_args

PROBE_PROMPT = "Reply with the single word OK."
_PROBE_CONTAINER_PREFIX = "holon-preflight-"
_PROBE_CONTAINER_ID_LENGTH = 12


def _new_probe_container_name() -> str:
    return f"{_PROBE_CONTAINER_PREFIX}{uuid.uuid4().hex[:_PROBE_CONTAINER_ID_LENGTH]}"


def _collect_forwarded_holon_env(agent_id: str) -> dict[str, str]:
    from sandbox_executor import agent_capabilities
    from sandbox_executor.agent_runner import RETIRED_ENV_VARS
    from sandbox_executor.config_env import RESOLVED_MARKER

    forwarded: dict[str, str] = {
        key: value
        for key, value in os.environ.items()
        if key.startswith("HOLON_")
        and key != "HOLON_ROLE"
        and key not in RETIRED_ENV_VARS
        and key not in HOST_ONLY_KEYS
    }
    pin_claude_credential(forwarded, agent_capabilities.credential_kind(agent_id))
    forwarded["HOLON_AGENT_ID"] = agent_id
    forwarded[RESOLVED_MARKER] = "1"
    forwarded[SKIP_ENV_VAR] = "1"
    return forwarded


def _append_docker_env_args(cmd: list[str], env: Mapping[str, str]) -> dict[str, str]:
    from sandbox_executor.launcher import env_files

    secret_env: dict[str, str] = {}
    for key, value in sorted(env.items()):
        route = env_files.env_item_route(key, value)
        if route is env_files.EnvRoute.PASSTHROUGH:
            secret_env[key] = value
            cmd.extend(["-e", key])
        elif route is env_files.EnvRoute.ENV_FILE:
            secret_env[key] = value
        else:
            cmd.extend(["-e", f"{key}={value}"])
    return secret_env


def _split_secret_env(secret_env: Mapping[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    from sandbox_executor.launcher import env_files

    passthrough_env = {
        key: value
        for key, value in secret_env.items()
        if env_files.env_item_route(key, value) is env_files.EnvRoute.PASSTHROUGH
    }
    file_env = {key: value for key, value in secret_env.items() if key not in passthrough_env}
    return passthrough_env, file_env


def build_probe_docker_cmd(
    agent: str, model: str, image: str, container_name: str, session_mounts: list[str]
) -> tuple[list[str], dict[str, str]]:
    from sandbox_executor.agent_runner import runners
    from sandbox_executor.launcher import container_init, image_presence, mounts, proxy_paths

    agent_id = normalise_agent_id(agent)
    cmd = [
        "docker",
        "run",
        image_presence.NEVER_PULL_OPTION,
        "--rm",
        "-i",
        container_init.ENGINE_INIT_FLAG,
        "--name",
        container_name,
    ]
    env = _collect_forwarded_holon_env(agent_id)
    secret_env = _append_docker_env_args(cmd, env)
    cmd.extend(proxy_paths._gateway_host_args())
    cmd.extend(session_mounts)
    cmd.extend(mounts.build_network_isolation_args())
    cmd.append(image)
    cmd.extend(reference_secret_args(runners[agent_id].compose_cmd(model, PROBE_PROMPT), secret_env))
    return cmd, secret_env


def _with_container_name(docker_cmd: list[str], container_name: str) -> list[str]:
    updated = list(docker_cmd)
    name_index = updated.index("--name") + 1
    updated[name_index] = container_name
    return updated
