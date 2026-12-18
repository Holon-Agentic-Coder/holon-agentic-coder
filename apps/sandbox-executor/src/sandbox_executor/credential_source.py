from __future__ import annotations

import os
from collections.abc import Mapping
from typing import cast

from sandbox_executor import claude_credential, local_llm
from sandbox_executor.config_env_keys import MAINTAINER_AUTH_ENV_VAR
from sandbox_executor.env_resolve import env_value
from sandbox_executor.flow_authorisation import maintainer_token_file

CLAUDE_AGENT = "claude"
HOLON_AGENT_KEY_ENV_VAR = "HOLON_AGENT_KEY"
NO_CREDENTIAL_SOURCE = "none"


def runner_credential_source(agent: str, env: Mapping[str, str] | None = None) -> str:
    if local_llm.normalize_agent_id(agent) == CLAUDE_AGENT:
        resolved, _lookup = claude_credential.resolve_claude_credential_with_lookup(env)
        return resolved[0] if resolved else NO_CREDENTIAL_SOURCE
    if (env_value(HOLON_AGENT_KEY_ENV_VAR, "", env=env) or "").strip():
        return HOLON_AGENT_KEY_ENV_VAR
    return NO_CREDENTIAL_SOURCE


def maintainer_authorisation_source(env: Mapping[str, str] | None = None) -> dict[str, object]:
    token_file = maintainer_token_file(env if env is not None else os.environ)
    return {
        "env_var": MAINTAINER_AUTH_ENV_VAR,
        "env_var_set": bool(env_value(MAINTAINER_AUTH_ENV_VAR, "", env=env)),
        "token_file": str(token_file),
        "token_file_present": os.path.isfile(str(token_file)),
    }


def credential_sources(agent: str, env: Mapping[str, str] | None = None) -> dict[str, object]:
    return {
        "runner": {"agent": agent, "source": runner_credential_source(agent, env)},
        "maintainer_authorisation": maintainer_authorisation_source(env),
    }


def credential_source_lines(sources: dict[str, object]) -> list[str]:
    runner = cast(dict[str, object], sources["runner"])
    maintainer = cast(dict[str, object], sources["maintainer_authorisation"])
    return [
        f"credential source: runner={runner['agent']} source={runner['source']}",
        (
            f"credential source: maintainer_authorisation env_var={maintainer['env_var']} "
            f"({'set' if maintainer['env_var_set'] else 'unset'}) "
            f"token_file={maintainer['token_file']} "
            f"({'present' if maintainer['token_file_present'] else 'missing'})"
        ),
    ]
