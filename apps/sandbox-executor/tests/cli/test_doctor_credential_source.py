from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path

import pytest
from sandbox_executor import claude_keychain, cli, doctor_setup
from sandbox_executor.claude_keychain import KeychainLookup, LookupStatus
from sandbox_executor.cli import doctor as cli_doctor
from sandbox_executor.credential_source import (
    credential_source_lines,
    credential_sources,
    maintainer_authorisation_source,
    runner_credential_source,
)
from sandbox_executor.preflight import PreflightResult, PreflightStatus

from tests.leak_assertions import assert_no_fragment, make_probe
from tests.test_local_llm import HEALTH_OFF, _fetcher

TOKEN_VARIABLE = "HOLON_MAINTAINER_AUTH"
TOKEN_FILE_VARIABLE = "HOLON_MAINTAINER_AUTH_FILE"
AGENT_KEY_VARIABLE = "HOLON_AGENT_KEY"
ANTIGRAVITY = "antigravity-agent"


def test_claude_runner_source_names_env_var_never_value() -> None:
    token = make_probe("c")
    assert runner_credential_source("claude", {"CLAUDE_CODE_OAUTH_TOKEN": token}) == "CLAUDE_CODE_OAUTH_TOKEN"
    assert runner_credential_source("claude", {"ANTHROPIC_API_KEY": token}) == "ANTHROPIC_API_KEY"
    assert_no_fragment(runner_credential_source("claude", {"CLAUDE_CODE_OAUTH_TOKEN": token}), token)


def test_claude_runner_source_is_keychain_when_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    token = make_probe("k")
    monkeypatch.setattr(claude_keychain, "lookup_token", lambda: KeychainLookup(LookupStatus.FOUND, token))
    source = runner_credential_source("claude", {})
    assert source == "keychain"
    assert_no_fragment(source, token)


def test_claude_runner_source_none_when_nothing_found(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(claude_keychain, "lookup_token", lambda: KeychainLookup(LookupStatus.MISSING))
    assert runner_credential_source("claude", {}) == "none"


def test_other_runner_source_is_holon_agent_key_or_none() -> None:
    token = make_probe("a")
    assert runner_credential_source(ANTIGRAVITY, {AGENT_KEY_VARIABLE: token}) == AGENT_KEY_VARIABLE
    assert runner_credential_source(ANTIGRAVITY, {AGENT_KEY_VARIABLE: "   "}) == "none"
    assert runner_credential_source(ANTIGRAVITY, {}) == "none"
    assert_no_fragment(runner_credential_source(ANTIGRAVITY, {AGENT_KEY_VARIABLE: token}), token)


def test_maintainer_source_reports_env_var_and_token_file_presence(tmp_path: Path) -> None:
    token_file = tmp_path / "maintainer_auth"
    token_file.write_text(f"{make_probe('m')}\n", encoding="utf-8")
    absent = maintainer_authorisation_source({TOKEN_FILE_VARIABLE: str(token_file)})
    assert absent == {
        "env_var": "HOLON_MAINTAINER_AUTH",
        "env_var_set": False,
        "token_file": str(token_file),
        "token_file_present": True,
    }
    present = maintainer_authorisation_source({TOKEN_FILE_VARIABLE: str(token_file), TOKEN_VARIABLE: make_probe("m")})
    assert present["env_var_set"] is True
    missing = maintainer_authorisation_source({TOKEN_FILE_VARIABLE: str(tmp_path / "missing")})
    assert missing["token_file_present"] is False


def test_credential_source_lines_never_contain_a_token_value(tmp_path: Path) -> None:
    token, agent_key = make_probe("m"), make_probe("k")
    token_file = tmp_path / "maintainer_auth"
    token_file.write_text(f"{token}\n", encoding="utf-8")
    env = {
        AGENT_KEY_VARIABLE: agent_key,
        TOKEN_VARIABLE: token,
        TOKEN_FILE_VARIABLE: str(token_file),
    }
    lines = credential_source_lines(credential_sources(ANTIGRAVITY, env))
    assert lines == [
        f"credential source: runner={ANTIGRAVITY} source={AGENT_KEY_VARIABLE}",
        (
            f"credential source: maintainer_authorisation env_var={TOKEN_VARIABLE} (set) "
            f"token_file={token_file} (present)"
        ),
    ]
    assert_no_fragment("\n".join(lines), token)
    assert_no_fragment("\n".join(lines), agent_key)


def _preflight_probe() -> PreflightResult:
    return PreflightResult(
        status=PreflightStatus.OK,
        agent=ANTIGRAVITY,
        model="gemini-3.8-flash-medium",
        image="holon/agent-antigravity",
        exit_code=0,
        output_excerpt="",
        hint="",
    )


def _run_doctor(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, as_json: bool) -> tuple[int, str]:
    argv = ["doctor", "--agent", ANTIGRAVITY, "--model", "gemini-3.8-flash-medium"]
    if as_json:
        argv.append("--json")
    args = cli.build_parser().parse_args(argv)
    monkeypatch.setenv(TOKEN_FILE_VARIABLE, str(tmp_path / "maintainer_auth"))
    for withheld in (AGENT_KEY_VARIABLE, "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "HOLON_AGENT_OAUTH_TOKEN"):
        monkeypatch.delenv(withheld, raising=False)
    monkeypatch.setattr(cli_doctor, "run_preflight_probe", lambda *_probe, **_options: _preflight_probe())
    monkeypatch.setattr(
        doctor_setup,
        "collect_setup_report",
        lambda *_a, **_kw: doctor_setup.SetupReport(
            items=(doctor_setup.SetupItem("docker", "ready", True, "docker and buildx ready", ""),)
        ),
    )
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        code = cli.run_doctor(args, fetch=_fetcher(HEALTH_OFF))
    return code, output.getvalue()


def test_doctor_json_has_credentials_section(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    token = make_probe("m")
    monkeypatch.setenv(TOKEN_VARIABLE, token)
    code, output = _run_doctor(monkeypatch, tmp_path, as_json=True)
    assert code == 0
    payload = json.loads(output)
    assert payload["credentials"] == {
        "runner": {"agent": ANTIGRAVITY, "source": "none"},
        "maintainer_authorisation": {
            "env_var": "HOLON_MAINTAINER_AUTH",
            "env_var_set": True,
            "token_file": str(tmp_path / "maintainer_auth"),
            "token_file_present": False,
        },
    }
    assert_no_fragment(output, token)


def test_doctor_text_prints_both_credential_lines(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv(TOKEN_VARIABLE, raising=False)
    code, output = _run_doctor(monkeypatch, tmp_path, as_json=False)
    assert code == 0
    lines = output.splitlines()
    runner_line = f"credential source: runner={ANTIGRAVITY} source=none"
    maintainer_line = (
        f"credential source: maintainer_authorisation env_var={TOKEN_VARIABLE} (unset) "
        f"token_file={tmp_path / 'maintainer_auth'} (missing)"
    )
    runner_position = lines.index(runner_line)
    maintainer_position = lines.index(maintainer_line)
    budgets_position = next(index for index, line in enumerate(lines) if line.startswith("budgets turn="))
    assert output.index("Agent runner") < output.index(runner_line)
    assert output.index("Model") < output.index(runner_line)
    assert runner_position + 1 == maintainer_position < budgets_position
    token = make_probe("m")
    monkeypatch.setenv(TOKEN_VARIABLE, token)
    _set_code, set_output = _run_doctor(monkeypatch, tmp_path, as_json=False)
    assert f"env_var={TOKEN_VARIABLE} (set)" in set_output
    assert_no_fragment(set_output, token)
