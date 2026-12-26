from __future__ import annotations

import os

from sandbox_executor.env_resolve import env_value
from sandbox_executor.runners.spec import ModelCapability, ReviewerPrivateState, RunnerSpec, SessionMountSpec

_CONTAINER_SESSION_PATH = "/home/holon/.codex"
_HOME_SESSION_PATH = "~/.codex"


def _oss_mode_enabled() -> bool:
    return env_value("HOLON_AGENT_OSS_MODE") in ("true", "1")


def _check_credentials(spec: RunnerSpec) -> str | None:
    if _oss_mode_enabled():
        return None
    has_session = os.path.exists(_CONTAINER_SESSION_PATH) or os.path.exists(os.path.expanduser(_HOME_SESSION_PATH))
    if has_session:
        return None
    return (
        "Error: Missing required credentials for agent 'codex'.\n"
        "Please set 'HOLON_AGENT_KEY', set 'HOLON_AGENT_OSS_MODE=true', "
        "or mount active credentials to '/home/holon/.codex'."
    )


SPEC = RunnerSpec(
    agent_id="codex",
    image="holon/agent-codex",
    default_model="gpt-5-codex",
    ticker=None,
    api_key_env_vars=("HOLON_AGENT_KEY",),
    credential_check=_check_credentials,
    model_capabilities=(
        ModelCapability(
            runner="codex-agent",
            canonical_model="gpt-5-codex",
            aliases=["codex"],
            effort_levels=[],
            fallback_tier="Secondary (Cloud/CLI)",
        ),
    ),
    provider_api_key_env_vars=("OPENAI_API_KEY", "CODEX_API_KEY"),
    session_detection_paths=(_HOME_SESSION_PATH, _CONTAINER_SESSION_PATH),
    harness_markers=(("CODEX_", "prefix"),),
    harness_marker_priority=30,
    non_marker_env_vars=frozenset({"CODEX_API_KEY", "CODEX_HOME"}),
    session_mount_specs=(SessionMountSpec(".codex", _CONTAINER_SESSION_PATH, writable_tmpfs_subdirs=("log", "cache")),),
    supports_oss_mode=True,
    long_thinking=True,
    turn_command_names=("codex",),
    # why: verified in the holon/agent-codex image: the codex Node wrapper spawns the native codex binary running the
    # why: model loop, so that direct child is the agent and only the CPU of tools it reaped counts as tool progress.
    wrapped_process_names=("codex",),
    reviewer_private_state=ReviewerPrivateState("CODEX_HOME", "~/.codex", ("auth.json", "config.toml")),
)
