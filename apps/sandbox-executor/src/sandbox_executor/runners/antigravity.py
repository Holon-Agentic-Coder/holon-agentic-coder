from __future__ import annotations

import contextlib
import os
import re
import shutil
import signal
import subprocess
import sys
from typing import NoReturn

from sandbox_executor.exit_errors import MissingAntigravitySessionError
from sandbox_executor.runners.spec import VALID_EFFORT_LEVELS, ModelCapability, RunnerSpec, has_api_key

_ANTIGRAVITY_CLI_CONTAINER_DIR = "/home/holon/.gemini/antigravity-cli"
_CONTAINER_GEMINI_PATHS = (_ANTIGRAVITY_CLI_CONTAINER_DIR, "/home/holon/.gemini")
_HOME_GEMINI_PATHS = ("~/.gemini/antigravity-cli", "~/.gemini")
_HOME_DEDICATED_SESSION_PATH = "~/.holon/sessions/antigravity"
_SESSION_PATHS = (*_CONTAINER_GEMINI_PATHS, "/home/holon/.config/gcloud")
_HOME_SESSION_PATHS = (*_HOME_GEMINI_PATHS, "~/.config/gcloud", _HOME_DEDICATED_SESSION_PATH)
# why: auth status reporting never counted gcloud config as an antigravity session, unlike the credential check.
_SESSION_DETECTION_PATHS = (*_HOME_GEMINI_PATHS, _HOME_DEDICATED_SESSION_PATH, *_CONTAINER_GEMINI_PATHS)

ANTIGRAVITY_WRITABLE_TMPFS: tuple[str, ...] = (
    "/home/holon/.gemini/config:uid=1000,gid=1000",
    f"{_ANTIGRAVITY_CLI_CONTAINER_DIR}/log:uid=1000,gid=1000",
    f"{_ANTIGRAVITY_CLI_CONTAINER_DIR}/cache:uid=1000,gid=1000",
    f"{_ANTIGRAVITY_CLI_CONTAINER_DIR}/brain:uid=1000,gid=1000",
    f"{_ANTIGRAVITY_CLI_CONTAINER_DIR}/conversations:uid=1000,gid=1000",
)


def _check_credentials(spec: RunnerSpec) -> str | None:
    has_session = any(os.path.exists(p) for p in _SESSION_PATHS) or any(
        os.path.exists(os.path.expanduser(p)) for p in _HOME_SESSION_PATHS
    )
    if has_api_key(spec) or has_session:
        return None
    return (
        "Error: Missing required API credentials for agent 'antigravity'.\n"
        "Please set 'HOLON_AGENT_KEY' or mount active session to '/home/holon/.gemini'."
    )


def antigravity_session_mounts(source: str) -> list[str]:
    mounts = ["-v", f"{source}:{_ANTIGRAVITY_CLI_CONTAINER_DIR}:ro"]
    for spec in ANTIGRAVITY_WRITABLE_TMPFS:
        mounts.extend(["--tmpfs", spec])
    return mounts


def _refuse_missing_macos_antigravity_session(dedicated_session: str) -> NoReturn:
    raise MissingAntigravitySessionError(
        "Error: Missing Antigravity sandbox session directory on macOS.\n"
        f"The session directory '{dedicated_session}' does not exist.\n\n"
        "Please initialise the Antigravity session in an interactive TTY by running:\n\n"
        f"  mkdir -p {dedicated_session}\n"
        "  docker run -it "
        f"-v {dedicated_session}:/home/holon/.gemini/antigravity-cli:rw holon/agent-antigravity agy\n\n"
        "After completing interactive authentication, rerun this command."
    )


