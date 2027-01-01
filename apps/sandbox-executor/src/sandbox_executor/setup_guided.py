from __future__ import annotations

import getpass
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, MutableMapping
from dataclasses import dataclass
from pathlib import Path

from sandbox_executor.agent_defaults import (
    DEFAULT_MODELS,
    MissingAgentRunnerError,
    MissingModelError,
    Resolution,
    UnmappedAgentRunnerError,
    available_models_for,
    normalise_agent_id,
    resolve_agent_runner,
    resolve_model,
)
from sandbox_executor.claude_keychain import secret_store, store_token
from sandbox_executor.config_env import apply_to_environ, load_effective_config
from sandbox_executor.credential_source import NO_CREDENTIAL_SOURCE, runner_credential_source
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.github_token import CommandRunner, resolve_github_token
from sandbox_executor.runners import RUNNER_SPECS
from sandbox_executor.setup_env_file import update_user_env_file

_GH_LOGIN_CMD = ["gh", "auth", "login", "-h", "github.com", "-s", "workflow"]
_GH_LOGIN_DISPLAY = "gh auth login -h github.com -s workflow"


@dataclass(frozen=True)
class SetupIO:
    is_interactive: Callable[[], bool] | None = None
    read_line: Callable[[str], str] = input
    read_secret: Callable[[str], str] = getpass.getpass
    write_out: Callable[[str], object] = print
    run_gh_lookup: CommandRunner | None = None
    run_gh_login: Callable[[], subprocess.CompletedProcess[str]] | None = None
    which: Callable[[str], str | None] = shutil.which
    store_keychain_token: Callable[[str], bool] = store_token
    env_path: Path | None = None


def _effective_env(env: Mapping[str, str] | None, cwd: str | None) -> dict[str, str]:
    merged = dict(env) if env is not None else {}
    config = load_effective_config(env, cwd=cwd)
    apply_to_environ(config, merged)
    return merged


def _has_github_auth(env: Mapping[str, str], io: SetupIO, *, check_process_env: bool = False) -> bool:
    if check_process_env:
        if env.get("GITHUB_TOKEN"):
            return True
        token, _source = resolve_github_token(None, run=io.run_gh_lookup)
        return token is not None
    token, _source = resolve_github_token(env, run=io.run_gh_lookup)
    return token is not None


def _resolve_runner(
    explicit_agent: str | None, env: Mapping[str, str], *, check_process_env: bool = False
) -> Resolution | None:
    try:
        return resolve_agent_runner(explicit_agent, env, log=False)
    except MissingAgentRunnerError:
        if not check_process_env:
            return None
    except UnmappedAgentRunnerError as exc:
        raise CliRefusal(
            f"Error: {exc}\nName a supported runner with --agent or HOLON_AGENT, "
            "or build the images of every runner with --all."
        ) from exc
    try:
        return resolve_agent_runner(explicit_agent, None, log=False)
    except MissingAgentRunnerError:
        return None
    except UnmappedAgentRunnerError as exc:
        raise CliRefusal(
            f"Error: {exc}\nName a supported runner with --agent or HOLON_AGENT, "
            "or build the images of every runner with --all."
        ) from exc


def _has_valid_model(agent: str, env: Mapping[str, str]) -> bool:
    try:
        resolve_model(agent, None, env, log=False, validate=True)
    except MissingModelError:
        return False
    return True


def _has_runner_credential(agent: str, env: Mapping[str, str]) -> bool:
    if runner_credential_source(agent, env) != NO_CREDENTIAL_SOURCE:
        return True
    spec = RUNNER_SPECS[normalise_agent_id(agent)]
    return spec.check_credentials() is None


