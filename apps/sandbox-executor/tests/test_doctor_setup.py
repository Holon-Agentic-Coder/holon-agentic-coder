from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from sandbox_executor import claude_keychain, doctor_setup, image_setup, image_setup_docker
from sandbox_executor.agent_defaults import DEFAULT_MODELS, Resolution
from sandbox_executor.claude_keychain import KeychainLookup, LookupStatus
from sandbox_executor.env_resolve import env_value
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.runners import RUNNER_SPECS, RunnerSpec

from tests.leak_assertions import assert_no_fragment, make_gh_probe, make_probe

_GH_MISSING_RESULT = subprocess.CompletedProcess(["gh", "auth", "token"], 1, stdout="", stderr="not logged in")


def _ok_resolution(agent: str = "pi-agent", model: str = "claude-opus-5-5") -> doctor_setup.SetupResolution:
    agent_res = Resolution(agent, "flag", "--agent")
    model_res = Resolution(model, "flag", "--model")
    return doctor_setup.SetupResolution(agent=agent_res, model=model_res)


def _ok_image_statuses(selection: image_setup.ImageSelection) -> list[image_setup.ImageStatus]:
    return [image_setup.ImageStatus(image, image_setup.ImageState.PRESENT) for image in selection.images]


def test_all_setup_items_pass_in_fixed_order_and_match_text_and_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(image_setup_docker, "require_docker_for_build", lambda _run=None: None)
    monkeypatch.setattr(
        image_setup,
        "read_image_statuses",
        lambda run=None, package_dir=None, selection=image_setup.EVERY_IMAGE: _ok_image_statuses(selection),
    )
    gh_token = make_gh_probe()
    agent_key = make_probe("k")
    deps = doctor_setup.SetupProbeDeps(
        env={"GITHUB_TOKEN": gh_token, "HOLON_AGENT_KEY": agent_key},
        gh_run=lambda _argv: _GH_MISSING_RESULT,
    )

    report = doctor_setup.collect_setup_report(_ok_resolution("pi-agent", "claude-opus-5-5"), deps)

    assert report.ok is True
    expected_names = [
        "docker",
        "holon/base",
        "holon/orchestrator",
        "holon/agent-pi",
        "github_auth",
        "runner",
        "model",
        "credentials",
    ]
    assert [item.name for item in report.items] == expected_names
    assert all(item.ok and item.fix == "" for item in report.items)
    payload = report.to_dict()
    assert payload["ok"] is True
    assert [item["name"] for item in payload["items"]] == expected_names
    lines = doctor_setup.format_setup_lines(report)
    assert lines[0] == "setup:"
    text = "\n".join(lines)
    for item in report.items:
        assert f"  {item.name}: {item.state} - {item.detail}" in text
        assert "fix:" not in text
    assert_no_fragment(text, gh_token)
    assert_no_fragment(text, agent_key)


def test_missing_and_stale_items_report_single_line_fixes_without_short_circuiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(image_setup_docker, "require_docker_for_build", lambda _run=None: None)

    def _statuses(run=None, package_dir=None, selection=image_setup.EVERY_IMAGE):
        return [
            image_setup.ImageStatus("holon/base", image_setup.ImageState.PRESENT),
            image_setup.ImageStatus("holon/orchestrator", image_setup.ImageState.MISSING),
            image_setup.ImageStatus("holon/agent-pi", image_setup.ImageState.STALE, "digest mismatch"),
        ]

    monkeypatch.setattr(image_setup, "read_image_statuses", _statuses)
    monkeypatch.delenv("HOLON_AGENT_KEY", raising=False)
    monkeypatch.setattr(RunnerSpec, "check_credentials", lambda _self: "missing")
    deps = doctor_setup.SetupProbeDeps(env={}, gh_run=lambda _argv: _GH_MISSING_RESULT)

    report = doctor_setup.collect_setup_report(_ok_resolution("pi-agent", "claude-opus-5-5"), deps)

    assert report.ok is False
    by_name = {item.name: item for item in report.items}
    assert by_name["holon/base"].ok is True and by_name["holon/base"].fix == ""
    assert by_name["holon/orchestrator"].state == "missing"
    assert by_name["holon/orchestrator"].fix == "holon setup --agent pi"
    assert by_name["holon/agent-pi"].state == "stale"
    assert by_name["holon/agent-pi"].fix == "holon setup --agent pi"
    assert by_name["github_auth"].state == "missing"
    assert by_name["github_auth"].fix == "gh auth login -h github.com -s workflow"
    assert by_name["credentials"].state == "missing"
    assert by_name["credentials"].fix == "HOLON_AGENT_KEY=<key>"
    for item in report.items:
        if not item.ok:
            assert item.fix and "\n" not in item.fix


