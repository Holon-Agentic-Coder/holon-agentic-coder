import os
import sys

import sandbox_executor.launcher.memory_sizing as memory_sizing
import sandbox_executor.launcher.mounts as mounts
from sandbox_executor import agent_capabilities, budgets, claude_credential, local_llm, local_llm_container
from sandbox_executor.agent_runner import (
    RETIRED_ENV_VARS,
    SANDBOX_UV_ENV,
    SANDBOX_WORKSPACE_MOUNT,
    SANDBOX_XDIST_AUTO_WORKERS,
    SANDBOX_XDIST_AUTO_WORKERS_ENV,
)
from sandbox_executor.config_env import RESOLVED_MARKER
from sandbox_executor.config_env_keys import HOST_ONLY_KEYS
from sandbox_executor.env_resolve import env_value
from sandbox_executor.launcher.docker_memory_admission import docker_memory_bytes

ENV_CONTAINER_XDIST_WORKERS = "HOLON_CONTAINER_XDIST_WORKERS"
ENV_EVENT_HUB_SOCKET = "HOLON_EVENT_HUB_SOCKET"


class InvalidContainerSetting(ValueError):
    pass


def _memory_sized_workers() -> str:
    memory_limit = (env_value(memory_sizing.ENV_CONTAINER_MEMORY_LIMIT) or "").strip()
    limit_bytes = docker_memory_bytes(memory_limit or memory_sizing.DEFAULT_MEMORY_LIMIT)
    if limit_bytes is None:
        return SANDBOX_XDIST_AUTO_WORKERS
    return str(memory_sizing.xdist_workers_for_limit(limit_bytes, int(SANDBOX_XDIST_AUTO_WORKERS)))


def xdist_auto_workers() -> str:
    configured = (env_value(ENV_CONTAINER_XDIST_WORKERS) or "").strip()
    if not configured:
        return _memory_sized_workers()
    if not (configured.isascii() and configured.isdigit() and int(configured) >= 1):
        raise InvalidContainerSetting(
            f"{ENV_CONTAINER_XDIST_WORKERS}={configured!r} is not a positive integer worker count"
        )
    return str(int(configured))


def _apply_workspace_pin(env: dict[str, str], pin_workspace: bool) -> None:
    if pin_workspace:
        env["HOLON_TARGET_WORKTREE"] = SANDBOX_WORKSPACE_MOUNT
        env.update(SANDBOX_UV_ENV)


def _default_local_pi_provider(env: dict[str, str], norm_agent_id: str) -> None:
    if local_llm.local_llm_requested() and agent_capabilities.supports_local_llm(norm_agent_id):
        local_provider_name = env.get(local_llm.ENV_LOCAL_PROVIDER, "").strip()
        if "HOLON_AGENT_PROVIDER" not in env and local_provider_name:
            env["HOLON_AGENT_PROVIDER"] = local_provider_name


def _merge_no_proxy_entries(existing_raw: str, exempted: list[str]) -> str:
    existing_no_proxy = [entry.strip() for entry in existing_raw.split(",") if entry.strip()]
    return ",".join(dict.fromkeys(existing_no_proxy + exempted))


def forwarded_env(role: str, agent_id: str, pin_workspace: bool, event_hub_mounted: bool = False) -> dict[str, str]:
    gh_token, _ = mounts.resolve_github_token()
    env_to_forward = _host_env()
    env_to_forward.pop(ENV_EVENT_HUB_SOCKET, None)
    if event_hub_mounted:
        env_to_forward[ENV_EVENT_HUB_SOCKET] = mounts.CONTAINER_EVENT_HUB_SOCKET
    env_to_forward[RESOLVED_MARKER] = "1"

    if gh_token:
        env_to_forward["GITHUB_TOKEN"] = gh_token

    claude_credential.pin_claude_credential(env_to_forward, agent_capabilities.credential_kind(agent_id))
    env_to_forward.update(budgets.stage_budget_handdown_env())
    _apply_workspace_pin(env_to_forward, pin_workspace)
    env_to_forward[SANDBOX_XDIST_AUTO_WORKERS_ENV] = xdist_auto_workers()

    norm_agent_id = local_llm.normalize_agent_id(agent_id)
    # why: explicit role parameter must override any HOLON_ROLE forwarded from the host environment.
    env_to_forward["HOLON_ROLE"] = role
    env_to_forward["HOLON_AGENT_ID"] = norm_agent_id
    # why: set HOLON_AGENT for planner/executor/reviewer/intent-creator containers (sandbox_executor, agent runners).
    if not env_to_forward.get("HOLON_AGENT", "").strip():
        env_to_forward["HOLON_AGENT"] = norm_agent_id
    # why: host already ran the readiness probe, so nested container invocations must not repeat it.
    env_to_forward["HOLON_SKIP_PREFLIGHT"] = "1"
    _default_local_pi_provider(env_to_forward, norm_agent_id)
    return env_to_forward


def _host_env() -> dict[str, str]:
    env_to_forward = {}
    for key, value in os.environ.items():
        is_forwarded_holon_key = key.startswith("HOLON_") and key not in RETIRED_ENV_VARS and key not in HOST_ONLY_KEYS
        if is_forwarded_holon_key or key == "GITHUB_TOKEN":
            env_to_forward[key] = value
    return env_to_forward


def exempt_local_hosts(local_config: dict, tr_envs: dict[str, str], proxy_owned: bool) -> None:
    # why: rewritten host-local endpoints point at the gateway and would otherwise be intercepted by the sidecar.
    local_hosts = local_llm_container.rewritten_local_hosts(local_config)
    if local_hosts and tr_envs.get("NO_PROXY"):
        exempted = list(local_hosts)
        proxy_url = tr_envs.get("HTTP_PROXY", "")
        if proxy_owned and local_llm.GATEWAY_HOST not in proxy_url:
            exempted.insert(0, local_llm.GATEWAY_HOST)
        joined = _merge_no_proxy_entries(tr_envs.get("NO_PROXY", ""), exempted)
        tr_envs["NO_PROXY"] = joined
        tr_envs["no_proxy"] = joined
        print(
            f"Note: host-local endpoint(s) {', '.join(local_hosts)} are exempt from token reduction "
            "(no interception, caching, or wire telemetry for that traffic).",
            file=sys.stderr,
        )
