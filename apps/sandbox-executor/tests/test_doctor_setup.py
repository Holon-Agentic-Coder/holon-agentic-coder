from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from sandbox_executor import claude_keychain, doctor_setup, env_resolve, image_setup
from sandbox_executor.agent_defaults import DEFAULT_MODELS
from sandbox_executor.claude_keychain import KeychainLookup, LookupStatus
from sandbox_executor.doctor_setup import (
    ResolutionOutcome,
    SetupItem,
    collect_setup_report,
    format_setup_lines,
    run_image_fix,
)
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.image_setup import EVERY_IMAGE, ImageSelection, ImageState, ImageStatus
from sandbox_executor.runners import RUNNER_SPECS

from tests.leak_assertions import assert_no_fragment, make_gh_probe, make_probe

_NO_GH_RESULT = subprocess.CompletedProcess(["gh", "auth", "token"], 1, stdout="", stderr="not logged in")
_GENERIC_KEY_RUNNER = next(spec.agent_id for spec in RUNNER_SPECS.values() if spec.accepts_generic_agent_key)
_OAUTH_RUNNER = next(spec.agent_id for spec in RUNNER_SPECS.values() if not spec.accepts_generic_agent_key)
_LOCAL_GATEWAY_RUNNER = next(spec.agent_id for spec in RUNNER_SPECS.values() if spec.supports_local_gateway)


def _assert_single_line_fix(item: SetupItem) -> None:
    if item.ok:
        assert item.fix == ""
    else:
        assert item.fix
        assert "\n" not in item.fix


def test_all_items_collected_in_fixed_order_when_everything_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = f"{_GENERIC_KEY_RUNNER}-agent"
    model = DEFAULT_MODELS[_GENERIC_KEY_RUNNER]
    selection = ImageSelection(runner)
    monkeypatch.setattr(doctor_setup, "require_docker_for_build", lambda run=None: None)
    monkeypatch.setattr(
        doctor_setup,
        "read_image_statuses",
        lambda run=None, selection=EVERY_IMAGE: [ImageStatus(image, ImageState.PRESENT) for image in selection.images],
    )
    env = {"GITHUB_TOKEN": make_gh_probe(), "HOLON_AGENT_KEY": make_probe("k")}
    report = collect_setup_report(
        ResolutionOutcome(runner=runner, model=model), env=env, gh_run=lambda _argv: _NO_GH_RESULT
    )
    assert report.ok
    assert [item.name for item in report.items] == [
        "docker",
        *selection.images,
        "github_auth",
        "runner",
        "model",
        "credential_source",
    ]
    for item in report.items:
        assert item.ok
        _assert_single_line_fix(item)
    payload = report.to_dict()
    assert payload["ok"] is True
    assert [entry["name"] for entry in payload["items"]] == [item.name for item in report.items]
    text = "\n".join(format_setup_lines(report))
    assert text.startswith("Setup:\n")
    for item in report.items:
        assert f"  {item.name}: {item.state}" in text
        assert "fix:" not in text


def test_all_items_collected_in_one_run_when_everything_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        doctor_setup,
        "require_docker_for_build",
        lambda run=None: (_ for _ in ()).throw(CliRefusal("Error: 'docker' is not on the PATH.")),
    )
    report = collect_setup_report(
        ResolutionOutcome(runner_error="Agent runner is mandatory", model_error="Model is mandatory"),
        env={},
        gh_run=lambda _argv: _NO_GH_RESULT,
    )
    assert not report.ok
    assert [item.name for item in report.items] == [
        "docker",
        *EVERY_IMAGE.images,
        "github_auth",
        "runner",
        "model",
        "credential_source",
    ]
    by_name = {item.name: item for item in report.items}
    assert by_name["docker"].state == "failing"
    for image in EVERY_IMAGE.images:
        assert by_name[image].state == "unknown"
        assert by_name[image].ok is False
        assert by_name[image].fix == "holon setup --all"
    assert by_name["github_auth"].fix == "gh auth login -h github.com -s workflow"
    assert by_name["runner"].fix == "HOLON_AGENT=<runner>"
    assert by_name["model"].fix == "HOLON_MODEL=<model>"
    assert by_name["credential_source"].fix == "HOLON_AGENT_KEY=<key>"
    for item in report.items:
        assert not item.ok
        _assert_single_line_fix(item)
    text = "\n".join(format_setup_lines(report))
    for item in report.items:
        assert f"fix: {item.fix}" in text


