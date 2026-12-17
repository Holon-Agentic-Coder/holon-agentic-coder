from __future__ import annotations

import argparse
import hmac
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from sandbox_executor.agent_defaults import MissingAgentRunnerError, canonical_agent_name, resolve_agent_runner
from sandbox_executor.env_resolve import env_value

logger = logging.getLogger(__name__)

AGENT_OPTION = "--agent"
SKIP_PREFLIGHT_OPTION = "--skip-preflight"
ALLOW_OVERLAP_OPTION = "--allow-overlap"
ENV_MAINTAINER_AUTH = "HOLON_MAINTAINER_AUTH"
ENV_MAINTAINER_AUTH_FILE = "HOLON_MAINTAINER_AUTH_FILE"
DEFAULT_TOKEN_FILE = "~/.holon/maintainer_auth"


@dataclass(frozen=True, slots=True)
class FlowAuthorisation:
    allowed: tuple[str, ...]
    refused: tuple[str, ...]

    def is_refused(self) -> bool:
        return bool(self.refused)


def token_file_path(environ: Mapping[str, str]) -> Path:
    override = env_value(ENV_MAINTAINER_AUTH_FILE, env=environ)
    reference = override if override and override.strip() else DEFAULT_TOKEN_FILE
    return Path(os.path.expanduser(reference))


def first_token_line(path: Path) -> str | None:
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return None
    lines = content.splitlines()
    return lines[0] if lines and lines[0] else None


def maintainer_authorised(environ: Mapping[str, str], token_file: Path) -> bool:
    token = env_value(ENV_MAINTAINER_AUTH, env=environ) or ""
    file_token = first_token_line(token_file)
    if not token or not file_token:
        return False
    # why: constant time so the comparison cannot be timed byte by byte by a probing caller.
    return hmac.compare_digest(token.encode("utf-8"), file_token.encode("utf-8"))


def default_agent_runner(environ: Mapping[str, str]) -> str | None:
    try:
        return resolve_agent_runner(None, environ, log=False).value
    except MissingAgentRunnerError:
        return None


def gated_options_present(args: argparse.Namespace, environ: Mapping[str, str]) -> tuple[str, ...]:
    gated: list[str] = []
    explicit_agent = getattr(args, "agent", None)
    if explicit_agent and explicit_agent.strip():
        default_runner = default_agent_runner(environ)
        if default_runner is not None and canonical_agent_name(explicit_agent) != default_runner:
            gated.append(AGENT_OPTION)
    if getattr(args, "skip_preflight", False):
        gated.append(SKIP_PREFLIGHT_OPTION)
    if getattr(args, "allow_overlap", False):
        gated.append(ALLOW_OVERLAP_OPTION)
    return tuple(gated)


def refuse_every_present_gated_option(args: argparse.Namespace) -> tuple[str, ...]:
    refused: list[str] = []
    if getattr(args, "agent", None):
        refused.append(AGENT_OPTION)
    if getattr(args, "skip_preflight", False):
        refused.append(SKIP_PREFLIGHT_OPTION)
    if getattr(args, "allow_overlap", False):
        refused.append(ALLOW_OVERLAP_OPTION)
    return tuple(refused)


def decide_gated_options(args: argparse.Namespace, environ: Mapping[str, str], token_file: Path) -> FlowAuthorisation:
    try:
        gated = gated_options_present(args, environ)
        authorised = maintainer_authorised(environ, token_file) if gated else False
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        # why: fail closed - a realistic evaluation error refuses every present gated option, never the token, and
        # why: anything stranger escapes to the CLI's own fail-closed handler, so the run still refuses.
        logger.error("Maintainer authorisation evaluation failed; refusing the gated flow options.")
        return FlowAuthorisation((), refuse_every_present_gated_option(args))
    outcome = "allowed" if authorised else "refused"
    for option in gated:
        logger.info("Gated option %s %s by maintainer authorisation.", option, outcome)
    return FlowAuthorisation(tuple(gated) if authorised else (), () if authorised else gated)
