from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from sandbox_executor import credential_source, github_token, image_setup, image_setup_docker
from sandbox_executor.agent_defaults import DEFAULT_MODELS, normalise_agent_id
from sandbox_executor.env_resolve import env_flag
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.image_setup import EVERY_IMAGE, ImageSelection, ImageState, ImageStatus
from sandbox_executor.launcher.messages import redact_cli_error
from sandbox_executor.preflight_image_commit import CommandRunner
from sandbox_executor.redaction import DEFAULT_ENV_LITERAL_NAMES, REDACTION_MARKER, is_secret_env_name
from sandbox_executor.runners import RUNNER_SPECS

GITHUB_AUTH_FIX = "gh auth login -h github.com -s workflow"
RUNNER_FIX = "HOLON_AGENT=<runner>"
MODEL_GENERIC_FIX = "HOLON_MODEL=<model>"
GENERIC_CREDENTIAL_FIX = "HOLON_AGENT_KEY=<key>"
OAUTH_CREDENTIAL_FIX = "HOLON_AGENT_OAUTH_TOKEN=<token>"
DOCKER_INSTALL_FIX = "Install Docker with Buildx and start the Docker daemon"
DOCKER_START_FIX = "Start Docker and ensure 'docker buildx version' succeeds"


@dataclass(frozen=True)
class SetupItem:
    name: str
    state: str
    ok: bool
    detail: str
    fix: str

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
    runner_error_state: str = "missing"
    model: str | None = None
    model_error: str | None = None
    model_error_state: str = "missing"


def _redact_text(message: object, env: Mapping[str, str] | None = None) -> str:
    text = redact_cli_error(message)
    if env is None or not text:
        return text
    names = set(DEFAULT_ENV_LITERAL_NAMES) | {name for name in env if is_secret_env_name(name)}
    for name in names:
        val = env.get(name)
        if not val or len(val) < 4:
            continue
        text = text.replace(val, REDACTION_MARKER)
        stripped = val.strip()
        if stripped != val and len(stripped) >= 4:
            text = text.replace(stripped, REDACTION_MARKER)
    return text