def test_image_states_missing_stale_and_inspect_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    runner_id = _GENERIC_KEY_RUNNER
    runner = f"{runner_id}-agent"
    selection = ImageSelection(runner)
    monkeypatch.setattr(doctor_setup, "require_docker_for_build", lambda run=None: None)
    monkeypatch.setattr(
        doctor_setup,
        "read_image_statuses",
        lambda run=None, selection=EVERY_IMAGE: [
            ImageStatus(selection.images[0], ImageState.PRESENT),
            ImageStatus(selection.images[1], ImageState.MISSING),
            ImageStatus(selection.images[2], ImageState.STALE, "digest mismatch"),
        ],
    )
    report = collect_setup_report(
        ResolutionOutcome(runner=runner, model=DEFAULT_MODELS[runner_id]),
        env={"GITHUB_TOKEN": make_gh_probe(), "HOLON_AGENT_KEY": make_probe("k")},
        gh_run=lambda _argv: _NO_GH_RESULT,
    )
    assert not report.ok
    by_name = {item.name: item for item in report.items}
    assert by_name[selection.images[0]].state == "present" and by_name[selection.images[0]].fix == ""
    assert by_name[selection.images[1]].state == "missing"
    assert by_name[selection.images[1]].fix == f"holon setup --agent {runner}"
    assert by_name[selection.images[2]].state == "stale"
    assert by_name[selection.images[2]].fix == f"holon setup --agent {runner}"

    monkeypatch.setattr(
        doctor_setup,
        "read_image_statuses",
        lambda run=None, selection=EVERY_IMAGE: (_ for _ in ()).throw(CliRefusal("Error: inspect failed")),
    )
    refused = collect_setup_report(
        ResolutionOutcome(runner=runner, model=DEFAULT_MODELS[runner_id]),
        env={"GITHUB_TOKEN": make_gh_probe(), "HOLON_AGENT_KEY": make_probe("k")},
        gh_run=lambda _argv: _NO_GH_RESULT,
    )
    assert not refused.ok
    refused_by_name = {item.name: item for item in refused.items}
    for image in selection.images:
        assert refused_by_name[image].state == "unknown"
        assert refused_by_name[image].ok is False
        assert refused_by_name[image].fix == f"holon setup --agent {runner}"


def test_model_and_credential_fixes_follow_runner_spec(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor_setup, "require_docker_for_build", lambda run=None: None)
    monkeypatch.setattr(
        doctor_setup,
        "read_image_statuses",
        lambda run=None, selection=EVERY_IMAGE: [ImageStatus(image, ImageState.PRESENT) for image in selection.images],
    )
    monkeypatch.setattr(claude_keychain, "lookup_token", lambda: KeychainLookup(LookupStatus.MISSING))

    generic_id = _GENERIC_KEY_RUNNER
    missing_model_report = collect_setup_report(
        ResolutionOutcome(runner=f"{generic_id}-agent", model_error="Model is mandatory", model_invalid=False),
        env={},
        gh_run=lambda _argv: _NO_GH_RESULT,
    )
    by_name = {item.name: item for item in missing_model_report.items}
    assert by_name["model"].state == "missing"
    assert by_name["model"].fix == f"HOLON_MODEL={DEFAULT_MODELS[generic_id]}"
    assert by_name["credential_source"].fix == "HOLON_AGENT_KEY=<key>"

    oauth_id = _OAUTH_RUNNER
    invalid_model_report = collect_setup_report(
        ResolutionOutcome(runner=f"{oauth_id}-agent", model_error="Unrecognised model", model_invalid=True),
        env={},
        gh_run=lambda _argv: _NO_GH_RESULT,
    )
    oauth_by_name = {item.name: item for item in invalid_model_report.items}
    assert oauth_by_name["model"].state == "invalid"
    assert oauth_by_name["model"].fix == f"holon models --agent {oauth_id}"
    assert oauth_by_name["credential_source"].fix == "HOLON_AGENT_OAUTH_TOKEN=<token>"

    local_id = _LOCAL_GATEWAY_RUNNER
    local_report = collect_setup_report(
        ResolutionOutcome(runner=f"{local_id}-agent", model=DEFAULT_MODELS[local_id]),
        env={"HOLON_LOCAL_LLM": "1", "GITHUB_TOKEN": make_gh_probe()},
        gh_run=lambda _argv: _NO_GH_RESULT,
    )
    local_by_name = {item.name: item for item in local_report.items}
    assert local_by_name["credential_source"].ok is True
    assert local_by_name["credential_source"].detail == "source=local_llm"


def test_run_image_fix_builds_only_images_and_touches_no_other_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env_file = tmp_path / ".holon" / ".env"
    env_file.parent.mkdir(parents=True)
    env_file.write_text("HOLON_X=1\n", encoding="utf-8")
    tracked_vars = ("HOLON_AGENT", "HOLON_MODEL", "HOLON_AGENT_KEY", "HOLON_AGENT_OAUTH_TOKEN")
    before_env = {name: env_resolve.env_value(name) for name in tracked_vars}

    keychain_calls: list[str] = []
    monkeypatch.setattr(claude_keychain, "lookup_token", lambda: keychain_calls.append("called"))

    built: list[ImageSelection] = []
    monkeypatch.setattr(
        doctor_setup,
        "build_selected_images",
        lambda selection, run=None: built.append(selection),
    )

    runner = f"{_GENERIC_KEY_RUNNER}-agent"
    assert run_image_fix(runner) is None
    assert built == [ImageSelection(runner)]
    assert run_image_fix(None) is None
    assert built == [ImageSelection(runner), EVERY_IMAGE]

    assert env_file.read_text(encoding="utf-8") == "HOLON_X=1\n"
    assert {name: env_resolve.env_value(name) for name in tracked_vars} == before_env
    assert keychain_calls == []


