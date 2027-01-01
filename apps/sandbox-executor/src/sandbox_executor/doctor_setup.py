from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from sandbox_executor.agent_defaults import DEFAULT_MODELS, normalise_agent_id
from sandbox_executor.credential_source import NO_CREDENTIAL_SOURCE, runner_credential_source
from sandbox_executor.env_resolve import env_flag
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.github_token import CommandRunner as GhCommandRunner
from sandbox_executor.github_token import resolve_github_token
from sandbox_executor.image_setup import (
    EVERY_IMAGE,
    ImageSelection,
    ImageState,
    ImageStatus,
    build_selected_images,
    read_image_statuses,
)
from sandbox_executor.image_setup_docker import require_docker_for_build
from sandbox_executor.launcher.messages import redact_cli_error
from sandbox_executor.preflight_image_commit import CommandRunner as DockerCommandRunner
from sandbox_executor.redaction import DEFAULT_ENV_LITERAL_NAMES, REDACTION_MARKER
from sandbox_executor.runners import RUNNER_SPECS, RunnerSpec

_MIN_SECRET_LEN = 4
_GH_AUTH_FIX = "gh auth login -h github.com -s workflow"
_RUNNER_FIX = "HOLON_AGENT=<runner>"
_GENERIC_MODEL_FIX = "HOLON_MODEL=<model>"
_GENERIC_KEY_FIX = "HOLON_AGENT_KEY=<key>"
_OAUTH_TOKEN_FIX = "HOLON_AGENT_OAUTH_TOKEN=<token>"
_DOCKER_INSTALL_FIX = "Install Docker with Buildx and start the Docker daemon"
_DOCKER_BUILDX_FIX = "Install or repair the Docker Buildx plugin and verify 'docker buildx version'"
_DOCKER_SOCKET_FIX = "Grant this user access to the Docker socket or select a usable Docker context"
_DOCKER_START_FIX = "Start Docker and ensure 'docker buildx version' succeeds"


@dataclass(frozen=True)
class SetupItem:
    name: str
    state: str
    ok: bool
    detail: str
    fix: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "state": self.state,
            "ok": self.ok,
            "detail": self.detail,
            "fix": self.fix,
        }


@dataclass(frozen=True)
class SetupReport:
    items: tuple[SetupItem, ...]
    fix_error: str | None = None

    @property
    def ok(self) -> bool:
        return all(item.ok for item in self.items)

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "items": [item.to_dict() for item in self.items],
        }


@dataclass(frozen=True)
class ResolutionOutcome:
    runner: str | None = None
    runner_error: str | None = None
    runner_invalid: bool = False
    model: str | None = None
    model_error: str | None = None
    model_invalid: bool = False


def _redact(message: object, env: Mapping[str, str] | None = None) -> str:
    text = redact_cli_error(message)
    if env is None:
        return text
    for name in DEFAULT_ENV_LITERAL_NAMES:
        value = env.get(name)
        if value and len(value) >= _MIN_SECRET_LEN:
            text = text.replace(value, REDACTION_MARKER)
            stripped = value.strip()
            if stripped != value and len(stripped) >= _MIN_SECRET_LEN:
                text = text.replace(stripped, REDACTION_MARKER)
    return text


def _first_line(text: str) -> str:
    for raw in text.splitlines():
        line = raw.strip()
        if line:
            return line.removeprefix("Error: ")
    return ""


def _selection_for(resolved_runner: str | None) -> ImageSelection:
    if resolved_runner and normalise_agent_id(resolved_runner) in RUNNER_SPECS:
        return ImageSelection(resolved_runner)
    return EVERY_IMAGE


def _docker_fix_for(detail: str) -> str:
    lowered = detail.lower()
    if "not on the path" in lowered:
        return _DOCKER_INSTALL_FIX
    if "buildx" in lowered:
        return _DOCKER_BUILDX_FIX
    if "permission denied" in lowered:
        return _DOCKER_SOCKET_FIX
    return _DOCKER_START_FIX


def _check_docker(docker_run: DockerCommandRunner | None, env: Mapping[str, str] | None) -> SetupItem:
    try:
        require_docker_for_build(run=docker_run)
    except CliRefusal as exc:
        detail = _first_line(_redact(exc.message or str(exc), env)) or "docker check failed"
        return SetupItem("docker", "failing", False, detail, _docker_fix_for(detail))
    return SetupItem("docker", "ok", True, "ready", "")


def _item_for_image_status(status: ImageStatus, repeat_command: str, env: Mapping[str, str] | None) -> SetupItem:
    if status.state is ImageState.PRESENT:
        return SetupItem(status.image, "present", True, "up to date", "")
    if status.state is ImageState.MISSING:
        return SetupItem(status.image, "missing", False, "missing", repeat_command)
    detail = _first_line(_redact(status.reason or "stale", env)) or "stale"
    return SetupItem(status.image, "stale", False, detail, repeat_command)


def _unknown_image_items(selection: ImageSelection, reason: str) -> list[SetupItem]:
    return [SetupItem(image, "unknown", False, reason, selection.repeat_command) for image in selection.images]


