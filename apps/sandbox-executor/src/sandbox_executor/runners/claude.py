from __future__ import annotations

import os
from collections.abc import Mapping

from sandbox_executor import claude_keychain, claude_token_migration
from sandbox_executor.claude_credential import (
    CLAUDE_CREDENTIAL_ENV_NAMES,
    CLAUDE_CREDENTIAL_KIND,
    resolve_claude_credential,
)
from sandbox_executor.runners.claude_models import discover_claude_models
from sandbox_executor.runners.spec import (
    ModelCapability,
    ReviewerPrivateState,
    RunnerSpec,
    SessionMountSpec,
)

_CONTAINER_SESSION_PATH = "/home/holon/.config/claude"
_HOME_SESSION_PATH = "~/.config/claude"
_SESSION_PATHS = (_CONTAINER_SESSION_PATH, _HOME_SESSION_PATH)


def _check_credentials(spec: RunnerSpec) -> str | None:
    if any(os.path.exists(p) or os.path.exists(os.path.expanduser(p)) for p in _SESSION_PATHS):
        return None
    return (
        "Error: Missing required credentials for agent 'claude'.\n"
        "Please store a token or API key from 'claude setup-token' in the host's OS keychain "
        f"({claude_keychain.store_commands_text()}), set 'CLAUDE_CODE_OAUTH_TOKEN' (sk-ant-oat...) or "
        "'ANTHROPIC_API_KEY' (sk-ant-api...), or mount a session. 'HOLON_AGENT_KEY' is not used for claude."
    )


def _has_claude_api_key(env: Mapping[str, str]) -> bool:
    return resolve_claude_credential(env) is not None


SPEC = RunnerSpec(
    agent_id="claude",
    image="holon/agent-claude",
    default_model="claude-opus-5-5",
    ticker="CLA",
    api_key_env_vars=tuple(CLAUDE_CREDENTIAL_ENV_NAMES),
    credential_check=_check_credentials,
    model_capabilities=tuple(
        ModelCapability(
            runner="claude-agent",
            canonical_model=canonical_model,
            aliases=aliases,
            effort_levels=[],
            fallback_tier="Primary (Cloud/CLI)",
        )
        for canonical_model, aliases in (
            ("claude-fable-5-2", ["fable", "claude-fable"]),
            ("claude-opus-5-6", ["opus", "claude-opus"]),
            ("claude-opus-5-5", []),
            ("claude-sonnet-4-6", ["sonnet", "claude-sonnet"]),
            ("claude-haiku-4-5", ["haiku", "claude-haiku"]),
        )
    ),
    model_discovery_hook=discover_claude_models,
    accepts_generic_agent_key=False,
    api_key_detector=_has_claude_api_key,
    session_detection_paths=(_HOME_SESSION_PATH, "~/.claude", _CONTAINER_SESSION_PATH),
    harness_markers=(("CLAUDECODE", "exact"), ("CLAUDE_CODE_ENTRYPOINT", "exact")),
    harness_marker_priority=20,
    session_mount_specs=(SessionMountSpec(".config/claude", _CONTAINER_SESSION_PATH),),
    quota_fallback_ladder=(
        "claude-fable-5-2",
        "claude-opus-5-6",
        "claude-opus-5-5",
        "claude-sonnet-4-6",
        "claude-haiku-4-5",
    ),
    credential_kind=CLAUDE_CREDENTIAL_KIND,
    legacy_token_migrator=claude_token_migration.migrate_legacy_token_file,
    not_logged_in_hint_provider=claude_token_migration.claude_not_logged_in_hint,
    turn_command_names=("claude",),
    # why: claude saves a refreshed login by renaming a file over the old one, which would replace a link, so it is
    # why: pointed at the shared login instead.
    reviewer_private_state=ReviewerPrivateState(
        "CLAUDE_CONFIG_DIR",
        "~/.claude",
        ("settings.json",),
        temp_variable="CLAUDE_CODE_TMPDIR",
        login_variable="CLAUDE_SECURESTORAGE_CONFIG_DIR",
    ),
)
