from __future__ import annotations

from pathlib import Path

import pytest
from sandbox_executor import (
    claude_keychain,
    credential_source,
    doctor_setup,
    env_resolve,
    github_token,
    image_setup,
    image_setup_docker,
)
from sandbox_executor.agent_defaults import DEFAULT_MODELS
from sandbox_executor.claude_keychain import KeychainLookup, LookupStatus
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.image_setup import EVERY_IMAGE, ImageSelection, ImageState, ImageStatus
from sandbox_executor.runners import RUNNER_SPECS, RunnerSpec

from tests.leak_assertions import assert_no_fragment, make_gh_probe, make_probe

GENERIC_KEY_RUNNER = next(agent_id for agent_id, spec in RUNNER_SPECS.items() if spec.accepts_generic_agent_key)
OAUTH_ONLY_RUNNER = next(agent_id for agent_id, spec in RUNNER_SPECS.items() if not spec.accepts_generic_agent_key)
LOCAL_GATEWAY_RUNNER = next(agent_id for agent_id, spec in RUNNER_SPECS.items() if spec.supports_local_gateway)


def _present_statuses(selection: ImageSelection) -> list[ImageStatus]:
    return [ImageStatus(image, ImageState.PRESENT) for image in selection.images]


def _stub_ready_docker(
    monkeypatch: pytest.MonkeyPatch,
    statuses: list[ImageStatus] | None = None,
) -> None:
    monkeypatch.setattr(image_setup_docker, "require_docker_for_build", lambda *_a, **_kw: None)

    def _read_statuses(*_args: object, selection: ImageSelection = EVERY_IMAGE, **_kwargs: object) -> list[ImageStatus]:
        return _present_statuses(selection) if statuses is None else statuses

    monkeypatch.setattr(image_setup, "read_image_statuses", _read_statuses)


def test_collect_setup_report_fixed_order_and_passing_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_ready_docker(monkeypatch)
    gh_probe = make_gh_probe()
    key_probe = make_probe("k")
    env = {"GITHUB_TOKEN": gh_probe, "HOLON_AGENT_KEY": key_probe}
    resolution = doctor_setup.SetupResolution(
        runner=f"{GENERIC_KEY_RUNNER}-agent",
        model=DEFAULT_MODELS[GENERIC_KEY_RUNNER],
    )

    report = doctor_setup.collect_setup_report(resolution, env=env)
    payload = report.to_dict()
    expected_images = ImageSelection(GENERIC_KEY_RUNNER).images
    expected_names = ["docker", *expected_images, "github_auth", "runner", "model", "credential_source"]

    assert report.ok is True
    assert payload["ok"] is True
    assert [item.name for item in report.items] == expected_names
    assert [item["name"] for item in payload["items"]] == expected_names
    assert all(item.ok and item.fix == "" for item in report.items)

    lines = doctor_setup.format_setup_lines(report)
    assert lines[0] == "Setup:"
    assert [line.split(":", 1)[0].strip() for line in lines[1:]] == expected_names
    assert all("fix:" not in line for line in lines)


def test_docker_failure_records_unknown_images_and_still_checks_remaining_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        image_setup_docker,
        "require_docker_for_build",
        lambda *_a, **_kw: (_ for _ in ()).throw(CliRefusal("Error: docker daemon not reachable")),
    )
    monkeypatch.setattr(
        image_setup,
        "read_image_statuses",
        lambda *_a, **_kw: pytest.fail("read_image_statuses must not run when docker check fails"),
    )
    monkeypatch.setattr(github_token, "resolve_github_token", lambda **_kw: (None, "none"))
    monkeypatch.setattr(claude_keychain, "lookup_token", lambda: KeychainLookup(LookupStatus.MISSING))

    resolution = doctor_setup.SetupResolution(runner_error="Agent runner is mandatory")
    report = doctor_setup.collect_setup_report(resolution, env={})
    by_name = {item.name: item for item in report.items}

    assert report.ok is False
    assert [item.name for item in report.items] == [
        "docker",
        *EVERY_IMAGE.images,
        "github_auth",
        "runner",
        "model",
        "credential_source",
    ]
    assert by_name["docker"].state == "missing"
    assert by_name["docker"].fix == doctor_setup.DOCKER_FIX
    for image in EVERY_IMAGE.images:
        assert by_name[image].state == "unknown"
        assert by_name[image].ok is False
        assert by_name[image].fix == EVERY_IMAGE.repeat_command
    assert by_name["github_auth"].fix == doctor_setup.GITHUB_AUTH_FIX
    assert by_name["runner"].fix == doctor_setup.RUNNER_FIX
    assert by_name["model"].fix == doctor_setup.GENERIC_MODEL_FIX
    assert by_name["credential_source"].fix == doctor_setup.GENERIC_KEY_FIX


