from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from sandbox_executor import credential_source, github_token, image_setup, image_setup_docker, local_llm
from sandbox_executor.agent_defaults import DEFAULT_MODELS, Resolution, normalise_agent_id
from sandbox_executor.env_resolve import env_flag
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.image_build_context import PACKAGE_DIR
from sandbox_executor.launcher.messages import redact_cli_error
from sandbox_executor.preflight_image_commit import CommandRunner
from sandbox_executor.runners import RUNNER_SPECS

DOCKER_FIX = "Start Docker and ensure 'docker buildx version' succeeds"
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
    fix_error: str = ""

    @property
    def ok(self) -> bool:
        return all(item.ok for item in self.items) and not self.fix_error

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "items": [item.to_dict() for item in self.items],
        }


@dataclass(frozen=True)
class SetupResolution:
    agent: Resolution | None = None
    agent_error_kind: str = ""
    agent_error_detail: str = ""
    model: Resolution | None = None
    model_error_kind: str = ""
    model_error_detail: str = ""


@dataclass(frozen=True)
class SetupProbeDeps:
    env: Mapping[str, str] | None = None
    docker_run: CommandRunner | None = None
    gh_run: github_token.CommandRunner | None = None
    package_dir: Path = PACKAGE_DIR


def selection_for_runner(resolved_runner: str | None) -> image_setup.ImageSelection:
    if not resolved_runner or not resolved_runner.strip():
        return image_setup.EVERY_IMAGE
    norm = normalise_agent_id(resolved_runner)
    if norm not in RUNNER_SPECS:
        return image_setup.EVERY_IMAGE
    return image_setup.ImageSelection(norm)


def _single_line_detail(message: object, fallback: str) -> str:
    cleaned = redact_cli_error(message).removeprefix("Error: ")
    first_line = cleaned.splitlines()[0].strip() if cleaned.splitlines() else ""
    return first_line or fallback


def _check_docker(run: CommandRunner | None) -> SetupItem:
    try:
        image_setup_docker.require_docker_for_build(run)
    except CliRefusal as exc:
        detail = _single_line_detail(exc.message, "Docker is not ready")
        state = "missing" if "not on the path" in detail.lower() else "error"
        return SetupItem("docker", state, False, detail, DOCKER_FIX)
    return SetupItem("docker", "ok", True, "Docker daemon and buildx are reachable", "")


def _image_status_to_item(status: image_setup.ImageStatus, repeat_command: str) -> SetupItem:
    if status.state is image_setup.ImageState.PRESENT:
        return SetupItem(status.image, status.state.value, True, "image is up to date", "")
    fallback = "image is missing" if status.state is image_setup.ImageState.MISSING else "image is stale"
    detail = _single_line_detail(status.reason, fallback) if status.reason else fallback
    return SetupItem(status.image, status.state.value, False, detail, repeat_command)


def _check_images(selection: image_setup.ImageSelection, docker_ok: bool, deps: SetupProbeDeps) -> list[SetupItem]:
    if not docker_ok:
        return [
            SetupItem(image, "unknown", False, "Docker is unavailable", selection.repeat_command)
            for image in selection.images
        ]
    try:
        statuses = image_setup.read_image_statuses(
            run=deps.docker_run,
            package_dir=deps.package_dir,
            selection=selection,
        )
    except CliRefusal as exc:
        detail = _single_line_detail(exc.message, "image state could not be inspected")
        return [SetupItem(image, "unknown", False, detail, selection.repeat_command) for image in selection.images]
    return [_image_status_to_item(status, selection.repeat_command) for status in statuses]


def _check_github_auth(deps: SetupProbeDeps) -> SetupItem:
    token, source = github_token.resolve_github_token(environ=deps.env, run=deps.gh_run)
    if token:
        return SetupItem("github_auth", "ok", True, f"authenticated via {source}", "")
    return SetupItem("github_auth", "missing", False, "no GitHub token found", GITHUB_AUTH_FIX)


