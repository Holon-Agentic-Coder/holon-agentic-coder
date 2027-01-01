from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from sandbox_executor import (
    agent_defaults,
    claude_keychain,
    doctor_setup,
    env_resolve,
    github_token,
    image_setup,
    image_setup_docker,
)
from sandbox_executor.claude_keychain import KeychainLookup, LookupStatus
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.image_setup import EVERY_IMAGE, ImageSelection, ImageState, ImageStatus

from tests.leak_assertions import assert_no_fragment, make_gh_probe, make_probe


class _FakeGh:
    def __init__(self, token: str | None = None) -> None:
        self.token = token

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        if self.token is None:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="not logged in")
        return subprocess.CompletedProcess(argv, 0, stdout=f"{self.token}\n", stderr="")


_NO_GH = _FakeGh()


def _isolate_host_credentials(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    for var in (
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "HOLON_AGENT_KEY",
        "HOLON_AGENT_OAUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "ANTHROPIC_API_KEY",
        "HOLON_LOCAL_LLM",
        "PI_CODING_AGENT_DIR",
        "HOLON_LOCAL_BASE_URL",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(claude_keychain, "lookup_token", lambda: KeychainLookup(LookupStatus.MISSING))


def test_all_failing_items_reported_in_fixed_order_in_one_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _isolate_host_credentials(monkeypatch, tmp_path)
    monkeypatch.setattr(
        image_setup_docker,
        "require_docker_for_build",
        lambda run=None: (_ for _ in ()).throw(CliRefusal("Error: Docker daemon is not reachable")),
    )
    report = doctor_setup.collect_setup_report(
        doctor_setup.ResolutionOutcome(
            runner=None,
            runner_error="Agent runner is mandatory",
            model=None,
            model_error="Model is mandatory",
        ),
        env={},
        gh_run=_NO_GH,
    )
    assert not report.ok
    expected_names = ["docker", *EVERY_IMAGE.images, "github_auth", "runner", "model", "credential_source"]
    assert [item.name for item in report.items] == expected_names
    by_name = {item.name: item for item in report.items}
    assert by_name["docker"].state == "failing"
    assert by_name["docker"].fix == doctor_setup.DOCKER_FIX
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
        assert item.fix and "\n" not in item.fix


def test_resolved_runner_inspects_needed_images_and_maps_states(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _isolate_host_credentials(monkeypatch, tmp_path)
    seen_selections: list[ImageSelection] = []
    monkeypatch.setattr(image_setup_docker, "require_docker_for_build", lambda run=None: None)

    def fake_statuses(run=None, package_dir=image_setup.PACKAGE_DIR, selection=EVERY_IMAGE):
        seen_selections.append(selection)
        return [
            ImageStatus("holon/base", ImageState.PRESENT),
            ImageStatus("holon/orchestrator", ImageState.MISSING),
            ImageStatus("holon/agent-claude", ImageState.STALE, "digest mismatch"),
        ]

    monkeypatch.setattr(image_setup, "read_image_statuses", fake_statuses)
    env = {"GITHUB_TOKEN": make_gh_probe(), "ANTHROPIC_API_KEY": make_probe("a")}
    report = doctor_setup.collect_setup_report(
        doctor_setup.ResolutionOutcome(runner="claude-agent", model="claude-opus-5-5"),
        env=env,
        gh_run=_NO_GH,
    )
    assert seen_selections == [ImageSelection("claude-agent")]
    assert not report.ok
    by_name = {item.name: item for item in report.items}
    assert by_name["docker"].ok and by_name["docker"].fix == ""
    assert by_name["holon/base"].state == "present" and by_name["holon/base"].ok and by_name["holon/base"].fix == ""
    assert by_name["holon/orchestrator"].state == "missing"
    assert by_name["holon/orchestrator"].fix == "holon setup --agent claude-agent"
    assert by_name["holon/agent-claude"].state == "stale"
    assert by_name["holon/agent-claude"].detail == "digest mismatch"
    assert by_name["holon/agent-claude"].fix == "holon setup --agent claude-agent"
    assert by_name["github_auth"].ok and by_name["github_auth"].detail == "source=GITHUB_TOKEN"
    assert by_name["runner"].ok and by_name["runner"].detail == "claude-agent"
    assert by_name["model"].ok and by_name["model"].detail == "claude-opus-5-5"
    assert by_name["credential_source"].ok and by_name["credential_source"].detail == "ANTHROPIC_API_KEY"


def test_image_inspect_refusal_marks_needed_images_unknown_without_aborting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _isolate_host_credentials(monkeypatch, tmp_path)
    monkeypatch.setattr(image_setup_docker, "require_docker_for_build", lambda run=None: None)
    monkeypatch.setattr(
        image_setup,
        "read_image_statuses",
        lambda **_kw: (_ for _ in ()).throw(CliRefusal("Error: image inspect failed")),
    )
    report = doctor_setup.collect_setup_report(
        doctor_setup.ResolutionOutcome(runner="antigravity-agent", model="gemini-4-neon"),
        env={"GITHUB_TOKEN": make_gh_probe(), "HOLON_AGENT_KEY": make_probe("k")},
        gh_run=_NO_GH,
    )
    assert not report.ok
    by_name = {item.name: item for item in report.items}
    for image in ImageSelection("antigravity-agent").images:
        assert by_name[image].state == "unknown"
        assert by_name[image].ok is False
        assert by_name[image].fix == "holon setup --agent antigravity-agent"
    assert by_name["github_auth"].ok
    assert by_name["runner"].ok
    assert by_name["model"].ok
    assert by_name["credential_source"].ok


def test_runner_and_model_fixes_distinguish_missing_and_invalid(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _isolate_host_credentials(monkeypatch, tmp_path)
    monkeypatch.setattr(image_setup_docker, "require_docker_for_build", lambda run=None: None)
    monkeypatch.setattr(
        image_setup,
        "read_image_statuses",
        lambda selection=EVERY_IMAGE, **_kw: [ImageStatus(img, ImageState.PRESENT) for img in selection.images],
    )

    missing_model = doctor_setup.collect_setup_report(
        doctor_setup.ResolutionOutcome(runner="antigravity-agent", model=None, model_error="Model is mandatory"),
        env={},
        gh_run=_NO_GH,
    )
    model_item = {item.name: item for item in missing_model.items}["model"]
    assert model_item.state == "missing"
    assert model_item.fix == f"HOLON_MODEL={agent_defaults.DEFAULT_MODELS['antigravity']}"

    invalid_model = doctor_setup.collect_setup_report(
        doctor_setup.ResolutionOutcome(
            runner="claude-agent", model=None, model_error="Unrecognised model", model_invalid=True
        ),
        env={},
        gh_run=_NO_GH,
    )
    invalid_model_item = {item.name: item for item in invalid_model.items}["model"]
    assert invalid_model_item.state == "invalid"
    assert invalid_model_item.fix == "holon models --agent claude"

    invalid_runner = doctor_setup.collect_setup_report(
        doctor_setup.ResolutionOutcome(runner=None, runner_error="Unmapped runner", runner_invalid=True),
        env={},
        gh_run=_NO_GH,
    )
    runner_item = {item.name: item for item in invalid_runner.items}["runner"]
    assert runner_item.state == "invalid"
    assert runner_item.fix == "HOLON_AGENT=<runner>"


def test_credential_fixes_follow_runner_spec_and_local_llm_opt_in(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _isolate_host_credentials(monkeypatch, tmp_path)
    monkeypatch.setattr(image_setup_docker, "require_docker_for_build", lambda run=None: None)
    monkeypatch.setattr(
        image_setup,
        "read_image_statuses",
        lambda selection=EVERY_IMAGE, **_kw: [ImageStatus(img, ImageState.PRESENT) for img in selection.images],
    )

    monkeypatch.setattr(os.path, "exists", lambda _path: False)

    generic_report = doctor_setup.collect_setup_report(
        doctor_setup.ResolutionOutcome(runner="antigravity-agent", model="gemini-4-neon"),
        env={},
        gh_run=_NO_GH,
    )
    generic_cred = {item.name: item for item in generic_report.items}["credential_source"]
    assert not generic_cred.ok
    assert generic_cred.fix == "HOLON_AGENT_KEY=<key>"

    oauth_report = doctor_setup.collect_setup_report(
        doctor_setup.ResolutionOutcome(runner="claude-agent", model="claude-opus-5-5"),
        env={},
        gh_run=_NO_GH,
    )
    oauth_cred = {item.name: item for item in oauth_report.items}["credential_source"]
    assert not oauth_cred.ok
    assert oauth_cred.fix == "HOLON_AGENT_OAUTH_TOKEN=<token>"

    local_report = doctor_setup.collect_setup_report(
        doctor_setup.ResolutionOutcome(runner="pi-agent", model="claude-opus-5-5"),
        env={"HOLON_LOCAL_LLM": "1"},
        gh_run=_NO_GH,
    )
    local_cred = {item.name: item for item in local_report.items}["credential_source"]
    assert local_cred.ok
    assert local_cred.detail == "local_llm"
    assert local_cred.fix == ""

    monkeypatch.setattr(os.path, "exists", lambda _path: True)
    session_report = doctor_setup.collect_setup_report(
        doctor_setup.ResolutionOutcome(runner="antigravity-agent", model="gemini-4-neon"),
        env={},
        gh_run=_NO_GH,
    )
    session_cred = {item.name: item for item in session_report.items}["credential_source"]
    assert session_cred.ok
    assert session_cred.detail == "session/env"
    assert session_cred.fix == ""


def test_run_image_fix_builds_images_only_and_leaves_env_and_credentials_untouched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env_file = tmp_path / ".holon" / ".env"
    env_file.parent.mkdir(parents=True)
    env_file.write_text("HOLON_AGENT=claude\n", encoding="utf-8")
    before_content = env_file.read_text(encoding="utf-8")
    tracked_vars = ("HOLON_AGENT", "HOLON_MODEL", "HOLON_AGENT_KEY", "HOLON_AGENT_OAUTH_TOKEN")
    before_env = {name: env_resolve.env_value(name, "") for name in tracked_vars}
    before_gh = github_token.resolve_github_token(run=_NO_GH)
    monkeypatch.setenv("HOME", str(tmp_path))

    def _forbidden_keychain() -> KeychainLookup:
        raise AssertionError("keychain must not be touched during --fix")

    monkeypatch.setattr(claude_keychain, "lookup_token", _forbidden_keychain)
    built: list[ImageSelection] = []
    monkeypatch.setattr(
        image_setup,
        "build_selected_images",
        lambda selection, run=None, package_dir=image_setup.PACKAGE_DIR: built.append(selection),
    )

    assert doctor_setup.run_image_fix("claude-agent") is None
    assert doctor_setup.run_image_fix(None) is None
    assert built == [ImageSelection("claude-agent"), EVERY_IMAGE]
    assert env_file.read_text(encoding="utf-8") == before_content
    assert {name: env_resolve.env_value(name, "") for name in tracked_vars} == before_env
    assert github_token.resolve_github_token(run=_NO_GH) == before_gh


def test_run_image_fix_catches_cli_refusal_and_redacts_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = make_gh_probe()
    monkeypatch.setattr(
        image_setup,
        "build_selected_images",
        lambda *_a, **_kw: (_ for _ in ()).throw(CliRefusal(f"Error: bake failed with token {secret}")),
    )
    error = doctor_setup.run_image_fix("claude-agent", env={"GITHUB_TOKEN": secret})
    assert error is not None
    assert "bake failed" in error
    assert_no_fragment(error, secret)


def test_text_and_json_parity(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _isolate_host_credentials(monkeypatch, tmp_path)
    monkeypatch.setattr(image_setup_docker, "require_docker_for_build", lambda run=None: None)
    monkeypatch.setattr(
        image_setup,
        "read_image_statuses",
        lambda selection=EVERY_IMAGE, **_kw: [
            ImageStatus(selection.images[0], ImageState.PRESENT),
            *[ImageStatus(img, ImageState.MISSING) for img in selection.images[1:]],
        ],
    )
    report = doctor_setup.collect_setup_report(
        doctor_setup.ResolutionOutcome(runner="claude-agent", model="claude-opus-5-5"),
        env={"GITHUB_TOKEN": make_gh_probe()},
        gh_run=_NO_GH,
    )
    payload = report.to_dict()
    text = "\n".join(doctor_setup.format_setup_lines(report))
    assert payload["ok"] is False
    assert text.startswith("Setup:")
    for item in payload["items"]:
        assert item["name"] in text
        assert item["state"] in text
        if not item["ok"]:
            assert item["fix"] in text


def test_no_secret_value_leaks_on_passing_or_failing_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _isolate_host_credentials(monkeypatch, tmp_path)
    secrets = {
        "GITHUB_TOKEN": make_gh_probe("ghp_"),
        "GH_TOKEN": make_gh_probe("gho_"),
        "HOLON_AGENT_KEY": make_probe("k"),
        "HOLON_AGENT_OAUTH_TOKEN": make_probe("o"),
        "CLAUDE_CODE_OAUTH_TOKEN": f"sk-ant-oat01-{make_probe('c')}",
        "ANTHROPIC_API_KEY": f"sk-ant-api03-{make_probe('a')}",
    }
    keychain_secret = f"sk-ant-oat01-{make_probe('y')}"
    monkeypatch.setattr(
        claude_keychain,
        "lookup_token",
        lambda: KeychainLookup(LookupStatus.FOUND, keychain_secret),
    )
    monkeypatch.setattr(image_setup_docker, "require_docker_for_build", lambda run=None: None)
    monkeypatch.setattr(
        image_setup,
        "read_image_statuses",
        lambda selection=EVERY_IMAGE, **_kw: [ImageStatus(img, ImageState.PRESENT) for img in selection.images],
    )

    passing = doctor_setup.collect_setup_report(
        doctor_setup.ResolutionOutcome(runner="claude-agent", model="claude-opus-5-5"),
        env=secrets,
        gh_run=_FakeGh(secrets["GITHUB_TOKEN"]),
    )
    assert passing.ok
    passing_text = "\n".join(doctor_setup.format_setup_lines(passing)) + "\n" + json.dumps(passing.to_dict())
    for secret in (*secrets.values(), keychain_secret):
        assert_no_fragment(passing_text, secret)

    monkeypatch.setattr(
        image_setup_docker,
        "require_docker_for_build",
        lambda run=None: (_ for _ in ()).throw(
            CliRefusal(
                "Error: docker failed "
                + " ".join(f"{k}={v}" for k, v in secrets.items())
                + f" keychain={keychain_secret}"
            )
        ),
    )
    failing = doctor_setup.collect_setup_report(
        doctor_setup.ResolutionOutcome(
            runner=None,
            runner_error=f"bad runner {secrets['HOLON_AGENT_KEY']}",
            model=None,
            model_error=f"bad model {secrets['ANTHROPIC_API_KEY']}",
        ),
        env=secrets,
        gh_run=_NO_GH,
    )
    assert not failing.ok
    failing_text = "\n".join(doctor_setup.format_setup_lines(failing)) + "\n" + json.dumps(failing.to_dict())
    for secret in (*secrets.values(), keychain_secret):
        assert_no_fragment(failing_text, secret)
