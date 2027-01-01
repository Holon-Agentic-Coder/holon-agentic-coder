from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from sandbox_executor import credential_source, github_token, image_setup, image_setup_docker
from sandbox_executor.agent_defaults import DEFAULT_MODELS, normalise_agent_id
from sandbox_executor.env_resolve import env_flag
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.github_token import CommandRunner as GhCommandRunner
from sandbox_executor.image_setup import EVERY_IMAGE, ImageSelection, ImageState, ImageStatus
from sandbox_executor.launcher.messages import redact_cli_error
from sandbox_executor.preflight_image_commit import CommandRunner as DockerCommandRunner
from sandbox_executor.redaction import DEFAULT_ENV_LITERAL_NAMES, REDACTION_MARKER
from sandbox_executor.runners import RUNNER_SPECS

DOCKER_FIX = "Install Docker with Buildx and start the Docker daemon"
GITHUB_AUTH_FIX = "gh auth login -h github.com -s workflow"
RUNNER_FIX = "HOLON_AGENT=<runner>"
MODEL_FIX = "HOLON_MODEL=<model>"
GENERIC_CREDENTIAL_FIX = "HOLON_AGENT_KEY=<key>"
OAUTH_CREDENTIAL_FIX = "HOLON_AGENT_OAUTH_TOKEN=<token>"


@dataclass(frozen=True)
class ResolutionState:
    runner: str | None = None
    runner_error: str | None = None
    runner_invalid: bool = False
    model: str | None = None
    model_error: str | None = None
    model_invalid: bool = False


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


def _redact_text(message: object, env: Mapping[str, str] | None = None) -> str:
    text = redact_cli_error(message)
    if env is None:
        return text
    for name in DEFAULT_ENV_LITERAL_NAMES:
        value = env.get(name)
        if not value or len(value) < 4:
            continue
        text = text.replace(value, REDACTION_MARKER)
        stripped = value.strip()
        if stripped != value and len(stripped) >= 4:
            text = text.replace(stripped, REDACTION_MARKER)
    return text


def _redact_detail(message: object, env: Mapping[str, str] | None = None, fallback: str = "") -> str:
    text = _redact_text(message, env)
    first = next((line.strip() for line in text.splitlines() if line.strip()), "")
    cleaned = first.removeprefix("Error: ")
    return cleaned or fallback


def _selection_for(runner: str | None) -> ImageSelection:
    if runner and normalise_agent_id(runner) in RUNNER_SPECS:
        return ImageSelection(runner)
    return EVERY_IMAGE


def _check_docker(docker_run: DockerCommandRunner | None, env: Mapping[str, str] | None) -> SetupItem:
    try:
        image_setup_docker.require_docker_for_build(run=docker_run)
    except CliRefusal as exc:
        return SetupItem(
            name="docker",
            state="failing",
            ok=False,
            detail=_redact_detail(exc.message, env, "Docker is unavailable"),
            fix=DOCKER_FIX,
        )
    return SetupItem(name="docker", state="ok", ok=True, detail="ready", fix="")


def _image_item(status: ImageStatus, repeat_command: str, env: Mapping[str, str] | None) -> SetupItem:
    if status.state is ImageState.PRESENT:
        return SetupItem(name=status.image, state="present", ok=True, detail="up to date", fix="")
    if status.state is ImageState.MISSING:
        return SetupItem(name=status.image, state="missing", ok=False, detail="missing", fix=repeat_command)
    detail = _redact_detail(status.reason, env, "stale")
    return SetupItem(name=status.image, state="stale", ok=False, detail=detail, fix=repeat_command)


def _check_images(
    selection: ImageSelection,
    docker_item: SetupItem,
    docker_run: DockerCommandRunner | None,
    env: Mapping[str, str] | None,
) -> list[SetupItem]:
    if not docker_item.ok:
        return [
            SetupItem(
                name=image,
                state="unknown",
                ok=False,
                detail=docker_item.detail,
                fix=selection.repeat_command,
            )
            for image in selection.images
        ]
    try:
        statuses = image_setup.read_image_statuses(run=docker_run, selection=selection)
    except CliRefusal as exc:
        reason = _redact_detail(exc.message, env, "image state unknown")
        return [
            SetupItem(name=image, state="unknown", ok=False, detail=reason, fix=selection.repeat_command)
            for image in selection.images
        ]
    return [_image_item(status, selection.repeat_command, env) for status in statuses]


