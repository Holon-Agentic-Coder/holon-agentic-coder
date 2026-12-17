from __future__ import annotations

import argparse
import hmac
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from sandbox_executor.agent_defaults import resolve_agent_runner
from sandbox_executor.agent_id import normalise_agent_id

logger = logging.getLogger(__name__)

MAINTAINER_AUTH_ENV_VAR = "HOLON_MAINTAINER_AUTH"
MAINTAINER_AUTH_FILE_ENV_VAR = "HOLON_MAINTAINER_AUTH_FILE"
DEFAULT_TOKEN_PATH = "holon/maintainer_auth"

GATED_AGENT_OPTION = "--agent"
GATED_SKIP_PREFLIGHT_OPTION = "--skip-preflight"
GATED_ALLOW_OVERLAP_OPTION = "--allow-overlap"

_ALL_GATED_OPTIONS: tuple[str, ...] = (GATED_AGENT_OPTION, GATED_SKIP_PREFLIGHT_OPTION, GATED_ALLOW_OVERLAP_OPTION)


def _user_config_dir(environ: Mapping[str, str]) -> Path:
    xdg_config_home = (environ.get("XDG_CONFIG_HOME") or "").strip()
    if xdg_config_home:
        return Path(xdg_config_home).expanduser()
    home = (environ.get("HOME") or "").strip()
    return Path(home).expanduser() / ".config" if home else Path()


def maintainer_auth_token_path(environ: Mapping[str, str]) -> Path:
    # why: the path resolves per call from the injected mapping so a test's isolated HOME never touches the host.
    configured = (environ.get(MAINTAINER_AUTH_FILE_ENV_VAR) or "").strip()
    if configured:
        return Path(configured).expanduser()
    return _user_config_dir(environ) / DEFAULT_TOKEN_PATH


@dataclass(frozen=True)
class AuthorisationDecision:
    refused_options: tuple[str, ...]
    allowed_options: tuple[str, ...]

    @property
    def authorised(self) -> bool:
        return not self.refused_options


def default_agent_runner(environ: Mapping[str, str]) -> str | None:
    try:
        return resolve_agent_runner(None, environ, log=False).value
    except Exception:
        return None


def _flag_gates_agent(args: argparse.Namespace, default_runner: str | None) -> bool:
    flag = (getattr(args, "agent", None) or "").strip()
    if not flag or default_runner is None:
        return False
    return normalise_agent_id(flag) != normalise_agent_id(default_runner)


def _candidate_gated_options(args: argparse.Namespace, environ: Mapping[str, str]) -> tuple[str, ...]:
    candidates: list[str] = []
    if _flag_gates_agent(args, default_agent_runner(environ)):
        candidates.append(GATED_AGENT_OPTION)
    if getattr(args, "skip_preflight", False):
        candidates.append(GATED_SKIP_PREFLIGHT_OPTION)
    if getattr(args, "allow_overlap", False):
        candidates.append(GATED_ALLOW_OVERLAP_OPTION)
    return tuple(candidates)


def _environment_token(environ: Mapping[str, str]) -> str:
    token = environ.get(MAINTAINER_AUTH_ENV_VAR) or ""
    return token if token.strip() else ""


def _token_file_first_line(token_path: Path) -> str | None:
    try:
        lines = token_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    return lines[0] if lines else None


def _tokens_match(environment_token: str, file_token: str | None) -> bool:
    return bool(file_token) and hmac.compare_digest(
        environment_token.encode("utf-8"),
        file_token.encode("utf-8"),
    )


def _decide(candidates: tuple[str, ...], environ: Mapping[str, str], token_path: Path) -> AuthorisationDecision:
    try:
        environment_token = _environment_token(environ)
        if environment_token and _tokens_match(environment_token, _token_file_first_line(token_path)):
            return AuthorisationDecision((), candidates)
        return AuthorisationDecision(candidates, ())
    except Exception:
        return AuthorisationDecision(candidates, ())


def authorise_flow_run(args: argparse.Namespace, environ: Mapping[str, str], token_path: Path) -> AuthorisationDecision:
    try:
        candidates = _candidate_gated_options(args, environ)
    except Exception:
        return AuthorisationDecision(_ALL_GATED_OPTIONS, ())
    if not candidates:
        return AuthorisationDecision((), ())
    decision = _decide(candidates, environ, token_path)
    logger.info(
        "flow authorisation: allowed options: %s; refused options: %s",
        ", ".join(decision.allowed_options) or "none",
        ", ".join(decision.refused_options) or "none",
    )
    return decision


def refusal_message(decision: AuthorisationDecision) -> str:
    return (
        f"Error: {', '.join(decision.refused_options)} requires maintainer authorisation: set "
        f"{MAINTAINER_AUTH_ENV_VAR} to the token held in the first line of the file named by "
        f"{MAINTAINER_AUTH_FILE_ENV_VAR} (default: {DEFAULT_TOKEN_PATH} under the user config directory)."
    )


def acknowledgement_message(decision: AuthorisationDecision) -> str:
    return f"Maintainer authorisation granted for: {', '.join(decision.allowed_options)}."