def _missing_credential_fix(norm_agent: str) -> str:
    spec = RUNNER_SPECS[norm_agent]
    if not spec.accepts_generic_agent_key:
        store = secret_store()
        return (
            f"- Runner credential for {norm_agent}: store the OAuth token in {store.name} "
            f"({store.store_command}) or set HOLON_AGENT_OAUTH_TOKEN in ~/.holon/.env."
        )
    alternatives: list[str] = []
    if spec.session_detection_paths:
        paths = ", ".join(spec.session_detection_paths)
        alternatives.append(f"configure an existing session ({paths})")
    if spec.supports_oss_mode:
        alternatives.append("enable OSS mode")
    if spec.supports_local_gateway:
        alternatives.append("enable local gateway with HOLON_LOCAL_LLM=1")
    extra = f", or {'; '.join(alternatives)}" if alternatives else ""
    return f"- Runner credential for {norm_agent}: set HOLON_AGENT_KEY in ~/.holon/.env{extra}."


def _collect_missing_fixes(
    explicit_agent: str | None, env: Mapping[str, str], io: SetupIO, *, check_process_env: bool = False
) -> tuple[Resolution | None, list[str]]:
    missing: list[str] = []
    if not _has_github_auth(env, io, check_process_env=check_process_env):
        missing.append(f"- GitHub authentication: run '{_GH_LOGIN_DISPLAY}' or set GITHUB_TOKEN in ~/.holon/.env.")
    runner = _resolve_runner(explicit_agent, env, check_process_env=check_process_env)
    if runner is None:
        missing.append(
            "- Agent runner (HOLON_AGENT): pass --agent <runner>, set HOLON_AGENT in ~/.holon/.env, "
            "or build all images with --all."
        )
        return None, missing
    norm_agent = normalise_agent_id(runner.value)
    if not _has_valid_model(runner.value, env):
        missing.append(
            f"- Model (HOLON_MODEL): set HOLON_MODEL in ~/.holon/.env "
            f"(run 'holon models --agent {norm_agent}' to list supported models)."
        )
    if not _has_runner_credential(runner.value, env):
        missing.append(_missing_credential_fix(norm_agent))
    return runner, missing


def _prompt_github_auth(
    working_env: dict[str, str], io: SetupIO, pending: dict[str, str], *, check_process_env: bool = False
) -> None:
    if io.which("gh"):
        answer = io.read_line(f"GitHub auth is missing. Run '{_GH_LOGIN_DISPLAY}' now? [Y/n]: ").strip().lower()
        if answer in ("", "y", "yes"):
            if io.run_gh_login is not None:
                io.run_gh_login()
            else:
                subprocess.run(_GH_LOGIN_CMD, check=False, text=True)
            if _has_github_auth(working_env, io, check_process_env=check_process_env):
                return
            io.write_out("GitHub CLI login did not produce a token; enter GITHUB_TOKEN instead.")
    token = io.read_secret("Enter GITHUB_TOKEN (input hidden): ").strip()
    if not token:
        raise CliRefusal("Error: GITHUB_TOKEN cannot be empty.")
    pending["GITHUB_TOKEN"] = token
    working_env["GITHUB_TOKEN"] = token


def _prompt_runner(working_env: dict[str, str], io: SetupIO, pending: dict[str, str]) -> str:
    supported = ", ".join(sorted(RUNNER_SPECS))
    io.write_out(f"Supported agent runners: {supported}")
    chosen = io.read_line("Select HOLON_AGENT: ").strip()
    if not chosen:
        raise CliRefusal("Error: HOLON_AGENT cannot be empty.")
    norm = normalise_agent_id(chosen)
    if norm not in RUNNER_SPECS:
        raise CliRefusal(f"Error: unsupported agent runner '{chosen}'. Supported runners: {supported}.")
    pending["HOLON_AGENT"] = norm
    working_env["HOLON_AGENT"] = norm
    return resolve_agent_runner(None, working_env, log=False).value


