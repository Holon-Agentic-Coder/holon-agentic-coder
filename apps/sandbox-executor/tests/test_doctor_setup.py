from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from sandbox_executor import (
    claude_keychain,
    doctor_setup,
    github_token,
    image_setup,
    image_setup_docker,
)
from sandbox_executor.agent_defaults import DEFAULT_MODELS
from sandbox_executor.claude_keychain import KeychainLookup, LookupStatus
from sandbox_executor.doctor_setup import (
    DOCKER_FIX,
    GENERIC_CREDENTIAL_FIX,
    GITHUB_AUTH_FIX,
    MODEL_FIX,
    OAUTH_CREDENTIAL_FIX,
    RUNNER_FIX,
    ResolutionState,
    SetupItem,
    SetupReport,
    collect_setup_report,
    format_setup_lines,
    run_image_fix,
)
from sandbox_executor.env_registry import ENVIRONMENT_VARIABLES
from sandbox_executor.env_resolve import env_value
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.image_setup import EVERY_IMAGE, ImageSelection, ImageState, ImageStatus
from sandbox_executor.runners import RunnerSpec

from tests.leak_assertions import assert_no_fragment, make_probe


class _FakeGh:
    def __init__(self, returncode: int, stdout: str = "", stderr: str = "") -> None:
        self._returncode = returncode
        self._stdout = stdout
        self._stderr = stderr
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        return subprocess.CompletedProcess(argv, self._returncode, stdout=self._stdout, stderr=self._stderr)


_NO_GH = _FakeGh(1, stderr="not logged in")