def _first_line(text: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped.removeprefix("Error: ")
    return ""


def _selection_for_runner(resolved_runner: str | None) -> ImageSelection:
    if resolved_runner and normalise_agent_id(resolved_runner) in RUNNER_SPECS:
        return ImageSelection(resolved_runner)
    return EVERY_IMAGE


def _docker_fix(detail: str) -> str:
    lowered = detail.lower()
    if "not on the path" in lowered or "buildx" in lowered:
        return DOCKER_INSTALL_FIX
    return DOCKER_START_FIX


def _check_docker(docker_run: CommandRunner | None, env: Mapping[str, str] | None) -> SetupItem:
    try:
        image_setup_docker.require_docker_for_build(run=docker_run)
    except CliRefusal as exc:
        detail = _first_line(_redact_text(exc, env)) or "docker unavailable"
        return SetupItem("docker", "failing", False, detail, _docker_fix(detail))
    return SetupItem("docker", "ok", True, "ready", "")


def _item_from_image_status(
    status: ImageStatus, repeat_command: str, env: Mapping[str, str] | None
) -> SetupItem:
    if status.state is ImageState.PRESENT:
        return SetupItem(status.image, "present", True, "up to date", "")
    if status.state is ImageState.MISSING:
        return SetupItem(status.image, "missing", False, "missing", repeat_command)
    detail = _first_line(_redact_text(status.reason, env)) or "stale"
    return SetupItem(status.image, "stale", False, detail, repeat_command)


def _unknown_image_items(selection: ImageSelection, reason: str) -> list[SetupItem]:
    return [SetupItem(image, "unknown", False, reason, selection.repeat_command) for image in selection.images]


def _check_images(
    selection: ImageSelection,
    docker_item: SetupItem,
    docker_run: CommandRunner | None,
    env: Mapping[str, str] | None,
) -> list[SetupItem]:
    if not docker_item.ok:
        return _unknown_image_items(selection, docker_item.detail or "docker unavailable")
    try:
        statuses = image_setup.read_image_statuses(run=docker_run, selection=selection)
    except CliRefusal as exc:
        reason = _first_line(_redact_text(exc, env)) or "image inspection failed"
        return _unknown_image_items(selection, reason)
    return [_item_from_image_status(status, selection.repeat_command, env) for status in statuses]


def _check_github_auth(env: Mapping[str, str] | None, gh_run: github_token.CommandRunner | None) -> SetupItem:
    token, source = github_token.resolve_github_token(environ=env, run=gh_run)
    if token:
        return SetupItem("github_auth", "ok", True, f"source={source}", "")
    return SetupItem("github_auth", "missing", False, "no token found", GITHUB_AUTH_FIX)


def _check_runner(outcome: ResolutionOutcome, env: Mapping[str, str] | None) -> SetupItem:
    if outcome.runner:
        return SetupItem("runner", "ok", True, outcome.runner, "")
    detail = _first_line(_redact_text(outcome.runner_error or "runner not configured", env))
    state = outcome.runner_error_state or "missing"
    return SetupItem("runner", state, False, detail, RUNNER_FIX)


def _check_model(outcome: ResolutionOutcome, env: Mapping[str, str] | None) -> SetupItem:
    if outcome.model:
        return SetupItem("model", "ok", True, outcome.model, "")
    norm_runner = normalise_agent_id(outcome.runner) if outcome.runner else None
    state = outcome.model_error_state or "missing"
    detail = _first_line(_redact_text(outcome.model_error or "model not configured", env))
    if state == "invalid":
        fix = f"holon models --agent {norm_runner}" if norm_runner else MODEL_GENERIC_FIX
    else:
        default_model = DEFAULT_MODELS.get(norm_runner) if norm_runner else None
        fix = f"HOLON_MODEL={default_model}" if default_model else MODEL_GENERIC_FIX
    return SetupItem("model", state, False, detail, fix)


def _check_credential_source(outcome: ResolutionOutcome, env: Mapping[str, str] | None) -> SetupItem:
    if not outcome.runner:
        return SetupItem("credential_source", "missing", False, "runner not resolved", GENERIC_CREDENTIAL_FIX)
    norm = normalise_agent_id(outcome.runner)
    spec = RUNNER_SPECS.get(norm)
    if spec is None:
        return SetupItem("credential_source", "missing", False, "runner not supported", GENERIC_CREDENTIAL_FIX)
    source = credential_source.runner_credential_source(outcome.runner, env)
    if source != credential_source.NO_CREDENTIAL_SOURCE:
        return SetupItem("credential_source", "ok", True, f"source={source}", "")
    if spec.supports_local_gateway and env_flag("HOLON_LOCAL_LLM", env=env):
        return SetupItem("credential_source", "ok", True, "source=local_llm", "")
    has_provider_env = env is not None and any((env.get(name) or "").strip() for name in spec.api_key_env_vars)
    if has_provider_env or (env is None and spec.check_credentials() is None):
        return SetupItem("credential_source", "ok", True, "source=session/env", "")
    fix = GENERIC_CREDENTIAL_FIX if spec.accepts_generic_agent_key else OAUTH_CREDENTIAL_FIX
    return SetupItem("credential_source", "missing", False, "no credential configured", fix)


def collect_setup_report(
    outcome: ResolutionOutcome,
    *,
    env: Mapping[str, str] | None = None,
    docker_run: CommandRunner | None = None,
    gh_run: github_token.CommandRunner | None = None,
    fix_error: str | None = None,
) -> SetupReport:
    selection = _selection_for_runner(outcome.runner)
    docker_item = _check_docker(docker_run, env)
    image_items = _check_images(selection, docker_item, docker_run, env)
    items = (
        docker_item,
        *image_items,
        _check_github_auth(env, gh_run),
        _check_runner(outcome, env),
        _check_model(outcome, env),
        _check_credential_source(outcome, env),
    )
    return SetupReport(items=items, fix_error=fix_error)


def run_image_fix(
    resolved_runner: str | None,
    run: CommandRunner | None = None,
    package_dir: Path = image_setup.PACKAGE_DIR,
) -> str | None:
    selection = _selection_for_runner(resolved_runner)
    try:
        image_setup.build_selected_images(selection, run=run, package_dir=package_dir)
    except CliRefusal as exc:
        return _redact_text(exc)
    return None


def format_setup_lines(report: SetupReport) -> list[str]:
    lines = ["Setup:"]
    if report.fix_error:
        lines.append(f"  fix: {_first_line(report.fix_error)}")
    for item in report.items:
        base = f"  {item.name}: {item.state} ({item.detail})" if item.detail else f"  {item.name}: {item.state}"
        if not item.ok and item.fix:
            lines.append(f"{base} - fix: {item.fix}")
        else:
            lines.append(base)
    return lines