def _check_runner(resolution: SetupResolution) -> SetupItem:
    if resolution.agent is not None and not resolution.agent_error_kind:
        return SetupItem("runner", "ok", True, f"{resolution.agent.value} ({resolution.agent.source})", "")
    state = "invalid" if resolution.agent_error_kind == "invalid" else "missing"
    fallback = "invalid agent runner" if state == "invalid" else "no agent runner configured"
    detail = _single_line_detail(resolution.agent_error_detail, fallback)
    return SetupItem("runner", state, False, detail, RUNNER_FIX)


def _check_model(resolution: SetupResolution) -> SetupItem:
    if resolution.model is not None and not resolution.model_error_kind:
        return SetupItem("model", "ok", True, f"{resolution.model.value} ({resolution.model.source})", "")
    norm = normalise_agent_id(resolution.agent.value) if resolution.agent is not None else ""
    if resolution.model_error_kind == "invalid":
        fix = f"holon models --agent {norm}" if norm else GENERIC_MODEL_FIX
        detail = _single_line_detail(resolution.model_error_detail, "unrecognised model")
        return SetupItem("model", "invalid", False, detail, fix)
    default_model = DEFAULT_MODELS.get(norm)
    fix = f"HOLON_MODEL={default_model}" if default_model else GENERIC_MODEL_FIX
    detail = _single_line_detail(resolution.model_error_detail, "no model configured")
    return SetupItem("model", "missing", False, detail, fix)


def _check_credentials(resolution: SetupResolution, env: Mapping[str, str] | None) -> SetupItem:
    if resolution.agent is None or resolution.agent_error_kind:
        return SetupItem("credentials", "unknown", False, "agent runner not resolved", RUNNER_FIX)
    agent = resolution.agent.value
    norm = normalise_agent_id(agent)
    spec = RUNNER_SPECS.get(norm)
    if spec is None:
        return SetupItem("credentials", "unknown", False, "agent runner not recognised", RUNNER_FIX)
    source = credential_source.runner_credential_source(agent, env)
    if source != credential_source.NO_CREDENTIAL_SOURCE:
        return SetupItem("credentials", "ok", True, f"configured via {source}", "")
    if spec.supports_local_gateway and env_flag(local_llm.ENV_LOCAL_MODE, env=env):
        return SetupItem("credentials", "ok", True, f"configured via {local_llm.ENV_LOCAL_MODE}", "")
    if spec.check_credentials() is None:
        return SetupItem("credentials", "ok", True, "configured via runner credentials", "")
    fix = GENERIC_KEY_FIX if spec.accepts_generic_agent_key else OAUTH_TOKEN_FIX
    return SetupItem("credentials", "missing", False, "no credentials configured", fix)


def collect_setup_report(
    resolution: SetupResolution,
    deps: SetupProbeDeps | None = None,
    *,
    fix_error: str = "",
) -> SetupReport:
    probe_deps = deps or SetupProbeDeps()
    resolved_runner = (
        resolution.agent.value if resolution.agent is not None and not resolution.agent_error_kind else None
    )
    selection = selection_for_runner(resolved_runner)
    docker_item = _check_docker(probe_deps.docker_run)
    image_items = _check_images(selection, docker_item.ok, probe_deps)
    items = (
        docker_item,
        *image_items,
        _check_github_auth(probe_deps),
        _check_runner(resolution),
        _check_model(resolution),
        _check_credentials(resolution, probe_deps.env),
    )
    redacted_fix_error = redact_cli_error(fix_error) if fix_error else ""
    return SetupReport(items=items, fix_error=redacted_fix_error)


def format_setup_lines(report: SetupReport) -> list[str]:
    lines = ["setup:"]
    for item in report.items:
        entry = f"  {item.name}: {item.state} - {item.detail}"
        if item.fix:
            entry = f"{entry} | fix: {item.fix}"
        lines.append(entry)
    if report.fix_error:
        lines.append(f"  fix_error: {redact_cli_error(report.fix_error)}")
    return lines


def run_image_fix(
    resolved_runner: str | None,
    run: CommandRunner | None = None,
    package_dir: Path = PACKAGE_DIR,
) -> str | None:
    selection = selection_for_runner(resolved_runner)
    try:
        image_setup.build_selected_images(selection, run=run, package_dir=package_dir)
    except CliRefusal as exc:
        return redact_cli_error(exc.message)
    return None