def _session_mounts(home: str) -> list[str]:
    dedicated_session = os.getenv(
        "HOLON_ANTIGRAVITY_SESSION_DIR",
        os.path.join(home, ".holon", "sessions", "antigravity"),
    )
    has_key = bool(os.getenv("HOLON_AGENT_KEY"))

    if os.path.exists(dedicated_session):
        return antigravity_session_mounts(dedicated_session)

    if sys.platform == "darwin" and not has_key:
        _refuse_missing_macos_antigravity_session(dedicated_session)

    host_agy_cli = os.path.join(home, ".gemini", "antigravity-cli")
    if os.path.exists(host_agy_cli):
        return antigravity_session_mounts(host_agy_cli)

    return []


_ANTIGRAVITY_EFFORT_LEVELS: tuple[str, ...] = (*VALID_EFFORT_LEVELS, "xhigh")
_AGY_MODELS_TIMEOUT_SECONDS = 15.0
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_MODEL_ID_RE = re.compile(r"^[a-z][a-z0-9]*(?:[.-][a-z0-9]+)+$")
_ANTIGRAVITY_FAMILY_ALIASES: dict[str, tuple[str, ...]] = {
    "gemini-4-neon": ("neon",),
    "gemini-4-argon": ("argon",),
    "gemini-4-carbon": ("carbon",),
    "gemini-4-hydrogen": ("hydrogen",),
}


def _split_effort_suffix(model_id: str) -> tuple[str, str | None]:
    for level in _ANTIGRAVITY_EFFORT_LEVELS:
        suffix = f"-{level}"
        if model_id.endswith(suffix):
            return model_id[: -len(suffix)], level
    return model_id, None


def _find_model_capability(model_name: str) -> ModelCapability | None:
    normalized = model_name.strip().lower()
    if not normalized:
        return None
    base, _ = _split_effort_suffix(normalized)
    candidates = {normalized, base}
    for capability in SPEC.discovered_models():
        if capability.canonical_model.lower() in candidates or any(
            alias.lower() in candidates for alias in capability.aliases
        ):
            return capability
    return None


def supports_effort(model_name: str, effort: str | None) -> bool:
    normalized_effort = effort.strip().lower() if effort else ""
    if not normalized_effort:
        return False
    capability = _find_model_capability(model_name)
    if capability is None:
        return True
    return bool(capability.effort_levels) and normalized_effort in capability.effort_levels


def _coordinate_gemini_effort(canonical: str, effort: str | None) -> tuple[str, str | None]:
    capability = _find_model_capability(canonical)
    if capability is not None and not capability.effort_levels:
        return canonical, None

    eff = effort.strip().lower() if effort and effort.strip() else None
    base, inferred_effort = _split_effort_suffix(canonical)

    if eff in _ANTIGRAVITY_EFFORT_LEVELS:
        return f"{base}-{eff}", eff
    if inferred_effort:
        return canonical, inferred_effort
    return canonical, None


def _kill_process_group(proc: subprocess.Popen[str]) -> None:
    # why: a non-positive pid would signal the caller's own process group instead of the child.
    if proc.pid > 0:
        with contextlib.suppress(ProcessLookupError, OSError):
            os.killpg(proc.pid, signal.SIGKILL)