def test_image_inspection_refusal_marks_all_selected_images_unknown_and_continues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(image_setup_docker, "require_docker_for_build", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        image_setup,
        "read_image_statuses",
        lambda *_a, **_kw: (_ for _ in ()).throw(CliRefusal("Error: image inspect failed")),
    )
    monkeypatch.setattr(github_token, "resolve_github_token", lambda **_kw: (make_gh_probe(), "gh"))

    resolution = doctor_setup.SetupResolution(
        runner=f"{GENERIC_KEY_RUNNER}-agent",
        model=DEFAULT_MODELS[GENERIC_KEY_RUNNER],
    )
    report = doctor_setup.collect_setup_report(resolution, env={"HOLON_AGENT_KEY": make_probe("k")})
    by_name = {item.name: item for item in report.items}
    selection = ImageSelection(GENERIC_KEY_RUNNER)

    assert report.ok is False
    assert by_name["docker"].ok is True
    for image in selection.images:
        assert by_name[image].state == "unknown"
        assert by_name[image].ok is False
        assert by_name[image].fix == selection.repeat_command
    assert by_name["github_auth"].ok is True
    assert by_name["runner"].ok is True
    assert by_name["model"].ok is True
    assert by_name["credential_source"].ok is True


def test_missing_and_stale_images_report_single_setup_command_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    selection = ImageSelection(GENERIC_KEY_RUNNER)
    statuses = [
        ImageStatus(selection.images[0], ImageState.PRESENT),
        ImageStatus(selection.images[1], ImageState.MISSING),
        ImageStatus(selection.images[2], ImageState.STALE, "built from another commit"),
    ]
    _stub_ready_docker(monkeypatch, statuses=statuses)
    monkeypatch.setattr(github_token, "resolve_github_token", lambda **_kw: (make_gh_probe(), "GITHUB_TOKEN"))

    resolution = doctor_setup.SetupResolution(
        runner=f"{GENERIC_KEY_RUNNER}-agent",
        model=DEFAULT_MODELS[GENERIC_KEY_RUNNER],
    )
    report = doctor_setup.collect_setup_report(resolution, env={"HOLON_AGENT_KEY": make_probe("k")})
    by_name = {item.name: item for item in report.items}

    assert report.ok is False
    assert by_name[selection.images[0]].ok is True
    assert by_name[selection.images[0]].fix == ""
    assert by_name[selection.images[1]].state == "missing"
    assert by_name[selection.images[1]].fix == f"holon setup --agent {GENERIC_KEY_RUNNER}"
    assert by_name[selection.images[2]].state == "stale"
    assert by_name[selection.images[2]].fix == f"holon setup --agent {GENERIC_KEY_RUNNER}"
    text = "\n".join(doctor_setup.format_setup_lines(report))
    assert f"-> fix: holon setup --agent {GENERIC_KEY_RUNNER}" in text