def test_run_image_fix_catches_and_redacts_cli_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = make_gh_probe()
    monkeypatch.setenv("GITHUB_TOKEN", secret)
    monkeypatch.setattr(
        doctor_setup,
        "build_selected_images",
        lambda selection, run=None: (_ for _ in ()).throw(CliRefusal(f"Error: bake failed with {secret}")),
    )
    message = run_image_fix(None)
    assert message is not None
    assert "bake failed" in message
    assert_no_fragment(message, secret)


def test_no_secret_value_leaks_on_passing_or_failing_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    secrets = {
        "GITHUB_TOKEN": make_gh_probe("ghp_"),
        "GH_TOKEN": make_gh_probe("gho_"),
        "HOLON_AGENT_KEY": make_probe("a"),
        "HOLON_AGENT_OAUTH_TOKEN": make_probe("o"),
        "CLAUDE_CODE_OAUTH_TOKEN": make_probe("c"),
        "ANTHROPIC_API_KEY": f"sk-ant-{make_probe('k')}",
        "keychain_token": f"sk-ant-oat01-{make_probe('x')}",
    }
    monkeypatch.setattr(
        claude_keychain, "lookup_token", lambda: KeychainLookup(LookupStatus.FOUND, secrets["keychain_token"])
    )
    monkeypatch.setattr(doctor_setup, "require_docker_for_build", lambda run=None: None)
    monkeypatch.setattr(
        doctor_setup,
        "read_image_statuses",
        lambda run=None, selection=EVERY_IMAGE: [ImageStatus(image, ImageState.PRESENT) for image in selection.images],
    )

    oauth_id = _OAUTH_RUNNER
    env = {k: v for k, v in secrets.items() if k != "keychain_token"}
    gh_ok_result = subprocess.CompletedProcess(
        ["gh", "auth", "token"], 0, stdout=f"{secrets['GITHUB_TOKEN']}\n", stderr=""
    )
    passing = collect_setup_report(
        ResolutionOutcome(runner=f"{oauth_id}-agent", model=DEFAULT_MODELS[oauth_id]),
        env=env,
        gh_run=lambda _argv: gh_ok_result,
    )
    passing_blob = "\n".join(format_setup_lines(passing)) + "\n" + json.dumps(passing.to_dict())
    for value in secrets.values():
        assert_no_fragment(passing_blob, value)

    # why: also exercise the keychain lookup path when env credential vars are absent
    keychain_passing = collect_setup_report(
        ResolutionOutcome(runner=f"{oauth_id}-agent", model=DEFAULT_MODELS[oauth_id]),
        env={},
        gh_run=lambda _argv: gh_ok_result,
    )
    keychain_blob = "\n".join(format_setup_lines(keychain_passing)) + "\n" + json.dumps(keychain_passing.to_dict())
    assert_no_fragment(keychain_blob, secrets["keychain_token"])
    assert_no_fragment(keychain_blob, secrets["GITHUB_TOKEN"])

    leaked_error = " ".join(f"{name}={value}" for name, value in secrets.items())
    monkeypatch.setattr(
        doctor_setup,
        "require_docker_for_build",
        lambda run=None: (_ for _ in ()).throw(CliRefusal(f"Error: docker failed {leaked_error}")),
    )
    failing = collect_setup_report(
        ResolutionOutcome(runner_error=f"bad runner {leaked_error}", model_error=f"bad model {leaked_error}"),
        env=env,
        gh_run=lambda _argv: _NO_GH_RESULT,
        fix_error=f"fix failed {leaked_error}",
    )
    failing_blob = "\n".join(format_setup_lines(failing)) + "\n" + json.dumps(failing.to_dict())
    for value in secrets.values():
        assert_no_fragment(failing_blob, value)


def test_read_image_statuses_honours_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    inspected: list[str] = []
    monkeypatch.setattr(image_setup, "require_docker_daemon", lambda run=None: None)
    monkeypatch.setattr(image_setup, "read_image_labels", lambda image, run=None: inspected.append(image) or None)
    selection = ImageSelection(f"{_GENERIC_KEY_RUNNER}-agent")
    statuses = image_setup.read_image_statuses(selection=selection)
    assert [status.image for status in statuses] == list(selection.images)
    assert inspected == list(selection.images)
