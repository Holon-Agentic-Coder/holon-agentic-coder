from __future__ import annotations

import argparse
import hmac
import logging
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from sandbox_executor.agent_defaults import (
    MissingAgentRunnerError,
    UnmappedAgentRunnerError,
    canonical_agent_name,
    resolve_agent_runner,
)
from sandbox_executor.config_env_keys import MAINTAINER_AUTH_ENV_VAR, MAINTAINER_AUTH_FILE_ENV_VAR
from sandbox_executor.env_resolve import env_value

logger = logging.getLogger(__name__)

AGENT_OPTION = "--agent"
SKIP_PREFLIGHT_OPTION = "--skip-preflight"
ALLOW_OVERLAP_OPTION = "--allow-overlap"

AUTHORISATION_RECORD_ATTRIBUTE: str = "authorisation_record"

_DEFAULT_TOKEN_FILE = Path("holon") / "maintainer_auth"
# why: bounds the memory one read takes when the path names something that is not a token file.
_TOKEN_LINE_BYTE_CAP = 4096


@dataclass(frozen=True)
class FlowAuthorisation:
    gated: tuple[str, ...]
    allowed: bool


def _names_non_default_runner(agent_flag: str | None, env: Mapping[str, str]) -> bool:
    if not (agent_flag and agent_flag.strip()):
        return False
    try:
        default_runner = resolve_agent_runner(None, env, log=False)
    except (MissingAgentRunnerError, UnmappedAgentRunnerError):
        # why: with no default runner the flag is the only source of one, so it switches nothing.
        return False
    return canonical_agent_name(agent_flag) != canonical_agent_name(default_runner.value)


def gated_options(args: argparse.Namespace, env: Mapping[str, str]) -> tuple[str, ...]:
    is_gated = {
        AGENT_OPTION: _names_non_default_runner(getattr(args, "agent", None), env),
        SKIP_PREFLIGHT_OPTION: bool(getattr(args, "skip_preflight", False)),
        ALLOW_OVERLAP_OPTION: bool(getattr(args, "allow_overlap", False)),
    }
    return tuple(option for option, gated in is_gated.items() if gated)


def maintainer_token_file(env: Mapping[str, str]) -> Path:
    configured_file = env_value(MAINTAINER_AUTH_FILE_ENV_VAR, "", env=env)
    if configured_file.strip():
        return Path(os.path.expanduser(configured_file))
    xdg_config_home = env.get("XDG_CONFIG_HOME", "")
    config_dir = Path(xdg_config_home) if os.path.isabs(xdg_config_home) else Path(os.path.expanduser("~")) / ".config"
    return config_dir / _DEFAULT_TOKEN_FILE


def _expected_token(token_file: Path) -> bytes | None:
    try:
        with open(token_file, "rb") as token_stream:
            first_line = token_stream.readline(_TOKEN_LINE_BYTE_CAP)
    except OSError:
        return None
    first_line_was_cut = len(first_line) == _TOKEN_LINE_BYTE_CAP and not first_line.endswith(b"\n")
    return None if first_line_was_cut else first_line.removesuffix(b"\n").removesuffix(b"\r")


def _presented_token(env: Mapping[str, str]) -> bytes | None:
    presented = env_value(MAINTAINER_AUTH_ENV_VAR, "", env=env)
    try:
        # why: surrogateescape restores the exact bytes of a process environment value that is not valid UTF-8.
        return presented.encode("utf-8", "surrogateescape") if presented.strip() else None
    except UnicodeEncodeError:
        return None


def _presented_token_matches_file(env: Mapping[str, str], token_file: Path) -> bool:
    presented = _presented_token(env)
    if presented is None:
        return False
    expected = _expected_token(token_file)
    if expected is None or not expected.strip():
        return False
    return hmac.compare_digest(presented, expected)


def maintainer_authorised(env: Mapping[str, str] | None = None) -> bool:
    source_env = os.environ if env is None else env
    return _presented_token_matches_file(source_env, maintainer_token_file(source_env))


def authorise(args: argparse.Namespace, env: Mapping[str, str], token_file: Path) -> FlowAuthorisation:
    gated = gated_options(args, env)
    if not gated:
        return FlowAuthorisation(gated=(), allowed=True)
    return FlowAuthorisation(gated=gated, allowed=_presented_token_matches_file(env, token_file))


def authorisation_record(decision: FlowAuthorisation, token_file: Path) -> dict[str, object]:
    return {
        "decision": "allowed" if decision.allowed else "refused",
        "gated": list(decision.gated),
        "credential_source": {"env_var": MAINTAINER_AUTH_ENV_VAR, "token_file": str(token_file)},
    }


def authorise_flow_run(args: argparse.Namespace, env: Mapping[str, str] | None = None) -> bool:
    source_env = os.environ if env is None else env
    token_file = maintainer_token_file(source_env)
    decision = authorise(args, source_env, token_file)
    if not decision.gated:
        return True
    setattr(args, AUTHORISATION_RECORD_ATTRIBUTE, authorisation_record(decision, token_file))
    options = ", ".join(decision.gated)
    logger.debug("Maintainer authorisation %s for %s", "allowed" if decision.allowed else "refused", options)
    if decision.allowed:
        print(f"Maintainer authorisation accepted for {options}.", file=sys.stderr)
    else:
        print(
            f"Error: {options} requires maintainer authorisation. Set {MAINTAINER_AUTH_ENV_VAR} to the first line "
            f"of the token file {token_file}; set {MAINTAINER_AUTH_FILE_ENV_VAR} to name another token file.",
            file=sys.stderr,
        )
    return decision.allowed
