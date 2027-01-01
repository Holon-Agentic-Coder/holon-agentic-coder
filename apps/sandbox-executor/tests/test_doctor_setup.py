from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from sandbox_executor import claude_keychain, env_registry, github_token, image_setup, image_setup_docker
from sandbox_executor.agent_defaults import DEFAULT_MODELS
from sandbox_executor.claude_keychain import KeychainLookup, LookupStatus
from sandbox_executor.doctor_setup import (
    GITHUB_AUTH_FIX,
    ResolutionOutcome,
    SetupItem,
    SetupReport,
    collect_setup_report,
    format_setup_lines,
    run_image_fix,
)
from sandbox_executor.env_resolve import env_value
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.image_setup import EVERY_IMAGE, ImageSelection, ImageState, ImageStatus
from sandbox_executor.runners import RUNNER_SPECS

from tests.leak_assertions import assert_no_fragment, make_gh_probe, make_probe

_GH_MISSING_RESULT = subprocess.CompletedProcess(["gh", "auth", "token"], 1, stdout="", stderr="not logged in")


def _fake_gh_missing(_argv: list[str]) -> subprocess.CompletedProcess[str]:
    return _GH_MISSING_RESULT


def _fake_gh_found(token: str):
    result = subprocess.CompletedProcess(["gh", "auth", "token"], 0, stdout=f"{token}\n", stderr="")
    return lambda _argv: result


def _present_statuses(selection: ImageSelection) -> list[ImageStatus]:
    return [ImageStatus(image, ImageState.PRESENT) for image in selection.images]


def _assert_single_line_fixes(report: SetupReport) -> None:
    for item in report.items:
        if item.ok:
            assert item.fix == ""
        else:
            assert item.fix.strip() != ""
            assert "\n" not in item.fix


def test_collect_setup_report_all_passing_fixed_order_and_json_text_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = "antigravity-agent"
    selection = ImageSelection(runner)
    monkeypatch.setattr(image_setup_docker, "require_docker_for_build", lambda run=None: None)
    monkeypatch.setattr(
        image_setup,
        "read_image_statuses",
        lambda run=None, package_dir=image_setup.PACKAGE_DIR, selection=EVERY_IMAGE: _present_statuses(selection),
    )
    env = {"GITHUB_TOKEN": make_gh_probe(), "HOLON_AGENT_KEY": make_probe("k")}
    outcome = ResolutionOutcome(runner=runner, model="gemini-4-neon")

    report = collect_setup_report(outcome, env=env, gh_run=_fake_gh_missing)

    assert report.ok
    assert [item.name for item in report.items] == [
        "docker",
        *selection.images,
        "github_auth",
        "runner",
        "model",
        "credential_source",
    ]
    _assert_single_line_fixes(report)
    payload = report.to_dict()
    assert payload["ok"] is True
    assert [entry["name"] for entry in payload["items"]] == [item.name for item in report.items]
    text = "\n".join(format_setup_lines(report))
    assert text.startswith("Setup:\n")
    for item in report.items:
        assert item.name in text
        assert "fix:" not in text


def test_collect_setup_report_lists_all_items_in_one_run_when_everything_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fail_docker(run=None) -> None:
        raise CliRefusal("Error: 'docker' is not on the PATH. Install Docker, then rerun.")

    monkeypatch.setattr(image_setup_docker, "require_docker_for_build", _fail_docker)
    outcome = ResolutionOutcome(
        runner_error="Agent runner is mandatory.",
        runner_error_state="missing",
        model_error="runner not resolved",
        model_error_state="missing",
    )

    report = collect_setup_report(outcome, env={}, gh_run=_fake_gh_missing)

    assert not report.ok
    expected_names = ["docker", *EVERY_IMAGE.images, "github_auth", "runner", "model", "credential_source"]
    assert [item.name for item in report.items] == expected_names
    by_name = {item.name: item for item in report.items}
    assert by_name["docker"].state == "failing"
    for image in EVERY_IMAGE.images:
        assert by_name[image].state == "unknown"
        assert by_name[image].ok is False
        assert by_name[image].fix == "holon setup --all"
    assert by_name["github_auth"].fix == GITHUB_AUTH_FIX
    assert by_name["runner"].fix == "HOLON_AGENT=<runner>"
    assert by_name["model"].fix == "HOLON_MODEL=<model>"
    assert by_name["credential_source"].fix == "HOLON_AGENT_KEY=<key>"
    _assert_single_line_fixes(report)
    text = "\n".join(format_setup_lines(report))
    for item in report.items:
        assert item.name in text
        assert item.fix in text