def _prompt_model(agent: str, working_env: dict[str, str], io: SetupIO, pending: dict[str, str]) -> None:
    norm_agent = normalise_agent_id(agent)
    models = available_models_for(agent)
    default_model = DEFAULT_MODELS.get(norm_agent)
    if models:
        io.write_out(f"Supported models for {norm_agent}: {', '.join(models)}")
    prompt = f"Select HOLON_MODEL [{default_model}]: " if default_model else "Select HOLON_MODEL: "
    chosen = io.read_line(prompt).strip() or (default_model or "")
    if not chosen:
        raise CliRefusal("Error: HOLON_MODEL cannot be empty.")
    try:
        resolved = resolve_model(agent, chosen, working_env, log=False, validate=True)
    except MissingModelError as exc:
        raise CliRefusal(f"Error: {exc}") from exc
    pending["HOLON_MODEL"] = resolved.value
    working_env["HOLON_MODEL"] = resolved.value


def _prompt_runner_credential(agent: str, working_env: dict[str, str], io: SetupIO, pending: dict[str, str]) -> None:
    norm_agent = normalise_agent_id(agent)
    spec = RUNNER_SPECS[norm_agent]
    if not spec.accepts_generic_agent_key:
        token = io.read_secret(f"Enter OAuth token for {norm_agent} (input hidden): ").strip()
        if not token:
            raise CliRefusal(f"Error: OAuth token for {norm_agent} cannot be empty.")
        if io.store_keychain_token(token):
            io.write_out(f"Stored {norm_agent} OAuth token in {secret_store().name}.")
            return
        pending["HOLON_AGENT_OAUTH_TOKEN"] = token
        working_env["HOLON_AGENT_OAUTH_TOKEN"] = token
        return
    token = io.read_secret(f"Enter HOLON_AGENT_KEY for {norm_agent} (input hidden): ").strip()
    if not token:
        raise CliRefusal("Error: HOLON_AGENT_KEY cannot be empty.")
    pending["HOLON_AGENT_KEY"] = token
    working_env["HOLON_AGENT_KEY"] = token


def _prompt_missing_items(
    explicit_agent: str | None,
    runner: Resolution | None,
    working_env: dict[str, str],
    io: SetupIO,
    *,
    check_process_env: bool = False,
) -> dict[str, str]:
    pending: dict[str, str] = {}
    try:
        if not _has_github_auth(working_env, io, check_process_env=check_process_env):
            _prompt_github_auth(working_env, io, pending, check_process_env=check_process_env)
        agent = runner.value if runner is not None else _prompt_runner(working_env, io, pending)
        if not _has_valid_model(agent, working_env):
            _prompt_model(agent, working_env, io, pending)
        if not _has_runner_credential(agent, working_env):
            _prompt_runner_credential(agent, working_env, io, pending)
    except (EOFError, KeyboardInterrupt) as exc:
        raise CliRefusal("Setup cancelled.") from exc
    return pending


def run_guided_setup(
    *,
    explicit_agent: str | None = None,
    environ: MutableMapping[str, str] | None = None,
    io: SetupIO | None = None,
    cwd: str | None = None,
) -> Path | None:
    setup_io = io or SetupIO()
    check_process_env = environ is None
    working_env = _effective_env(environ, cwd=cwd)
    runner, missing = _collect_missing_fixes(explicit_agent, working_env, setup_io, check_process_env=check_process_env)
    if not missing:
        return None
    interactive = (
        setup_io.is_interactive()
        if setup_io.is_interactive is not None
        else bool(sys.stdin.isatty() and sys.stdout.isatty())
    )
    if not interactive:
        raise CliRefusal(
            "Error: holon setup cannot prompt without an interactive terminal. Missing configuration:\n"
            + "\n".join(missing)
        )
    pending = _prompt_missing_items(explicit_agent, runner, working_env, setup_io, check_process_env=check_process_env)
    if not pending:
        return None
    written = update_user_env_file(pending, path=setup_io.env_path)
    if environ is not None:
        environ.update(pending)
    return written
