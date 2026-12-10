from __future__ import annotations

import contextlib
import functools
import logging
import os
import shutil
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from sandbox_executor import claude_token_migration, local_llm, preflight_cooldown, preflight_image_commit
from sandbox_executor.agent_defaults import AGENT_IMAGE_MAPPING, normalise_agent_id
from sandbox_executor.claude_credential import resolve_claude_credential_with_lookup
from sandbox_executor.config_env_keys import PREFLIGHT_DEFAULT_TIMEOUT_SECONDS as DEFAULT_TIMEOUT_SECONDS
from sandbox_executor.config_env_keys import PREFLIGHT_SKIP_ENV_VAR as SKIP_ENV_VAR
from sandbox_executor.config_env_keys import PREFLIGHT_TIMEOUT_ENV_VAR as TIMEOUT_ENV_VAR
from sandbox_executor.exit_errors import MissingAntigravitySessionError
from sandbox_executor.preflight_output import (
    _EXPECTED_REPLY_RE,
    _combine_streams,
    _should_retry_probe,
    classify_probe_output,
)
from sandbox_executor.preflight_probe_cmd import (
    _new_probe_container_name,
    _split_secret_env,
    _with_container_name,
    build_probe_docker_cmd,
)
from sandbox_executor.preflight_result import PreflightResult, PreflightStatus, redact_output

logger = logging.getLogger(__name__)

CLEANUP_TIMEOUT_SECONDS = 10.0
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_RETRY_DELAY_SECONDS = 2.0
_EXCERPT_CHARS = 800
_TRUTHY_ENV_VALUES = ("1", "true", "yes", "on")
_OSS_MODE_TRUTHY_VALUES = ("true", "1")
_DOCKER_RUN_ENV_FILE_INSERT_INDEX = 2
_STALE_IMAGE_HINT = (
    "Commit any edits under src, entrypoint or the Dockerfile, then rebuild the Holon images from this checkout "
    "(make build-images) so the runner image matches the host engine, "
    "or pass --skip-preflight (HOLON_SKIP_PREFLIGHT=1) to launch anyway."
)

_DECISIVE_TIMEOUT_STATUSES = (
    PreflightStatus.QUOTA_EXHAUSTED,
    PreflightStatus.NOT_LOGGED_IN,
    PreflightStatus.EXPIRED_KEY,
)

_HINTS: dict[PreflightStatus, str] = {
    PreflightStatus.OK: "",
    PreflightStatus.QUOTA_EXHAUSTED: (
        "The provider reports exhausted quota or a rate limit. Wait for the quota to reset, or choose another runner "
        "with --agent or HOLON_AGENT."
    ),
    PreflightStatus.NOT_LOGGED_IN: (
        "No usable credential reached the container. Set HOLON_AGENT_KEY, or initialise and mount the runner's session "
        "(see docs/executor/agent_credentials_requirements.md), or choose another runner with --agent or HOLON_AGENT."
    ),
    PreflightStatus.EXPIRED_KEY: (
        "The provider rejected the credential as invalid or expired. Renew HOLON_AGENT_KEY or re-authorise the "
        "mounted session."
    ),
    PreflightStatus.UNKNOWN: (
        "The probe failed for an unrecognised reason; check the output below. Check that the model name is valid "
        "for this runner (--model or HOLON_MODEL; run 'holon models' to inspect supported models) and that the image "
        "exists (make build). Use --skip-preflight to bypass this check."
    ),
}