def test_image_inspect_refusal_marks_needed_images_unknown_without_aborting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = "claude-agent"
    selection = ImageSelection(runner)
    monkeypatch.setattr(image_setup_docker, "require_docker_for_build", lambda run=None: None)
    monkeypatch.setattr(
        image_setup,
        "read_image_statuses",
        lambda **_kwargs: (_ for _ in ()).throw(CliRefusal("Error: image inspect refused")),
    )
    outcome = ResolutionOutcome(runner=runner, model="claude-opus-5-5")

    report = collect_setup_report(outcome, env={}, gh_run=_fake_gh_missing)

    by_name = {item.name: item for item in report.items}
    assert by_name["docker"].ok is True
    for image in selection.images:
        assert by_name[image].state == "unknown"
        assert by_name[image].ok is False
        assert by_name[image].fix == f"holon setup --agent {runner}"
    assert "github_auth" in by_name
    assert "runner" in by_name
    assert "model" in by_name
    assert "credential_source" in by_name
    _assert_single_line_fixes(report)


def test_missing_and_stale_images_report_selection_repeat_command(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = "pi-agent"
    selection = ImageSelection(runner)
    monkeypatch.setattr(image_setup_docker, "require_docker_for_build", lambda run=None: None)
    statuses = [
        ImageStatus(selection.images[0], ImageState.PRESENT),
        ImageStatus(selection.images[1], ImageState.MISSING),
        ImageStatus(selection.images[2], ImageState.STALE, "source commit mismatch"),
    ]
    monkeypatch.setattr(image_setup, "read_image_statuses", lambda **_kwargs: statuses)
    outcome = ResolutionOutcome(runner=runner, model="claude-opus-5-5")

    report = collect_setup_report(outcome, env={"HOLON_LOCAL_LLM": "1"}, gh_run=_fake_gh_found(make_gh_probe()))

    by_name = {item.name: item for item in report.items}
    assert by_name[selection.images[0]].state == "present"
    assert by_name[selection.images[0]].fix == ""
    assert by_name[selection.images[1]].state == "missing"
    assert by_name[selection.images[1]].fix == f"holon setup --agent {runner}"
    assert by_name[selection.images[2]].state == "stale"
    assert by_name[selection.images[2]].fix == f"holon setup --agent {runner}"
    assert by_name["credential_source"].ok is True
    assert by_name["credential_source"].detail == "source=local_llm"
    _assert_single_line_fixes(report)


def test_model_and_credential_fixes_follow_runner_spec(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(image_setup_docker, "require_docker_for_build", lambda run=None: None)
    monkeypatch.setattr(
        image_setup,
        "read_image_statuses",
        lambda run=None, package_dir=image_setup.PACKAGE_DIR, selection=EVERY_IMAGE: _present_statuses(selection),
    )
    monkeypatch.setattr(claude_keychain, "lookup_token", lambda: KeychainLookup(LookupStatus.MISSING))

    generic_runner = next(agent_id for agent_id, spec in RUNNER_SPECS.items() if spec.accepts_generic_agent_key)
    oauth_runner = next(agent_id for agent_id, spec in RUNNER_SPECS.items() if not spec.accepts_generic_agent_key)

    missing_model_report = collect_setup_report(
        ResolutionOutcome(runner=f"{generic_runner}-agent", model_error="no model", model_error_state="missing"),
        env={},
        gh_run=_fake_gh_missing,
    )
    by_name_generic = {item.name: item for item in missing_model_report.items}
    assert by_name_generic["model"].fix == f"HOLON_MODEL={DEFAULT_MODELS[generic_runner]}"
    assert by_name_generic["credential_source"].fix == "HOLON_AGENT_KEY=<key>"

    invalid_model_report = collect_setup_report(
        ResolutionOutcome(runner=f"{oauth_runner}-agent", model_error="bad model", model_error_state="invalid"),
        env={},
        gh_run=_fake_gh_missing,
    )
    by_name_oauth = {item.name: item for item in invalid_model_report.items}
    assert by_name_oauth["model"].fix == f"holon models --agent {oauth_runner}"
    assert by_name_oauth["credential_source"].fix == "HOLON_AGENT_OAUTH_TOKEN=<token>"


def test_run_image_fix_builds_images_only_and_catches_cli_refusal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    user_env = tmp_path / ".holon" / ".env"
    user_env.parent.mkdir(parents=True)
    original_env_text = "HOLON_AGENT=pi\n"
    user_env.write_text(original_env_text, encoding="utf-8")
    env_snapshot = {var.name: env_value(var.name) for var in env_registry.ENVIRONMENT_VARIABLES}

    built_selections: list[ImageSelection] = []

    monkeypatch.setattr(
        image_setup,
        "build_selected_images",
        lambda selection, run=None, package_dir=image_setup.PACKAGE_DIR: built_selections.append(selection),
    )
    monkeypatch.setattr(
        claude_keychain, "lookup_token", lambda: (_ for _ in ()).throw(AssertionError("keychain must not be touched"))
    )
    monkeypatch.setattr(
        github_token,
        "resolve_github_token",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("github auth must not be touched")),
    )

    assert run_image_fix("pi-agent") is None
    assert run_image_fix(None) is None
    assert built_selections == [ImageSelection("pi-agent"), EVERY_IMAGE]
    assert user_env.read_text(encoding="utf-8") == original_env_text
    assert {var.name: env_value(var.name) for var in env_registry.ENVIRONMENT_VARIABLES} == env_snapshot

    secret = make_gh_probe()
    monkeypatch.setenv("GITHUB_TOKEN", secret)

    def _refuse_build(selection: ImageSelection, run=None, package_dir=image_setup.PACKAGE_DIR) -> None:
        raise CliRefusal(f"Error: build failed with token {secret}")

    monkeypatch.setattr(image_setup, "build_selected_images", _refuse_build)
    fix_error = run_image_fix("pi-agent")
    assert fix_error is not None
    assert_no_fragment(fix_error, secret)


@pytest.mark.parametrize(
    ("secret_var", "runner"),
    [
        ("GITHUB_TOKEN", "antigravity-agent"),
        ("GH_TOKEN", "antigravity-agent"),
        ("HOLON_AGENT_KEY", "antigravity-agent"),
        ("HOLON_AGENT_OAUTH_TOKEN", "claude-agent"),
        ("CLAUDE_CODE_OAUTH_TOKEN", "claude-agent"),
        ("ANTHROPIC_API_KEY", "claude-agent"),
    ],
)
def test_setup_report_never_leaks_env_secrets_on_passing_or_failing_paths(
    monkeypatch: pytest.MonkeyPatch, secret_var: str, runner: str
) -> None:
    secret = make_gh_probe() if secret_var in ("GITHUB_TOKEN", "GH_TOKEN") else make_probe("s")
    env = {secret_var: secret}
    monkeypatch.setenv(secret_var, secret)
    monkeypatch.setattr(claude_keychain, "lookup_token", lambda: KeychainLookup(LookupStatus.MISSING))
    monkeypatch.setattr(image_setup_docker, "require_docker_for_build", lambda run=None: None)
    monkeypatch.setattr(
        image_setup,
        "read_image_statuses",
        lambda run=None, package_dir=image_setup.PACKAGE_DIR, selection=EVERY_IMAGE: _present_statuses(selection),
    )

    passing = collect_setup_report(ResolutionOutcome(runner=runner, model="m"), env=env, gh_run=_fake_gh_missing)
    passing_blob = "\n".join(format_setup_lines(passing)) + "\n" + json.dumps(passing.to_dict())
    assert_no_fragment(passing_blob, secret)

    def _fail_with_secret(run=None) -> None:
        raise CliRefusal(f"Error: daemon failed carrying {secret}")

    monkeypatch.setattr(image_setup_docker, "require_docker_for_build", _fail_with_secret)
    failing = collect_setup_report(
        ResolutionOutcome(runner_error=f"bad runner {secret}", model_error=f"bad model {secret}"),
        env=env,
        gh_run=_fake_gh_missing,
    )
    failing_blob = "\n".join(format_setup_lines(failing)) + "\n" + json.dumps(failing.to_dict())
    assert_no_fragment(failing_blob, secret)


def test_setup_report_never_leaks_keychain_token(monkeypatch: pytest.MonkeyPatch) -> None:
    keychain_token = make_probe("k")
    monkeypatch.setattr(claude_keychain, "lookup_token", lambda: KeychainLookup(LookupStatus.FOUND, keychain_token))
    monkeypatch.setattr(image_setup_docker, "require_docker_for_build", lambda run=None: None)
    monkeypatch.setattr(
        image_setup,
        "read_image_statuses",
        lambda run=None, package_dir=image_setup.PACKAGE_DIR, selection=EVERY_IMAGE: _present_statuses(selection),
    )

    report = collect_setup_report(
        ResolutionOutcome(runner="claude-agent", model="claude-opus-5-5"),
        env={},
        gh_run=_fake_gh_found(make_gh_probe()),
    )
    blob = "\n".join(format_setup_lines(report)) + "\n" + json.dumps(report.to_dict())
    assert "source=keychain" in blob
    assert_no_fragment(blob, keychain_token)


def test_format_setup_lines_includes_fix_error_and_only_failing_fixes() -> None:
    report = SetupReport(
        items=(
            SetupItem("docker", "ok", True, "ready", ""),
            SetupItem("github_auth", "missing", False, "no token found", GITHUB_AUTH_FIX),
        ),
        fix_error="buildx bake failed\nsecond line",
    )
    lines = format_setup_lines(report)
    assert lines[0] == "Setup:"
    assert "fix: buildx bake failed" in lines[1]
    assert "fix:" not in lines[2]
    assert f"- fix: {GITHUB_AUTH_FIX}" in lines[3]
