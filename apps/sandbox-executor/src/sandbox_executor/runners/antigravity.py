from __future__ import annotations

import os
import sys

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


def _coordinate_gemini_effort(canonical: str, effort: str | None) -> tuple[str, str | None]:
    eff = effort.strip().lower() if effort and effort.strip() else None

    inferred_effort = None
    base = canonical
    for level in VALID_EFFORT_LEVELS:
        suffix = f"-{level}"
        if canonical.endswith(suffix):
            inferred_effort = level
            base = canonical[: -len(suffix)]
            break

    if eff in VALID_EFFORT_LEVELS:
        return f"{base}-{eff}", eff
    if inferred_effort:
        return canonical, inferred_effort
    return canonical, None


def _gemini_capability(canonical_model: str, alias: str) -> ModelCapability:
    return ModelCapability(
        runner="antigravity-agent",
        canonical_model=canonical_model,
        aliases=[alias],
        effort_levels=list(VALID_EFFORT_LEVELS),
        fallback_tier="Primary (Cloud/CLI)",
    )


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
    provider_api_key_env_vars=("AGY_USER_TOKEN", "GOOGLE_API_KEY", "GEMINI_API_KEY"),
    session_detection_paths=_SESSION_DETECTION_PATHS,
    harness_markers=(("AGY_", "prefix"), ("ANTIGRAVITY_", "prefix")),
    harness_marker_priority=50,
    non_marker_env_vars=frozenset({"AGY_USER_TOKEN", "GOOGLE_API_KEY"}),
    session_mounts_builder=_session_mounts,
    quota_fallback_ladder=("gemini-4-neon", "gemini-4-argon", "gemini-4-hydrogen", "gemini-3.8-flash"),
)