def _check_github_auth(env: Mapping[str, str] | None, gh_run: GhCommandRunner | None) -> SetupItem:
    token, source = github_token.resolve_github_token(environ=env, run=gh_run)
    if token:
        return SetupItem(name="github_auth", state="ok", ok=True, detail=f"source={source}", fix="")
    return SetupItem(name="github_auth", state="missing", ok=False, detail="no token found", fix=GITHUB_AUTH_FIX)


def _check_runner(resolution: ResolutionState, env: Mapping[str, str] | None) -> SetupItem:
    if resolution.runner:
        return SetupItem(name="runner", state="ok", ok=True, detail=resolution.runner, fix="")
    state = "invalid" if resolution.runner_invalid else "missing"
    detail = _redact_detail(resolution.runner_error or "agent runner not configured", env)
    return SetupItem(name="runner", state=state, ok=False, detail=detail, fix=RUNNER_FIX)


def _check_model(resolution: ResolutionState, env: Mapping[str, str] | None) -> SetupItem:
    if resolution.model:
        return SetupItem(name="model", state="ok", ok=True, detail=resolution.model, fix="")
    norm_runner = normalise_agent_id(resolution.runner) if resolution.runner else None
    if resolution.model_invalid:
        state = "invalid"
        fix = f"holon models --agent {norm_runner}" if norm_runner else MODEL_FIX
    else:
        state = "missing"
        default_model = DEFAULT_MODELS.get(norm_runner) if norm_runner else None
        fix = f"HOLON_MODEL={default_model}" if default_model else MODEL_FIX
    detail = _redact_detail(resolution.model_error or "model not configured", env)
    return SetupItem(name="model", state=state, ok=False, detail=detail, fix=fix)


def _check_credential_source(resolution: ResolutionState, env: Mapping[str, str] | None) -> SetupItem:
    if not resolution.runner:
        return SetupItem(
            name="credential_source",
            state="missing",
            ok=False,
            detail="runner not resolved",
            fix=GENERIC_CREDENTIAL_FIX,
        )
    norm = normalise_agent_id(resolution.runner)
    spec = RUNNER_SPECS.get(norm)
    source = credential_source.runner_credential_source(resolution.runner, env)
    if source != credential_source.NO_CREDENTIAL_SOURCE:
        return SetupItem(name="credential_source", state="ok", ok=True, detail=f"source={source}", fix="")
    if spec is not None and spec.supports_local_gateway and env_flag("HOLON_LOCAL_LLM", env=env):
        return SetupItem(name="credential_source", state="ok", ok=True, detail="source=local_llm", fix="")
    if spec is not None and spec.check_credentials() is None:
        return SetupItem(name="credential_source", state="ok", ok=True, detail="source=session/env", fix="")
    fix = OAUTH_CREDENTIAL_FIX if (spec is not None and not spec.accepts_generic_agent_key) else GENERIC_CREDENTIAL_FIX
    return SetupItem(name="credential_source", state="missing", ok=False, detail="no credentials found", fix=fix)


def collect_setup_report(
    resolution: ResolutionState,
    *,
    env: Mapping[str, str] | None = None,
    docker_run: DockerCommandRunner | None = None,
    gh_run: GhCommandRunner | None = None,
    fix_error: str | None = None,
) -> SetupReport:
    selection = _selection_for(resolution.runner)
    docker_item = _check_docker(docker_run, env)
    image_items = _check_images(selection, docker_item, docker_run, env)
    items = (
        docker_item,
        *image_items,
        _check_github_auth(env, gh_run),
        _check_runner(resolution, env),
        _check_model(resolution, env),
        _check_credential_source(resolution, env),
    )
    redacted_fix_error = _redact_text(fix_error, env) if fix_error else None
    return SetupReport(items=items, fix_error=redacted_fix_error)


def run_image_fix(
    resolved_runner: str | None,
    run: DockerCommandRunner | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    selection = _selection_for(resolved_runner)
    try:
        image_setup.build_selected_images(selection, run=run)
    except CliRefusal as exc:
        return _redact_text(exc.message, env)
    return None


def format_setup_lines(report: SetupReport) -> list[str]:
    lines = ["Setup:"]
    if report.fix_error:
        lines.append(f"  fix_error: {_redact_detail(report.fix_error)}")
    for item in report.items:
        line = f"  {item.name}: {item.state} ({item.detail})"
        if not item.ok and item.fix:
            line = f"{line} -> fix: {item.fix}"
        lines.append(line)
    return lines