def _check_images(
    docker_item: SetupItem,
    selection: ImageSelection,
    docker_run: DockerCommandRunner | None,
    env: Mapping[str, str] | None,
) -> list[SetupItem]:
    if not docker_item.ok:
        return _unknown_image_items(selection, docker_item.detail)
    try:
        statuses = read_image_statuses(run=docker_run, selection=selection)
    except CliRefusal as exc:
        reason = _first_line(_redact(exc.message or str(exc), env)) or "image inspection failed"
        return _unknown_image_items(selection, reason)
    return [_item_for_image_status(status, selection.repeat_command, env) for status in statuses]


def _check_github_auth(env: Mapping[str, str] | None, gh_run: GhCommandRunner | None) -> SetupItem:
    token, source = resolve_github_token(environ=env, run=gh_run)
    if token:
        return SetupItem("github_auth", "ok", True, f"source={source}", "")
    return SetupItem("github_auth", "missing", False, "no token found", _GH_AUTH_FIX)


def _check_runner(resolution: ResolutionOutcome, env: Mapping[str, str] | None) -> SetupItem:
    if resolution.runner:
        return SetupItem("runner", "ok", True, resolution.runner, "")
    state = "invalid" if resolution.runner_invalid else "missing"
    detail = _first_line(_redact(resolution.runner_error or "agent runner not configured", env))
    return SetupItem("runner", state, False, detail, _RUNNER_FIX)


def _check_model(resolution: ResolutionOutcome, env: Mapping[str, str] | None) -> SetupItem:
    if resolution.model:
        return SetupItem("model", "ok", True, resolution.model, "")
    norm_runner = normalise_agent_id(resolution.runner) if resolution.runner else None
    if resolution.model_invalid:
        detail = _first_line(_redact(resolution.model_error or "unrecognised model", env))
        fix = f"holon models --agent {norm_runner}" if norm_runner else _GENERIC_MODEL_FIX
        return SetupItem("model", "invalid", False, detail, fix)
    detail = _first_line(_redact(resolution.model_error or "model not configured", env))
    default_model = DEFAULT_MODELS.get(norm_runner) if norm_runner else None
    fix = f"HOLON_MODEL={default_model}" if default_model else _GENERIC_MODEL_FIX
    return SetupItem("model", "missing", False, detail, fix)


def _credential_source_detail(runner: str, spec: RunnerSpec, env: Mapping[str, str] | None) -> str | None:
    source = runner_credential_source(runner, env)
    if source != NO_CREDENTIAL_SOURCE:
        return f"source={source}"
    if spec.supports_local_gateway and env_flag("HOLON_LOCAL_LLM", env=env):
        return "source=local_llm"
    has_env_key = env is not None and any((env.get(name) or "").strip() for name in spec.api_key_env_vars)
    if has_env_key or (env is None and spec.check_credentials() is None):
        return "source=session/env"
    return None


def _check_credential_source(resolution: ResolutionOutcome, env: Mapping[str, str] | None) -> SetupItem:
    spec = RUNNER_SPECS.get(normalise_agent_id(resolution.runner)) if resolution.runner else None
    if resolution.runner is None or spec is None:
        return SetupItem("credential_source", "missing", False, "runner not resolved", _GENERIC_KEY_FIX)
    detail = _credential_source_detail(resolution.runner, spec, env)
    if detail is not None:
        return SetupItem("credential_source", "ok", True, detail, "")
    fix = _GENERIC_KEY_FIX if spec.accepts_generic_agent_key else _OAUTH_TOKEN_FIX
    return SetupItem("credential_source", "missing", False, "no credential found", fix)


def collect_setup_report(
    resolution: ResolutionOutcome,
    *,
    env: Mapping[str, str] | None = None,
    docker_run: DockerCommandRunner | None = None,
    gh_run: GhCommandRunner | None = None,
    fix_error: str | None = None,
) -> SetupReport:
    docker_item = _check_docker(docker_run, env)
    selection = _selection_for(resolution.runner)
    items = (
        docker_item,
        *_check_images(docker_item, selection, docker_run, env),
        _check_github_auth(env, gh_run),
        _check_runner(resolution, env),
        _check_model(resolution, env),
        _check_credential_source(resolution, env),
    )
    redacted_fix_error = _first_line(_redact(fix_error, env)) if fix_error else None
    return SetupReport(items=items, fix_error=redacted_fix_error)


def run_image_fix(resolved_runner: str | None, run: DockerCommandRunner | None = None) -> str | None:
    selection = _selection_for(resolved_runner)
    try:
        build_selected_images(selection, run=run)
    except CliRefusal as exc:
        return _first_line(_redact(exc.message or str(exc)))
    return None


def format_setup_lines(report: SetupReport) -> list[str]:
    lines = ["Setup:"]
    if report.fix_error:
        lines.append(f"  fix_error: {report.fix_error}")
    for item in report.items:
        line = f"  {item.name}: {item.state} ({item.detail})" if item.detail else f"  {item.name}: {item.state}"
        if not item.ok and item.fix:
            line = f"{line} - fix: {item.fix}"
        lines.append(line)
    return lines