def test_docker_failure_still_lists_every_image_as_unknown_and_checks_later_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fail_docker(_run=None):
        raise CliRefusal("Error: 'docker' is not on the PATH. Install Docker, then rerun.")

    monkeypatch.setattr(image_setup_docker, "require_docker_for_build", _fail_docker)
    deps = doctor_setup.SetupProbeDeps(env={}, gh_run=lambda _argv: _GH_MISSING_RESULT)
    resolution = doctor_setup.SetupResolution(agent_error_kind="missing", agent_error_detail="no runner")

    report = doctor_setup.collect_setup_report(resolution, deps)

    assert report.ok is False
    by_name = {item.name: item for item in report.items}
    assert by_name["docker"].state == "missing"
    assert by_name["docker"].fix == doctor_setup.DOCKER_FIX
    for image in image_setup.EVERY_IMAGE.images:
        assert by_name[image].state == "unknown"
        assert by_name[image].ok is False
        assert by_name[image].fix == "holon setup --all"
    assert by_name["github_auth"].fix == "gh auth login -h github.com -s workflow"
    assert by_name["runner"].state == "missing" and by_name["runner"].fix == "HOLON_AGENT=<runner>"
    assert by_name["model"].state == "missing" and by_name["model"].fix == "HOLON_MODEL=<model>"
    assert by_name["credentials"].state == "unknown" and by_name["credentials"].fix == "HOLON_AGENT=<runner>"