def _stub_no_credentials(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(claude_keychain, "lookup_token", lambda: KeychainLookup(LookupStatus.MISSING))
    for name in (
        "HOLON_AGENT_KEY",
        "HOLON_AGENT_OAUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "ANTHROPIC_API_KEY",
        "HOLON_AGENT_OSS_MODE",
        "HOLON_LOCAL_LLM",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(RunnerSpec, "check_credentials", lambda _self: "missing")


def _assert_single_line_fixes(report: SetupReport) -> None:
    for item in report.items:
        if item.ok:
            assert item.fix == ""
        else:
            assert item.fix != ""
            assert "\n" not in item.fix


def test_all_items_reported_in_fixed_order_when_everything_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _stub_no_credentials(monkeypatch, tmp_path)
    monkeypatch.setattr(
        image_setup_docker,
        "require_docker_for_build",
        lambda run=None: (_ for _ in ()).throw(CliRefusal("Error: Docker daemon is not reachable")),
    )
    report = collect_setup_report(
        ResolutionState(runner_error="Agent runner is mandatory", runner_invalid=False),
        env={},
        gh_run=_NO_GH,
    )
    assert not report.ok
    expected_names = ["docker", *EVERY_IMAGE.images, "github_auth", "runner", "model", "credential_source"]
    assert [item.name for item in report.items] == expected_names
    by_name = {item.name: item for item in report.items}
    assert by_name["docker"].state == "failing"
    assert by_name["docker"].fix == DOCKER_FIX
    for image in EVERY_IMAGE.images:
        assert by_name[image].state == "unknown"
        assert not by_name[image].ok
        assert by_name[image].fix == EVERY_IMAGE.repeat_command
    assert by_name["github_auth"].fix == GITHUB_AUTH_FIX
    assert by_name["runner"].state == "missing"
    assert by_name["runner"].fix == RUNNER_FIX
    assert by_name["model"].state == "missing"
    assert by_name["model"].fix == MODEL_FIX
    assert by_name["credential_source"].fix == GENERIC_CREDENTIAL_FIX
    _assert_single_line_fixes(report)


def test_image_inspect_refusal_marks_needed_images_unknown_without_aborting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _stub_no_credentials(monkeypatch, tmp_path)
    monkeypatch.setattr(image_setup_docker, "require_docker_for_build", lambda run=None: None)
    monkeypatch.setattr(
        image_setup,
        "read_image_statuses",
        lambda run=None, selection=EVERY_IMAGE: (_ for _ in ()).throw(
            CliRefusal("Error: image holon/base could not be inspected")
        ),
    )
    selection = ImageSelection("claude-agent")
    report = collect_setup_report(
        ResolutionState(runner="claude-agent", model=DEFAULT_MODELS["claude"]),
        env={},
        gh_run=_NO_GH,
    )
    assert not report.ok
    expected_names = ["docker", *selection.images, "github_auth", "runner", "model", "credential_source"]
    assert [item.name for item in report.items] == expected_names
    by_name = {item.name: item for item in report.items}
    assert by_name["docker"].ok
    for image in selection.images:
        assert by_name[image].state == "unknown"
        assert not by_name[image].ok
        assert by_name[image].fix == selection.repeat_command
    assert by_name["runner"].ok
    assert by_name["model"].ok
    assert by_name["credential_source"].fix == OAUTH_CREDENTIAL_FIX
    _assert_single_line_fixes(report)


def test_image_states_present_missing_and_stale(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _stub_no_credentials(monkeypatch, tmp_path)
    monkeypatch.setattr(image_setup_docker, "require_docker_for_build", lambda run=None: None)
    selection = ImageSelection("pi-agent")
    statuses = [
        ImageStatus(selection.images[0], ImageState.PRESENT),
        ImageStatus(selection.images[1], ImageState.MISSING),
        ImageStatus(selection.images[2], ImageState.STALE, "built from old context digest"),
    ]
    monkeypatch.setattr(image_setup, "read_image_statuses", lambda run=None, selection=EVERY_IMAGE: statuses)
    report = collect_setup_report(
        ResolutionState(runner="pi-agent", model=DEFAULT_MODELS["pi"]),
        env={"GITHUB_TOKEN": make_probe("gh"), "HOLON_AGENT_KEY": make_probe("ak")},
        gh_run=_NO_GH,
    )
    assert not report.ok
    by_name = {item.name: item for item in report.items}
    assert by_name[selection.images[0]] == SetupItem(selection.images[0], "present", True, "up to date", "")
    assert by_name[selection.images[1]] == SetupItem(
        selection.images[1], "missing", False, "missing", selection.repeat_command
    )
    assert by_name[selection.images[2]] == SetupItem(
        selection.images[2], "stale", False, "built from old context digest", selection.repeat_command
    )
    assert by_name["github_auth"].ok
    assert by_name["credential_source"].ok
    _assert_single_line_fixes(report)


def test_model_missing_vs_invalid_fixes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _stub_no_credentials(monkeypatch, tmp_path)
    monkeypatch.setattr(image_setup_docker, "require_docker_for_build", lambda run=None: None)
    monkeypatch.setattr(
        image_setup,
        "read_image_statuses",
        lambda run=None, selection=EVERY_IMAGE: [ImageStatus(img, ImageState.PRESENT) for img in selection.images],
    )
    missing_report = collect_setup_report(
        ResolutionState(runner="claude-agent", model_error="Model is mandatory", model_invalid=False),
        env={},
        gh_run=_NO_GH,
    )
    missing_model = {item.name: item for item in missing_report.items}["model"]
    assert missing_model.state == "missing"
    assert missing_model.fix == f"HOLON_MODEL={DEFAULT_MODELS['claude']}"

    invalid_report = collect_setup_report(
        ResolutionState(runner="claude-agent", model_error="Unrecognised model 'bad'", model_invalid=True),
        env={},
        gh_run=_NO_GH,
    )
    invalid_model = {item.name: item for item in invalid_report.items}["model"]
    assert invalid_model.state == "invalid"
    assert invalid_model.fix == "holon models --agent claude"


@pytest.mark.parametrize(
    ("runner", "expected_fix"),
    [
        ("antigravity-agent", GENERIC_CREDENTIAL_FIX),
        ("claude-agent", OAUTH_CREDENTIAL_FIX),
    ],
)
def test_credential_fix_driven_by_accepts_generic_agent_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, runner: str, expected_fix: str
) -> None:
    _stub_no_credentials(monkeypatch, tmp_path)
    monkeypatch.setattr(image_setup_docker, "require_docker_for_build", lambda run=None: None)
    monkeypatch.setattr(
        image_setup,
        "read_image_statuses",
        lambda run=None, selection=EVERY_IMAGE: [ImageStatus(img, ImageState.PRESENT) for img in selection.images],
    )
    report = collect_setup_report(ResolutionState(runner=runner, model="m"), env={}, gh_run=_NO_GH)
    cred_item = {item.name: item for item in report.items}["credential_source"]
    assert not cred_item.ok
    assert cred_item.fix == expected_fix


def test_local_llm_opt_in_satisfies_credential_source_for_local_gateway_runner(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _stub_no_credentials(monkeypatch, tmp_path)
    monkeypatch.setattr(image_setup_docker, "require_docker_for_build", lambda run=None: None)
    monkeypatch.setattr(
        image_setup,
        "read_image_statuses",
        lambda run=None, selection=EVERY_IMAGE: [ImageStatus(img, ImageState.PRESENT) for img in selection.images],
    )
    report = collect_setup_report(
        ResolutionState(runner="pi-agent", model="qwen3"),
        env={"GITHUB_TOKEN": make_probe("gh"), "HOLON_LOCAL_LLM": "1"},
        gh_run=_NO_GH,
    )
    assert report.ok
    cred_item = {item.name: item for item in report.items}["credential_source"]
    assert cred_item.ok
    assert cred_item.detail == "source=local_llm"
    assert cred_item.fix == ""


def test_run_image_fix_builds_selected_images_only_and_touches_nothing_else(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    built: list[ImageSelection] = []
    monkeypatch.setattr(
        image_setup,
        "build_selected_images",
        lambda selection, run=None: built.append(selection),
    )
    monkeypatch.setattr(
        claude_keychain,
        "lookup_token",
        lambda: (_ for _ in ()).throw(AssertionError("keychain must not be touched during --fix")),
    )
    monkeypatch.setattr(
        github_token,
        "resolve_github_token",
        lambda *_, **__: (_ for _ in ()).throw(AssertionError("github auth must not be touched during --fix")),
    )
    user_env = tmp_path / ".holon" / ".env"
    user_env.parent.mkdir(parents=True)
    user_env.write_text("HOLON_AGENT=pi\n", encoding="utf-8")
    env_before = {variable.name: env_value(variable.name) for variable in ENVIRONMENT_VARIABLES}

    assert run_image_fix("claude-agent") is None
    assert run_image_fix(None) is None
    assert built == [ImageSelection("claude-agent"), EVERY_IMAGE]
    assert user_env.read_text(encoding="utf-8") == "HOLON_AGENT=pi\n"
    assert {variable.name: env_value(variable.name) for variable in ENVIRONMENT_VARIABLES} == env_before


def test_run_image_fix_catches_cli_refusal_and_redacts_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = make_probe("fix")
    monkeypatch.setattr(
        image_setup,
        "build_selected_images",
        lambda selection, run=None: (_ for _ in ()).throw(
            CliRefusal(f"Error: build failed with HOLON_AGENT_KEY={secret}")
        ),
    )
    err = run_image_fix("claude-agent", env={"HOLON_AGENT_KEY": secret})
    assert err is not None
    assert_no_fragment(err, secret)


def test_json_and_text_parity(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _stub_no_credentials(monkeypatch, tmp_path)
    monkeypatch.setattr(image_setup_docker, "require_docker_for_build", lambda run=None: None)
    monkeypatch.setattr(
        image_setup,
        "read_image_statuses",
        lambda run=None, selection=EVERY_IMAGE: [
            ImageStatus(selection.images[0], ImageState.PRESENT),
            ImageStatus(selection.images[1], ImageState.MISSING),
            ImageStatus(selection.images[2], ImageState.PRESENT),
        ],
    )
    report = collect_setup_report(
        ResolutionState(runner="pi-agent", model=DEFAULT_MODELS["pi"]),
        env={},
        gh_run=_NO_GH,
    )
    payload = report.to_dict()
    text = "\n".join(format_setup_lines(report))
    assert payload["ok"] is False
    assert text.splitlines()[0] == "Setup:"
    for entry in payload["items"]:
        assert entry["name"] in text
        assert entry["state"] in text
        if entry["ok"]:
            assert entry["fix"] == ""
        else:
            assert f"fix: {entry['fix']}" in text


def test_no_secret_leaks_on_passing_or_failing_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    secrets = {
        "GITHUB_TOKEN": make_probe("ghp_"),
        "GH_TOKEN": make_probe("gho_"),
        "HOLON_AGENT_KEY": make_probe("agk_"),
        "HOLON_AGENT_OAUTH_TOKEN": make_probe("oat_"),
        "CLAUDE_CODE_OAUTH_TOKEN": make_probe("sk-ant-oat01-"),
        "ANTHROPIC_API_KEY": make_probe("sk-ant-api03-"),
    }
    keychain_token = make_probe("sk-ant-kch01-")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(claude_keychain, "lookup_token", lambda: KeychainLookup(LookupStatus.FOUND, keychain_token))
    monkeypatch.setattr(image_setup_docker, "require_docker_for_build", lambda run=None: None)
    monkeypatch.setattr(
        image_setup,
        "read_image_statuses",
        lambda run=None, selection=EVERY_IMAGE: [ImageStatus(img, ImageState.PRESENT) for img in selection.images],
    )

    passing = collect_setup_report(
        ResolutionState(runner="claude-agent", model=DEFAULT_MODELS["claude"]),
        env=secrets,
        gh_run=_FakeGh(0, stdout=f"{secrets['GITHUB_TOKEN']}\n"),
    )
    passing_blob = json.dumps(passing.to_dict()) + "\n" + "\n".join(format_setup_lines(passing))
    for secret in (*secrets.values(), keychain_token):
        assert_no_fragment(passing_blob, secret)

    leaking_error = (
        f"Error: failed GITHUB_TOKEN={secrets['GITHUB_TOKEN']} GH_TOKEN={secrets['GH_TOKEN']} "
        f"HOLON_AGENT_KEY={secrets['HOLON_AGENT_KEY']} HOLON_AGENT_OAUTH_TOKEN={secrets['HOLON_AGENT_OAUTH_TOKEN']} "
        f"CLAUDE_CODE_OAUTH_TOKEN={secrets['CLAUDE_CODE_OAUTH_TOKEN']} "
        f"ANTHROPIC_API_KEY={secrets['ANTHROPIC_API_KEY']} token={keychain_token}"
    )
    monkeypatch.setattr(
        image_setup_docker,
        "require_docker_for_build",
        lambda run=None: (_ for _ in ()).throw(CliRefusal(leaking_error)),
    )
    failing = collect_setup_report(
        ResolutionState(runner_error=leaking_error, runner_invalid=True),
        env=secrets,
        gh_run=_NO_GH,
        fix_error=leaking_error,
    )
    failing_blob = json.dumps(failing.to_dict()) + "\n" + "\n".join(format_setup_lines(failing))
    for secret in (*secrets.values(), keychain_token):
        assert_no_fragment(failing_blob, secret)


def test_doctor_setup_module_imports_nothing_from_flow() -> None:
    source = Path(doctor_setup.__file__).read_text(encoding="utf-8")
    assert "sandbox_executor.flow" not in source