def preflight_skipped_by_env(environ: Mapping[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    return str(env.get(SKIP_ENV_VAR, "")).strip().lower() in _TRUTHY_ENV_VALUES


def resolve_timeout(explicit: float | None = None, environ: Mapping[str, str] | None = None) -> float:
    if explicit is not None and explicit > 0:
        return float(explicit)
    env = os.environ if environ is None else environ
    try:
        value = float(env.get(TIMEOUT_ENV_VAR, ""))
    except ValueError:
        return DEFAULT_TIMEOUT_SECONDS
    return value if value > 0 else DEFAULT_TIMEOUT_SECONDS


def _import_legacy_claude_token(agent_id: str) -> None:
    if agent_id == "claude":
        claude_token_migration.migrate_legacy_token_file()


def _missing_credential_output(agent: str, agent_id: str, session_mounts: list[str]) -> str | None:
    if session_mounts:
        return None
    if agent_id == "claude":
        resolved, lookup = resolve_claude_credential_with_lookup()
        return None if resolved else claude_token_migration.claude_missing_credential_message(lookup)
    if os.getenv("HOLON_AGENT_KEY"):
        return None
    if agent_id == "codex" and os.getenv("HOLON_AGENT_OSS_MODE", "").lower() in _OSS_MODE_TRUTHY_VALUES:
        return None
    return f"No HOLON_AGENT_KEY is set and no session credentials for '{agent}' were found to mount."


def _result(  # noqa: PLR0913
    status: PreflightStatus,
    agent: str,
    model: str,
    image: str,
    exit_code: int | None = None,
    output: str = "",
    hint: str | None = None,
    skipped: bool = False,
) -> PreflightResult:
    excerpt = redact_output(output)[-_EXCERPT_CHARS:].strip()
    return PreflightResult(
        status=status,
        agent=agent,
        model=model,
        image=image,
        exit_code=exit_code,
        output_excerpt=excerpt,
        hint=_HINTS[status] if hint is None else hint,
        skipped=skipped,
    )


def _early_probe_result(agent: str, agent_id: str, model: str, image: str) -> PreflightResult | None:
    from sandbox_executor.agent_runner import runners

    if agent_id not in runners or agent_id not in AGENT_IMAGE_MAPPING:
        return _result(PreflightStatus.UNKNOWN, agent, model, image, hint=f"Unsupported agent runner '{agent}'.")
    if agent_id == "pi" and local_llm.local_llm_requested():
        return _result(
            PreflightStatus.OK,
            agent,
            model,
            image,
            hint="Probe skipped: host-local model mode has no provider quota or login to check.",
            skipped=True,
        )
    return preflight_cooldown.active_cooldown_result(agent, model, image)


def _real_docker_blocker(agent: str, model: str, image: str) -> PreflightResult | None:
    if not shutil.which("docker"):
        return _result(
            PreflightStatus.UNKNOWN, agent, model, image, hint="'docker' CLI command not found. Please install Docker."
        )
    return _stale_image_blocker(agent, model, image)


def _stale_image_blocker(agent: str, model: str, image: str) -> PreflightResult | None:
    check = preflight_image_commit.check_image_source_commit(image)
    if check is not None and check.stale:
        return _result(PreflightStatus.UNKNOWN, agent, model, image, output=check.describe(), hint=_STALE_IMAGE_HINT)
    return None


def _pre_runner_result(agent: str, agent_id: str, model: str, image: str, real_docker: bool) -> PreflightResult | None:
    early = _early_probe_result(agent, agent_id, model, image)
    if early is None and real_docker:
        return _real_docker_blocker(agent, model, image)
    # why: host-local pi mode skips the quota probe yet still launches the image, so a stale image must still block
    if early is not None and early.skipped and real_docker and shutil.which("docker"):
        return _stale_image_blocker(agent, model, image) or early
    return early


def run_preflight_probe(
    agent: str,
    model: str,
    timeout: float | None = None,
    runner_fn: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
) -> PreflightResult:
    run = runner_fn or subprocess.run
    agent_id = normalise_agent_id(agent)
    image = AGENT_IMAGE_MAPPING.get(agent_id, f"holon/agent-{agent_id}")
    limit = resolve_timeout(timeout)

    # why: an injected runner has no real image to inspect, so the image commit check runs only against real docker
    if pre_runner := _pre_runner_result(agent, agent_id, model, image, real_docker=runner_fn is None):
        return pre_runner

    from sandbox_executor.launcher import env_files, mounts

    try:
        session_mounts = mounts.get_agent_session_mounts(agent)
    except MissingAntigravitySessionError as missing_session:
        return _result(PreflightStatus.NOT_LOGGED_IN, agent, model, image, output=missing_session.message)
    _import_legacy_claude_token(agent_id)
    missing_credential = _missing_credential_output(agent, agent_id, session_mounts)
    if missing_credential is not None:
        return _result(
            PreflightStatus.NOT_LOGGED_IN,
            agent,
            model,
            image,
            output=missing_credential,
            hint=claude_token_migration.claude_not_logged_in_hint() if agent_id == "claude" else None,
        )

    container_name = _new_probe_container_name()
    docker_cmd, secret_env = build_probe_docker_cmd(agent, model, image, container_name, session_mounts)

    passthrough_env, file_env = _split_secret_env(secret_env)
    if passthrough_env:
        run = functools.partial(run, env={**os.environ, **passthrough_env})
    env_file: str | None = None
    if file_env:
        try:
            env_files.sweep_stale_env_files(env_files.env_file_dir())
            env_file = env_files.write_env_file(file_env)
        except (ValueError, OSError) as exc:
            return _result(PreflightStatus.UNKNOWN, agent, model, image, output=str(exc))
        docker_cmd[_DOCKER_RUN_ENV_FILE_INSERT_INDEX:_DOCKER_RUN_ENV_FILE_INSERT_INDEX] = ["--env-file", env_file]
    target = _ProbeTarget(agent=agent, model=model, image=image, limit=limit)
    try:
        result = _run_probe_with_retries(run, docker_cmd, target, max_attempts)
        preflight_cooldown.sync_cooldown_for_result(result)
        return result
    finally:
        if env_file:
            with contextlib.suppress(FileNotFoundError):
                os.remove(env_file)


@dataclass(frozen=True)
class _ProbeTarget:
    agent: str
    model: str
    image: str
    limit: float


def _run_probe_with_retries(
    run: Callable[..., subprocess.CompletedProcess[str]],
    docker_cmd: list[str],
    target: _ProbeTarget,
    max_attempts: int,
) -> PreflightResult:
    attempts = max(1, max_attempts)
    not_logged_in_retries = 0
    for attempt in range(1, attempts):
        container_name = _new_probe_container_name()
        attempt_cmd = _with_container_name(docker_cmd, container_name)
        result = _run_probe(run, attempt_cmd, container_name, target)
        if not _should_retry_probe(result, not_logged_in_retries):
            return result
        if result.status is PreflightStatus.NOT_LOGGED_IN:
            not_logged_in_retries += 1
        logger.warning(
            "Pre-flight probe for %s (%s) returned transient %s on attempt %d/%d; retrying in %gs.",
            target.agent,
            target.model,
            result.status.name,
            attempt,
            attempts,
            DEFAULT_RETRY_DELAY_SECONDS,
        )
        if DEFAULT_RETRY_DELAY_SECONDS > 0:
            time.sleep(DEFAULT_RETRY_DELAY_SECONDS)
    container_name = _new_probe_container_name()
    return _run_probe(run, _with_container_name(docker_cmd, container_name), container_name, target)


def _remove_timed_out_container(
    run: Callable[..., subprocess.CompletedProcess[str]],
    container_name: str,
) -> None:
    try:
        run(
            ["docker", "rm", "-f", container_name],
            capture_output=True,
            text=True,
            timeout=CLEANUP_TIMEOUT_SECONDS,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as cleanup_exc:
        logger.warning("Could not remove pre-flight container %s: %s", container_name, cleanup_exc)


def _handle_probe_timeout(
    run: Callable[..., subprocess.CompletedProcess[str]],
    container_name: str,
    target: _ProbeTarget,
    exc: subprocess.TimeoutExpired,
) -> PreflightResult:
    _remove_timed_out_container(run, container_name)

    partial = _combine_streams(exc.stdout, exc.stderr)
    if _EXPECTED_REPLY_RE.search(partial):
        logger.warning(
            "Pre-flight probe for %s (%s) received the expected OK reply, but container exit timed out after %gs "
            "(slow exit).",
            target.agent,
            target.model,
            target.limit,
        )
        return _result(
            PreflightStatus.OK,
            target.agent,
            target.model,
            target.image,
            exit_code=None,
            output=partial,
            hint=(f"Expected OK reply was received, but container exit timed out after {target.limit:g}s (slow exit)."),
        )

    classified = classify_probe_output(None, partial)
    if classified in _DECISIVE_TIMEOUT_STATUSES:
        return _result(classified, target.agent, target.model, target.image, exit_code=None, output=partial)

    if partial.strip():
        return _result(
            PreflightStatus.UNKNOWN,
            target.agent,
            target.model,
            target.image,
            exit_code=None,
            output=partial,
            hint=(
                f"The probe timed out after {target.limit:g}s after capturing output. "
                f"Inspect the output below or raise {TIMEOUT_ENV_VAR}."
            ),
        )

    return _result(
        PreflightStatus.UNKNOWN,
        target.agent,
        target.model,
        target.image,
        exit_code=None,
        output=partial,
        hint=(
            f"The probe did not finish within {target.limit:g}s; the runner may be waiting on an interactive login. "
            f"Initialise the session interactively or raise {TIMEOUT_ENV_VAR}."
        ),
    )


def _run_probe(
    run: Callable[..., subprocess.CompletedProcess[str]],
    docker_cmd: list[str],
    container_name: str,
    target: _ProbeTarget,
) -> PreflightResult:
    try:
        proc = run(
            docker_cmd, capture_output=True, text=True, timeout=target.limit, check=False, stdin=subprocess.DEVNULL
        )
    except subprocess.TimeoutExpired as exc:
        return _handle_probe_timeout(run, container_name, target, exc)
    except OSError as exc:
        return _result(PreflightStatus.UNKNOWN, target.agent, target.model, target.image, output=str(exc))

    output = _combine_streams(proc.stdout, proc.stderr)
    status = classify_probe_output(proc.returncode, output)
    return _result(status, target.agent, target.model, target.image, exit_code=proc.returncode, output=output)
