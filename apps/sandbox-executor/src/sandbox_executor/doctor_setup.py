from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sandbox_executor import (
    agent_defaults,
    credential_source,
    env_resolve,
    github_token,
    image_setup,
    image_setup_docker,
    redaction,
    runners,
)
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.launcher.messages import redact_cli_error
from sandbox_executor.preflight_image_commit import CommandRunner

DOCKER_FIX = "Start Docker and ensure 'docker buildx version' succeeds"
GITHUB_AUTH_FIX = "gh auth login -h github.com -s workflow"
RUNNER_FIX = "HOLON_AGENT=<runner>"
MODEL_FALLBACK_FIX = "HOLON_MODEL=<model>"
GENERIC_KEY_FIX = "HOLON_AGENT_KEY=<key>"
OAUTH_TOKEN_FIX = "HOLON_AGENT_OAUTH_TOKEN=<token>"


@dataclass(frozen=True)
class SetupItem:
    name: str
    state: str
    ok: bool
    detail: str
    fix: str

    def to_dict(self) -> dict[str, Any]:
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

    def to_dict(self) -> dict[str, Any]:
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


def _redact_detail(message: object, env: Mapping[str, str] | None = None) -> str:
    text = redact_cli_error(message)
    if env is None:
        return text
    for name in redaction.DEFAULT_ENV_LITERAL_NAMES:
        val = env.get(name)
        if val and len(val) >= 4:
            text = text.replace(val, redaction.REDACTION_MARKER)
            stripped = val.strip()
            if stripped != val and len(stripped) >= 4:
                text = text.replace(stripped, redaction.REDACTION_MARKER)
    return text


def _first_line(text: str, fallback: str) -> str:
    for line in text.splitlines():
        cleaned = line.strip().removeprefix("Error: ").strip()
        if cleaned:
            return cleaned
    return fallback


def _image_selection(resolved_runner: str | None) -> image_setup.ImageSelection:
    return image_setup.ImageSelection(resolved_runner) if resolved_runner else image_setup.EVERY_IMAGE


def _check_docker(docker_run: CommandRunner | None, env: Mapping[str, str] | None) -> SetupItem:
    try:
        image_setup_docker.require_docker_for_build(run=docker_run)
    except CliRefusal as exc:
        detail = _first_line(_redact_detail(exc, env), "Docker unavailable")
        return SetupItem("docker", "failing", False, detail, DOCKER_FIX)
    return SetupItem("docker", "ok", True, "ready", "")


def _status_to_item(
    status: image_setup.ImageStatus,
    fix: str,
    env: Mapping[str, str] | None,
) -> SetupItem:
    if status.state is image_setup.ImageState.PRESENT:
        return SetupItem(status.image, "present", True, "up to date", "")
    if status.state is image_setup.ImageState.MISSING:
        return SetupItem(status.image, "missing", False, "missing", fix)
    detail = _first_line(_redact_detail(status.reason or "stale", env), "stale")
    return SetupItem(status.image, "stale", False, detail, fix)


def _check_images(
    docker_ok: bool,
    resolved_runner: str | None,
    docker_run: CommandRunner | None,
    env: Mapping[str, str] | None,
) -> list[SetupItem]:
    selection = _image_selection(resolved_runner)
    fix = selection.repeat_command
    if not docker_ok:
        return [SetupItem(image, "unknown", False, "docker unavailable", fix) for image in selection.images]
    try:
        statuses = image_setup.read_image_statuses(run=docker_run, selection=selection)
    except CliRefusal as exc:
        reason = _first_line(_redact_detail(exc, env), "image inspection failed")
        return [SetupItem(image, "unknown", False, reason, fix) for image in selection.images]
    return [_status_to_item(status, fix, env) for status in statuses]


def _check_github_auth(
    env: Mapping[str, str] | None,
    gh_run: github_token.CommandRunner | None,
) -> SetupItem:
    token, source = github_token.resolve_github_token(environ=env, run=gh_run)
    if token:
        return SetupItem("github_auth", "ok", True, f"source={source}", "")
    return SetupItem("github_auth", "missing", False, "no token found", GITHUB_AUTH_FIX)


def _check_runner(outcome: ResolutionOutcome, env: Mapping[str, str] | None) -> SetupItem:
    if outcome.runner:
        return SetupItem("runner", "ok", True, outcome.runner, "")
    state = "invalid" if outcome.runner_invalid else "missing"
    detail = _first_line(_redact_detail(outcome.runner_error or "runner not configured", env), "runner not configured")
    return SetupItem("runner", state, False, detail, RUNNER_FIX)


def _check_model(outcome: ResolutionOutcome, env: Mapping[str, str] | None) -> SetupItem:
    if outcome.model:
        return SetupItem("model", "ok", True, outcome.model, "")
    norm_runner = agent_defaults.normalise_agent_id(outcome.runner) if outcome.runner else None
    if outcome.model_invalid:
        detail = _first_line(_redact_detail(outcome.model_error or "invalid model", env), "invalid model")
        fix = f"holon models --agent {norm_runner}" if norm_runner else MODEL_FALLBACK_FIX
        return SetupItem("model", "invalid", False, detail, fix)
    detail = _first_line(_redact_detail(outcome.model_error or "model not configured", env), "model not configured")
    default_model = agent_defaults.DEFAULT_MODELS.get(norm_runner) if norm_runner else None
    fix = f"HOLON_MODEL={default_model}" if default_model else MODEL_FALLBACK_FIX
    return SetupItem("model", "missing", False, detail, fix)


def _check_credential_source(outcome: ResolutionOutcome, env: Mapping[str, str] | None) -> SetupItem:
    if not outcome.runner:
        return SetupItem("credential_source", "missing", False, "runner not resolved", GENERIC_KEY_FIX)
    norm = agent_defaults.normalise_agent_id(outcome.runner)
    spec = runners.RUNNER_SPECS[norm]
    source = credential_source.runner_credential_source(outcome.runner, env)
    if source != credential_source.NO_CREDENTIAL_SOURCE:
        return SetupItem("credential_source", "ok", True, source, "")
    if spec.supports_local_gateway and env_resolve.env_flag("HOLON_LOCAL_LLM", env=env):
        return SetupItem("credential_source", "ok", True, "local_llm", "")
    if spec.check_credentials() is None:
        return SetupItem("credential_source", "ok", True, "session/env", "")
    fix = GENERIC_KEY_FIX if spec.accepts_generic_agent_key else OAUTH_TOKEN_FIX
    return SetupItem("credential_source", "missing", False, "no credentials found", fix)


def collect_setup_report(
    outcome: ResolutionOutcome,
    *,
    env: Mapping[str, str] | None = None,
    docker_run: CommandRunner | None = None,
    gh_run: github_token.CommandRunner | None = None,
    fix_error: str | None = None,
) -> SetupReport:
    docker_item = _check_docker(docker_run, env)
    image_items = _check_images(docker_item.ok, outcome.runner, docker_run, env)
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
    *,
    run: CommandRunner | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    selection = _image_selection(resolved_runner)
    try:
        image_setup.build_selected_images(selection, run=run)
    except CliRefusal as exc:
        return _redact_detail(exc, env)
    return None


def format_setup_lines(report: SetupReport) -> list[str]:
    lines = ["Setup:"]
    for item in report.items:
        if item.ok:
            lines.append(f"  {item.name}: {item.state} ({item.detail})")
        else:
            lines.append(f"  {item.name}: {item.state} ({item.detail}) -- fix: {item.fix}")
    if report.fix_error:
        lines.append(f"  fix_error: {report.fix_error}")
    return lines