def test_model_and_credential_fixes_reflect_runner_spec_attributes(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_ready_docker(monkeypatch)
    monkeypatch.setattr(github_token, "resolve_github_token", lambda **_kw: (make_gh_probe(), "GITHUB_TOKEN"))
    monkeypatch.setattr(claude_keychain, "lookup_token", lambda: KeychainLookup(LookupStatus.MISSING))
    monkeypatch.setattr(credential_source, "runner_credential_source", lambda *_a, **_kw: "none")
    monkeypatch.setattr(RunnerSpec, "check_credentials", lambda _self: "missing")

    missing_model_report = doctor_setup.collect_setup_report(
        doctor_setup.SetupResolution(runner=f"{GENERIC_KEY_RUNNER}-agent", model_error="Model is mandatory"),
        env={},
    )
    missing_items = {item.name: item for item in missing_model_report.items}
    assert missing_items["model"].state == "missing"
    assert missing_items["model"].fix == f"HOLON_MODEL={DEFAULT_MODELS[GENERIC_KEY_RUNNER]}"
    assert missing_items["credential_source"].fix == doctor_setup.GENERIC_KEY_FIX

    invalid_model_report = doctor_setup.collect_setup_report(
        doctor_setup.SetupResolution(
            runner=f"{OAUTH_ONLY_RUNNER}-agent",
            model_error="Unrecognised model 'bad'",
            model_unrecognised=True,
        ),
        env={},
    )
    invalid_items = {item.name: item for item in invalid_model_report.items}
    assert invalid_items["model"].state == "invalid"
    assert invalid_items["model"].fix == f"holon models --agent {OAUTH_ONLY_RUNNER}"
    assert invalid_items["credential_source"].fix == doctor_setup.OAUTH_TOKEN_FIX


def test_local_gateway_satisfies_credential_source_when_supported(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_ready_docker(monkeypatch)
    monkeypatch.setattr(github_token, "resolve_github_token", lambda **_kw: (make_gh_probe(), "GITHUB_TOKEN"))
    monkeypatch.setattr(credential_source, "runner_credential_source", lambda *_a, **_kw: "none")
    monkeypatch.setattr(RunnerSpec, "check_credentials", lambda _self: "missing")

    resolution = doctor_setup.SetupResolution(
        runner=f"{LOCAL_GATEWAY_RUNNER}-agent",
        model=DEFAULT_MODELS[LOCAL_GATEWAY_RUNNER],
    )
    report = doctor_setup.collect_setup_report(resolution, env={"HOLON_LOCAL_LLM": "1"})
    by_name = {item.name: item for item in report.items}

    assert by_name["credential_source"].ok is True
    assert by_name["credential_source"].detail == "source=local_gateway"
    assert by_name["credential_source"].fix == ""


def test_run_image_fix_builds_selected_images_only_and_handles_refusal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("HOLON_AGENT=pi\n", encoding="utf-8")
    checked_vars = ("HOLON_AGENT", "HOLON_MODEL", "HOLON_AGENT_KEY", "HOLON_AGENT_OAUTH_TOKEN")
    env_before = {name: env_resolve.env_value(name) for name in checked_vars}
    built_selections: list[ImageSelection] = []

    monkeypatch.setattr(
        image_setup,
        "build_selected_images",
        lambda selection, *_a, **_kw: built_selections.append(selection),
    )

    assert doctor_setup.run_image_fix(f"{GENERIC_KEY_RUNNER}-agent") is None
    assert doctor_setup.run_image_fix(None) is None
    assert built_selections == [ImageSelection(GENERIC_KEY_RUNNER), EVERY_IMAGE]
    assert env_file.read_text(encoding="utf-8") == "HOLON_AGENT=pi\n"
    assert {name: env_resolve.env_value(name) for name in checked_vars} == env_before

    secret = make_probe("s")
    monkeypatch.setenv("HOLON_AGENT_KEY", secret)
    monkeypatch.setattr(
        image_setup,
        "build_selected_images",
        lambda *_a, **_kw: (_ for _ in ()).throw(CliRefusal(f"Error: bake failed with {secret}")),
    )
    error = doctor_setup.run_image_fix(f"{GENERIC_KEY_RUNNER}-agent")
    assert error is not None
    assert "bake failed" in error
    assert_no_fragment(error, secret)


def test_setup_report_never_leaks_any_secret_value(monkeypatch: pytest.MonkeyPatch) -> None:
    secrets = {
        "GITHUB_TOKEN": make_gh_probe(),
        "GH_TOKEN": make_gh_probe(),
        "HOLON_AGENT_KEY": make_probe("a"),
        "HOLON_AGENT_OAUTH_TOKEN": make_probe("o"),
        "CLAUDE_CODE_OAUTH_TOKEN": make_probe("c"),
        "ANTHROPIC_API_KEY": make_probe("k"),
    }
    keychain_token = make_probe("y")
    for key, value in secrets.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(claude_keychain, "lookup_token", lambda: KeychainLookup(LookupStatus.FOUND, keychain_token))

    _stub_ready_docker(monkeypatch)
    passing_report = doctor_setup.collect_setup_report(
        doctor_setup.SetupResolution(runner=f"{OAUTH_ONLY_RUNNER}-agent", model=DEFAULT_MODELS[OAUTH_ONLY_RUNNER]),
        env=secrets,
    )
    passing_text = "\n".join(doctor_setup.format_setup_lines(passing_report)) + str(passing_report.to_dict())

    leaked_error = " ".join(secrets.values()) + " " + keychain_token
    monkeypatch.setattr(
        image_setup_docker,
        "require_docker_for_build",
        lambda *_a, **_kw: (_ for _ in ()).throw(CliRefusal(f"Error: docker failed {leaked_error}")),
    )
    failing_report = doctor_setup.collect_setup_report(
        doctor_setup.SetupResolution(runner_error=f"bad runner {leaked_error}"),
        env=secrets,
    )
    failing_text = "\n".join(doctor_setup.format_setup_lines(failing_report)) + str(failing_report.to_dict())

    for value in (*secrets.values(), keychain_token):
        assert_no_fragment(passing_text, value)
    for value in secrets.values():
        assert_no_fragment(failing_text, value)