def test_image_inspect_refusal_marks_images_unknown_and_continues(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(image_setup_docker, "require_docker_for_build", lambda _run=None: None)

    def _refuse_inspect(**_kwargs):
        raise CliRefusal("Error: image holon/base could not be inspected")

    monkeypatch.setattr(image_setup, "read_image_statuses", _refuse_inspect)
    deps = doctor_setup.SetupProbeDeps(env={"GITHUB_TOKEN": make_gh_probe()}, gh_run=lambda _argv: _GH_MISSING_RESULT)
    resolution = doctor_setup.SetupResolution(
        agent=Resolution("pi-agent", "flag", "--agent"),
        model_error_kind="invalid",
        model_error_detail="Unrecognised model 'bad'",
    )

    report = doctor_setup.collect_setup_report(resolution, deps)

    assert report.ok is False
    by_name = {item.name: item for item in report.items}
    for image in ("holon/base", "holon/orchestrator", "holon/agent-pi"):
        assert by_name[image].state == "unknown"
        assert by_name[image].ok is False
        assert by_name[image].fix == "holon setup --agent pi"
    assert by_name["github_auth"].ok is True
    assert by_name["model"].state == "invalid"
    assert by_name["model"].fix == "holon models --agent pi"


def test_missing_model_with_resolved_runner_suggests_runner_default_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(image_setup_docker, "require_docker_for_build", lambda _run=None: None)
    monkeypatch.setattr(
        image_setup,
        "read_image_statuses",
        lambda run=None, package_dir=None, selection=image_setup.EVERY_IMAGE: _ok_image_statuses(selection),
    )
    resolution = doctor_setup.SetupResolution(
        agent=Resolution("pi-agent", "flag", "--agent"),
        model_error_kind="missing",
        model_error_detail="Model is mandatory",
    )
    deps = doctor_setup.SetupProbeDeps(env={}, gh_run=lambda _argv: _GH_MISSING_RESULT)
    report = doctor_setup.collect_setup_report(resolution, deps)
    by_name = {item.name: item for item in report.items}
    assert by_name["model"].state == "missing"
    assert by_name["model"].fix == f"HOLON_MODEL={DEFAULT_MODELS['pi']}"


def test_credential_fix_follows_runner_spec_accepts_generic_agent_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(image_setup_docker, "require_docker_for_build", lambda _run=None: None)
    monkeypatch.setattr(
        image_setup,
        "read_image_statuses",
        lambda run=None, package_dir=None, selection=image_setup.EVERY_IMAGE: _ok_image_statuses(selection),
    )
    monkeypatch.setattr(claude_keychain, "lookup_token", lambda: KeychainLookup(LookupStatus.MISSING))
    generic_runner = next(aid for aid, spec in RUNNER_SPECS.items() if spec.accepts_generic_agent_key)
    oauth_runner = next(aid for aid, spec in RUNNER_SPECS.items() if not spec.accepts_generic_agent_key)
    monkeypatch.setattr(RunnerSpec, "check_credentials", lambda _self: "missing")
    deps = doctor_setup.SetupProbeDeps(env={}, gh_run=lambda _argv: _GH_MISSING_RESULT)

    generic_report = doctor_setup.collect_setup_report(_ok_resolution(f"{generic_runner}-agent", "m"), deps)
    oauth_report = doctor_setup.collect_setup_report(_ok_resolution(f"{oauth_runner}-agent", "m"), deps)

    generic_cred = next(item for item in generic_report.items if item.name == "credentials")
    oauth_cred = next(item for item in oauth_report.items if item.name == "credentials")
    assert generic_cred.fix == "HOLON_AGENT_KEY=<key>"
    assert oauth_cred.fix == "HOLON_AGENT_OAUTH_TOKEN=<token>"


def test_local_gateway_and_runner_check_credentials_satisfy_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(image_setup_docker, "require_docker_for_build", lambda _run=None: None)
    monkeypatch.setattr(
        image_setup,
        "read_image_statuses",
        lambda run=None, package_dir=None, selection=image_setup.EVERY_IMAGE: _ok_image_statuses(selection),
    )
    local_runner = next(aid for aid, spec in RUNNER_SPECS.items() if spec.supports_local_gateway)
    monkeypatch.setattr(RunnerSpec, "check_credentials", lambda _self: "missing")
    local_report = doctor_setup.collect_setup_report(
        _ok_resolution(f"{local_runner}-agent", "m"),
        doctor_setup.SetupProbeDeps(env={"HOLON_LOCAL_LLM": "1"}, gh_run=lambda _argv: _GH_MISSING_RESULT),
    )
    local_cred = next(item for item in local_report.items if item.name == "credentials")
    assert local_cred.ok is True

    monkeypatch.setattr(RunnerSpec, "check_credentials", lambda _self: None)
    session_report = doctor_setup.collect_setup_report(
        _ok_resolution(f"{local_runner}-agent", "m"),
        doctor_setup.SetupProbeDeps(env={}, gh_run=lambda _argv: _GH_MISSING_RESULT),
    )
    session_cred = next(item for item in session_report.items if item.name == "credentials")
    assert session_cred.ok is True


def test_run_image_fix_builds_selected_or_all_images_and_catches_refusal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    built: list[image_setup.ImageSelection] = []
    env_file = tmp_path / ".holon" / ".env"
    env_file.parent.mkdir(parents=True)
    env_file.write_text("HOLON_AGENT=pi\n", encoding="utf-8")
    monkeypatch.setenv("HOLON_AGENT", "pi")
    monkeypatch.delenv("HOLON_AGENT_KEY", raising=False)

    monkeypatch.setattr(
        image_setup,
        "build_selected_images",
        lambda selection, run=None, package_dir=None: built.append(selection),
    )
    assert doctor_setup.run_image_fix("pi-agent") is None
    assert doctor_setup.run_image_fix(None) is None
    assert built == [image_setup.ImageSelection("pi"), image_setup.EVERY_IMAGE]
    assert env_file.read_text(encoding="utf-8") == "HOLON_AGENT=pi\n"
    assert env_value("HOLON_AGENT") == "pi"
    assert env_value("HOLON_AGENT_KEY") is None

    secret = make_probe("s")
    monkeypatch.setenv("HOLON_AGENT_KEY", secret)

    def _fail_build(_selection, run=None, package_dir=None) -> None:
        raise CliRefusal(f"Error: build failed with {secret}")

    monkeypatch.setattr(image_setup, "build_selected_images", _fail_build)
    error = doctor_setup.run_image_fix("pi-agent")
    assert error is not None
    assert_no_fragment(error, secret)


def test_setup_report_never_leaks_any_secret_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(image_setup_docker, "require_docker_for_build", lambda _run=None: None)
    monkeypatch.setattr(
        image_setup,
        "read_image_statuses",
        lambda run=None, package_dir=None, selection=image_setup.EVERY_IMAGE: _ok_image_statuses(selection),
    )
    probes = {
        "GITHUB_TOKEN": make_gh_probe(),
        "GH_TOKEN": make_gh_probe("gho_"),
        "HOLON_AGENT_KEY": make_probe("a"),
        "HOLON_AGENT_OAUTH_TOKEN": make_probe("o"),
        "CLAUDE_CODE_OAUTH_TOKEN": make_probe("c"),
        "ANTHROPIC_API_KEY": make_probe("n"),
    }
    keychain_token = make_probe("k")
    monkeypatch.setattr(claude_keychain, "lookup_token", lambda: KeychainLookup(LookupStatus.FOUND, keychain_token))
    gh_found = subprocess.CompletedProcess(["gh", "auth", "token"], 0, stdout=f"{probes['GITHUB_TOKEN']}\n", stderr="")

    for agent_id in ("pi-agent", "claude-agent"):
        deps = doctor_setup.SetupProbeDeps(env=probes, gh_run=lambda _argv: gh_found)
        report = doctor_setup.collect_setup_report(_ok_resolution(agent_id, "m"), deps)
        combined = "\n".join(doctor_setup.format_setup_lines(report)) + "\n" + str(report.to_dict())
        for value in (*probes.values(), keychain_token):
            assert_no_fragment(combined, value)
