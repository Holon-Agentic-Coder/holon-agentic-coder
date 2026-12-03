from __future__ import annotations

import functools
import os
import re
import shutil
import signal
import subprocess
import sys

from sandbox_executor.runners.spec import VALID_EFFORT_LEVELS, ModelCapability, RunnerSpec, has_api_key

# why: discovery runs while agent_defaults is imported, so each credentialed CLI start pays this bound if agy is slow.
_AGY_MODELS_TIMEOUT_SECONDS = 5
_GEMINI_MODEL_ID = re.compile(r"gemini-[a-z0-9][a-z0-9.\-]*", re.IGNORECASE)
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


def _abort_missing_macos_antigravity_session(dedicated_session: str) -> None:
    print(
        "Error: Missing Antigravity sandbox session directory on macOS.\n"
        f"The session directory '{dedicated_session}' does not exist.\n\n"
        "Please initialise the Antigravity session in an interactive TTY by running:\n\n"
        f"  mkdir -p {dedicated_session}\n"
        "  docker run -it "
        f"-v {dedicated_session}:/home/holon/.gemini/antigravity-cli:rw holon/agent-antigravity agy\n\n"
        "After completing interactive authentication, rerun this command.",
        file=sys.stderr,
    )
    sys.exit(1)


def _session_mounts(home: str) -> list[str]:
    dedicated_session = os.getenv(
        "HOLON_ANTIGRAVITY_SESSION_DIR",
        os.path.join(home, ".holon", "sessions", "antigravity"),
    )
    has_key = bool(os.getenv("HOLON_AGENT_KEY"))

    if os.path.exists(dedicated_session):
        return antigravity_session_mounts(dedicated_session)

    if sys.platform == "darwin" and not has_key:
        _abort_missing_macos_antigravity_session(dedicated_session)

    host_agy_cli = os.path.join(home, ".gemini", "antigravity-cli")
    if os.path.exists(host_agy_cli):
        return antigravity_session_mounts(host_agy_cli)

    return []


def _requested_effort(effort: str | None) -> str | None:
    requested = (effort or "").strip().lower()
    return requested if requested in VALID_EFFORT_LEVELS else None


def _split_effort_suffix(model: str) -> tuple[str, str | None]:
    for level in VALID_EFFORT_LEVELS:
        suffix = f"-{level}"
        if model.endswith(suffix):
            return model[: -len(suffix)], level
    return model, None


def _coordinate_gemini_effort(canonical: str, effort: str | None) -> tuple[str, str | None]:
    base, suffix_level = _split_effort_suffix(canonical)
    requested = _requested_effort(effort)
    if requested is not None:
        return f"{base}-{requested}", requested
    return canonical, suffix_level


def _gemini_capability(canonical_model: str, *aliases: str) -> ModelCapability:
    return ModelCapability(
        runner="antigravity-agent",
        canonical_model=canonical_model,
        aliases=list(aliases),
        effort_levels=list(VALID_EFFORT_LEVELS),
        fallback_tier="Primary (Cloud/CLI)",
    )


def _listed_gemini_model_ids(listing: str) -> tuple[str, ...]:
    first_tokens = (line.split()[0].lower() for line in listing.splitlines() if line.split())
    return tuple(dict.fromkeys(token for token in first_tokens if _GEMINI_MODEL_ID.fullmatch(token)))


def _kill_process_group(process: subprocess.Popen[str]) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except OSError:
        process.kill()
    process.wait()


def _agy_models_listing() -> str | None:
    try:
        # why: agy forks helpers that inherit stdout, so a timeout must kill the whole group or the pipe never closes.
        process = subprocess.Popen(
            ["agy", "models"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
        )
    except OSError:
        return None
    with process:
        try:
            stdout, _ = process.communicate(timeout=_AGY_MODELS_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            _kill_process_group(process)
            return None
    return stdout if process.returncode == 0 else None


# why: resolved once per process, so every capability lookup agrees with the catalogue agent_defaults built at import.
@functools.cache
def _agy_listed_models() -> tuple[str, ...]:
    # why: agy cannot list models without a session or key, so skip forking it where it can only fail or hang.
    if _check_credentials(SPEC) is not None or shutil.which("agy") is None:
        return ()
    listing = _agy_models_listing()
    return () if listing is None else _listed_gemini_model_ids(listing)


def _known_model_ids(capabilities: tuple[ModelCapability, ...]) -> set[str]:
    known: set[str] = set()
    for capability in capabilities:
        canonical = capability.canonical_model.lower()
        known.add(canonical)
        known.update(f"{canonical}-{level}" for level in capability.effort_levels)
    return known


def _discover_antigravity_models(spec: RunnerSpec) -> tuple[ModelCapability, ...]:
    known = _known_model_ids(spec.model_capabilities)
    listed_bases = dict.fromkeys(_split_effort_suffix(model_id)[0] for model_id in _agy_listed_models())
    unseen = (model_id for model_id in listed_bases if model_id not in known)
    return (*spec.model_capabilities, *(_gemini_capability(model_id) for model_id in unseen))


# why: historical records and default_model still name the gemini-3.8-flash family, so it stays valid next to gemini-4.
ANTIGRAVITY_FALLBACK_CAPABILITIES: tuple[ModelCapability, ...] = (
    _gemini_capability("gemini-3.8-flash", "flash"),
    _gemini_capability("gemini-3.8-flash-medium", "flash-medium"),
    _gemini_capability("gemini-3.8-flash-high", "flash-high"),
    _gemini_capability("gemini-4-neon", "neon"),
    _gemini_capability("gemini-4-argon", "argon"),
    _gemini_capability("gemini-4-carbon", "carbon"),
    _gemini_capability("gemini-4-hydrogen", "hydrogen"),
)

SPEC = RunnerSpec(
    agent_id="antigravity",
    image="holon/agent-antigravity",
    default_model="gemini-3.8-flash-medium",
    ticker="ANA",
    api_key_env_vars=("HOLON_AGENT_KEY",),
    credential_check=_check_credentials,
    model_capabilities=ANTIGRAVITY_FALLBACK_CAPABILITIES,
    model_normalizer=_coordinate_gemini_effort,
    model_discovery_hook=_discover_antigravity_models,
    provider_api_key_env_vars=("AGY_USER_TOKEN", "GOOGLE_API_KEY", "GEMINI_API_KEY"),
    session_detection_paths=_SESSION_DETECTION_PATHS,
    harness_markers=(("AGY_", "prefix"), ("ANTIGRAVITY_", "prefix")),
    harness_marker_priority=50,
    non_marker_env_vars=frozenset({"AGY_USER_TOKEN", "GOOGLE_API_KEY"}),
    session_mounts_builder=_session_mounts,
    quota_fallback_ladder=("gemini-4-neon", "gemini-4-argon", "gemini-4-hydrogen", "gemini-3.8-flash"),
)