def _run_agy_models_output() -> str | None:
    if not shutil.which("agy"):
        return None
    try:
        proc = subprocess.Popen(
            ["agy", "models"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
    except OSError:
        return None
    try:
        stdout, _ = proc.communicate(timeout=_AGY_MODELS_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        _kill_process_group(proc)
        proc.communicate()
        return None
    if proc.returncode != 0:
        return None
    return stdout


def _extract_model_token(line: str) -> str | None:
    cleaned = _ANSI_ESCAPE_RE.sub("", line.rsplit("\r", 1)[-1]).strip()
    if not cleaned:
        return None
    token = cleaned.split()[0]
    if not _MODEL_ID_RE.match(token):
        return None
    return token


def _parse_agy_models_output(output: str) -> tuple[ModelCapability, ...]:
    grouped_efforts: dict[str, list[str]] = {}
    for line in output.replace("\r\n", "\n").split("\n"):
        token = _extract_model_token(line)
        if token is None:
            continue
        base, effort = _split_effort_suffix(token)
        efforts = grouped_efforts.setdefault(base, [])
        if effort is not None and effort not in efforts:
            efforts.append(effort)

    capabilities: list[ModelCapability] = []
    for base, efforts in grouped_efforts.items():
        ordered_efforts = [level for level in _ANTIGRAVITY_EFFORT_LEVELS if level in efforts]
        aliases = list(_ANTIGRAVITY_FAMILY_ALIASES.get(base, ()))
        capabilities.append(
            ModelCapability(
                runner="antigravity-agent",
                canonical_model=base,
                aliases=aliases,
                effort_levels=ordered_efforts,
                fallback_tier="Primary (Cloud/CLI)",
            )
        )
    return tuple(capabilities)


_DISCOVERY_CACHE: list[tuple[ModelCapability, ...]] = []


def _cached_discovered_models() -> tuple[ModelCapability, ...]:
    if not _DISCOVERY_CACHE:
        output = _run_agy_models_output()
        _DISCOVERY_CACHE.append(_parse_agy_models_output(output) if output else ())
    return _DISCOVERY_CACHE[0]


def _discover_antigravity_models(spec: RunnerSpec) -> tuple[ModelCapability, ...]:
    discovered = _cached_discovered_models()
    if not discovered:
        return spec.model_capabilities
    merged: dict[str, ModelCapability] = {cap.canonical_model: cap for cap in discovered}
    for fallback in spec.model_capabilities:
        merged.setdefault(fallback.canonical_model, fallback)
    return tuple(merged.values())


def _reported_antigravity_model_bases(_spec: RunnerSpec) -> frozenset[str]:
    return frozenset(capability.canonical_model for capability in _cached_discovered_models())


def _gemini_capability(
    canonical_model: str,
    alias: str,
    effort_levels: tuple[str, ...] = VALID_EFFORT_LEVELS,
) -> ModelCapability:
    return ModelCapability(
        runner="antigravity-agent",
        canonical_model=canonical_model,
        aliases=[alias],
        effort_levels=list(effort_levels),
        fallback_tier="Primary (Cloud/CLI)",
    )


SPEC = RunnerSpec(
    agent_id="antigravity",
    image="holon/agent-antigravity",
    default_model="gemini-3.8-flash-medium",
    ticker="ANA",
    api_key_env_vars=("HOLON_AGENT_KEY",),
    credential_check=_check_credentials,
    model_capabilities=(
        _gemini_capability("gemini-4-neon", "neon", _ANTIGRAVITY_EFFORT_LEVELS),
        _gemini_capability("gemini-4-argon", "argon", ()),
        _gemini_capability("gemini-4-carbon", "carbon"),
        _gemini_capability("gemini-4-hydrogen", "hydrogen", _ANTIGRAVITY_EFFORT_LEVELS),
        _gemini_capability("gemini-3.8-flash", "flash"),
        _gemini_capability("gemini-3.8-flash-medium", "flash-medium"),
        _gemini_capability("gemini-3.8-flash-high", "flash-high"),
    ),
    model_normalizer=_coordinate_gemini_effort,
    model_discovery_hook=_discover_antigravity_models,
    reported_models_hook=_reported_antigravity_model_bases,
    provider_api_key_env_vars=("AGY_USER_TOKEN", "GOOGLE_API_KEY", "GEMINI_API_KEY"),
    session_detection_paths=_SESSION_DETECTION_PATHS,
    harness_markers=(("AGY_", "prefix"), ("ANTIGRAVITY_", "prefix")),
    harness_marker_priority=50,
    non_marker_env_vars=frozenset({"AGY_USER_TOKEN", "GOOGLE_API_KEY"}),
    session_mounts_builder=_session_mounts,
    quota_fallback_ladder=("gemini-4-neon", "gemini-4-carbon", "gemini-4-hydrogen"),
)
