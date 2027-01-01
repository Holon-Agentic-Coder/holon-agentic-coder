from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from sandbox_executor import credential_source, env_resolve, github_token, image_setup, image_setup_docker
from sandbox_executor.agent_defaults import DEFAULT_MODELS, normalise_agent_id
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.launcher.messages import redact_cli_error
from sandbox_executor.runners import RUNNER_SPECS

DOCKER_FIX = "Start Docker and ensure docker buildx is installed"
GITHUB_AUTH_FIX = "gh auth login -h github.com -s workflow"
RUNNER_FIX = "HOLON_AGENT=<runner>"
GENERIC_MODEL_FIX = "HOLON_MODEL=<model>"
GENERIC_KEY_FIX = "HOLON_AGENT_KEY=<key>"
OAUTH_TOKEN_FIX = "HOLON_AGENT_OAUTH_TOKEN=<token>"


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

    @property
    def ok(self) -> bool:
        return all(item.ok for item in self.items)

    def to_dict(self) -> dict[str, object]:
        return {"ok": self.ok, "items": [item.to_dict() for item in self.items]}


@dataclass(frozen=True)
class SetupResolution:
    runner: str | None = None
    runner_error: str | None = None
    model: str | None = None
    model_error: str | None = None
    model_unrecognised: bool = False


def selection_for_runner(resolved_runner: str | None) -> image_setup.ImageSelection:
    if not resolved_runner:
        return image_setup.EVERY_IMAGE
    norm = normalise_agent_id(resolved_runner)
    if norm not in RUNNER_SPECS:
        return image_setup.EVERY_IMAGE
    return image_setup.ImageSelection(norm)


def _redacted_first_line(message: object, fallback: str) -> str:
    cleaned = redact_cli_error(message).strip()
    if not cleaned:
        return fallback
    first = cleaned.splitlines()[0].strip()
    return first.removeprefix("Error: ").strip() or fallback


def run_image_fix(resolved_runner: str | None) -> str | None:
    selection = selection_for_runner(resolved_runner)
    try:
        image_setup.build_selected_images(selection)
    except CliRefusal as exc:
        return redact_cli_error(exc.message or exc)
    return None


def _check_docker() -> SetupItem:
    try:
        image_setup_docker.require_docker_for_build()
    except CliRefusal as exc:
        detail = _redacted_first_line(exc.message or exc, "docker unavailable")
        return SetupItem("docker", "missing", False, detail, DOCKER_FIX)
    return SetupItem("docker", "ready", True, "docker and buildx ready", "")


def _check_images(selection: image_setup.ImageSelection, docker_ok: bool) -> list[SetupItem]:
    if not docker_ok:
        return [
            SetupItem(image, "unknown", False, "docker unavailable", selection.repeat_command)
            for image in selection.images
        ]
    try:
        statuses = image_setup.read_image_statuses(selection=selection)
    except CliRefusal as exc:
        detail = _redacted_first_line(exc.message or exc, "image inspection failed")
        return [SetupItem(image, "unknown", False, detail, selection.repeat_command) for image in selection.images]
    items: list[SetupItem] = []
    for status in statuses:
        present = status.state is image_setup.ImageState.PRESENT
        detail = status.reason or status.state.value
        fix = "" if present else selection.repeat_command
        items.append(SetupItem(status.image, status.state.value, present, detail, fix))
    return items


def _check_github_auth(env: Mapping[str, str] | None) -> SetupItem:
    token, source = github_token.resolve_github_token(environ=env)
    configured = bool(token)
    del token
    if configured:
        return SetupItem("github_auth", "configured", True, f"source={source}", "")
    return SetupItem("github_auth", "missing", False, "no GitHub token configured", GITHUB_AUTH_FIX)


def _check_runner(resolution: SetupResolution) -> SetupItem:
    if resolution.runner:
        return SetupItem("runner", "configured", True, resolution.runner, "")
    has_invalid_error = bool(resolution.runner_error) and "mandatory" not in (resolution.runner_error or "").lower()
    state = "invalid" if has_invalid_error else "missing"
    detail = _redacted_first_line(resolution.runner_error or "", "runner not configured")
    return SetupItem("runner", state, False, detail, RUNNER_FIX)


def _check_model(resolution: SetupResolution) -> SetupItem:
    if resolution.model:
        return SetupItem("model", "configured", True, resolution.model, "")
    norm = normalise_agent_id(resolution.runner) if resolution.runner else None
    if resolution.model_unrecognised and norm:
        detail = _redacted_first_line(resolution.model_error or "", "model unrecognised")
        return SetupItem("model", "invalid", False, detail, f"holon models --agent {norm}")
    default_model = DEFAULT_MODELS.get(norm) if norm else None
    fix = f"HOLON_MODEL={default_model}" if default_model else GENERIC_MODEL_FIX
    detail = _redacted_first_line(resolution.model_error or "", "model not configured")
    return SetupItem("model", "missing", False, detail, fix)


def _check_credential_source(resolved_runner: str | None, env: Mapping[str, str] | None) -> SetupItem:
    if not resolved_runner:
        return SetupItem("credential_source", "missing", False, "runner not configured", GENERIC_KEY_FIX)
    norm = normalise_agent_id(resolved_runner)
    spec = RUNNER_SPECS.get(norm)
    if spec is None:
        return SetupItem("credential_source", "missing", False, "runner not configured", GENERIC_KEY_FIX)
    source = credential_source.runner_credential_source(resolved_runner, env)
    if source != credential_source.NO_CREDENTIAL_SOURCE:
        return SetupItem("credential_source", "configured", True, f"source={source}", "")
    if spec.check_credentials() is None:
        return SetupItem("credential_source", "configured", True, "configured", "")
    if spec.supports_local_gateway and env_resolve.env_flag("HOLON_LOCAL_LLM", env=env):
        return SetupItem("credential_source", "configured", True, "source=local_gateway", "")
    fix = GENERIC_KEY_FIX if spec.accepts_generic_agent_key else OAUTH_TOKEN_FIX
    return SetupItem("credential_source", "missing", False, "no runner credential configured", fix)


def collect_setup_report(resolution: SetupResolution, env: Mapping[str, str] | None = None) -> SetupReport:
    docker_item = _check_docker()
    selection = selection_for_runner(resolution.runner)
    image_items = _check_images(selection, docker_item.ok)
    items = (
        docker_item,
        *image_items,
        _check_github_auth(env),
        _check_runner(resolution),
        _check_model(resolution),
        _check_credential_source(resolution.runner, env),
    )
    return SetupReport(items=items)


def format_setup_lines(report: SetupReport) -> list[str]:
    lines = ["Setup:"]
    for item in report.items:
        line = f"  {item.name}: {item.state} ({item.detail})"
        if not item.ok and item.fix:
            line = f"{line} -> fix: {item.fix}"
        lines.append(line)
    return lines
