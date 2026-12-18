from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest
from sandbox_executor import flow_authorisation
from sandbox_executor.flow_authorisation import FlowAuthorisation, authorise, authorise_flow_run
from sandbox_executor.launcher import container_env

from tests.leak_assertions import assert_no_fragment, make_probe

DEFAULT_RUNNER = "antigravity-agent"
OTHER_RUNNER = "claude-agent"
ACCEPTED_PREFIX = "Maintainer authorisation accepted for "
ERROR_PREFIX = "Error: "
TOKEN_VARIABLE = "HOLON_MAINTAINER_AUTH"
TOKEN_FILE_VARIABLE = "HOLON_MAINTAINER_AUTH_FILE"
ABSENT = None
DIRECTORY = "<directory>"

GATED_OPTION_CASES = [
    pytest.param({"agent": OTHER_RUNNER}, "--agent", id="non-default-agent"),
    pytest.param({"skip_preflight": True}, "--skip-preflight", id="skip-preflight"),
    pytest.param({"allow_overlap": True}, "--allow-overlap", id="allow-overlap"),
]

REFUSAL_CASES = [
    pytest.param(ABSENT, "{token}\n", id="token-unset"),
    pytest.param("", "{token}\n", id="empty-token"),
    pytest.param(" \t ", "{token}\n", id="whitespace-only-token"),
    pytest.param("{token}", ABSENT, id="missing-file"),
    pytest.param("{token}", DIRECTORY, id="directory-in-place-of-the-file"),
    pytest.param("{token}", "", id="empty-file"),
    pytest.param("{token}", "\n{token}\n", id="empty-first-line"),
    pytest.param("{token}", " \t \n{token}\n", id="whitespace-only-first-line"),
    pytest.param(" ", " \n", id="whitespace-token-equal-to-whitespace-line"),
    pytest.param("{token}x", "{token}\n", id="mismatch"),
    pytest.param("{token}", "{token}x\n", id="token-is-a-prefix-of-the-line"),
    pytest.param("{token}", "{token} \n", id="trailing-space-in-the-file-is-not-normalised"),
    pytest.param(" {token}", "{token}\n", id="leading-space-in-the-token-is-not-normalised"),
    pytest.param("{token}", "another-line\n{token}\n", id="equal-to-the-second-line-only"),
]


@pytest.fixture(autouse=True)
def no_ambient_maintainer_authorisation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(TOKEN_VARIABLE, raising=False)
    monkeypatch.delenv(TOKEN_FILE_VARIABLE, raising=False)


def _flow_args(**options: object) -> argparse.Namespace:
    return argparse.Namespace(**{"agent": None, "skip_preflight": False, "allow_overlap": False, **options})


def _write_token_file(tmp_path: Path, content: str | None) -> Path:
    token_file = tmp_path / "maintainer_auth"
    if content == DIRECTORY:
        token_file.mkdir()
    elif content is not None:
        token_file.write_bytes(content.encode("utf-8"))
    return token_file


def _host_env(token_file: Path, presented: str | None = None, default_runner: str | None = DEFAULT_RUNNER) -> dict:
    env = {TOKEN_FILE_VARIABLE: str(token_file)}
    if presented is not None:
        env[TOKEN_VARIABLE] = presented
    if default_runner is not None:
        env["HOLON_AGENT"] = default_runner
    return env


def _authorised_env(tmp_path: Path, token: str | None = None) -> dict:
    token = token or make_probe("m")
    return _host_env(_write_token_file(tmp_path, f"{token}\n"), token)


def test_run_without_gated_option_is_allowed_and_never_reads_the_token_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[Path] = []
    monkeypatch.setattr(flow_authorisation, "_expected_token", reads.append)
    decision = authorise(_flow_args(), _host_env(tmp_path / "missing"), tmp_path / "missing")
    assert decision == FlowAuthorisation(gated=(), allowed=True)
    assert reads == []


@pytest.mark.parametrize("agent_flag", [DEFAULT_RUNNER, "antigravity", " Antigravity-Agent ", "", "   "])
def test_agent_flag_naming_the_default_runner_is_not_gated(tmp_path: Path, agent_flag: str) -> None:
    decision = authorise(_flow_args(agent=agent_flag), _host_env(tmp_path / "missing"), tmp_path / "missing")
    assert decision == FlowAuthorisation(gated=(), allowed=True)


def test_non_default_runner_is_refused_without_the_token_and_allowed_with_it(tmp_path: Path) -> None:
    env = _authorised_env(tmp_path)
    token_file = Path(env[TOKEN_FILE_VARIABLE])
    without_token = {key: value for key, value in env.items() if key != TOKEN_VARIABLE}
    assert authorise(_flow_args(agent=OTHER_RUNNER), without_token, token_file) == FlowAuthorisation(
        gated=("--agent",), allowed=False
    )
    assert authorise(_flow_args(agent="claude"), env, token_file) == FlowAuthorisation(gated=("--agent",), allowed=True)


@pytest.mark.parametrize("default_runner", [None, "   ", "no-such-runner"], ids=["unset", "blank", "unmapped"])
def test_agent_flag_is_not_gated_when_no_default_runner_resolves(tmp_path: Path, default_runner: str | None) -> None:
    env = _host_env(tmp_path / "missing", default_runner=default_runner)
    assert flow_authorisation.gated_options(_flow_args(agent=OTHER_RUNNER), env) == ()


def test_agent_flag_differing_from_the_harness_detected_runner_is_gated(tmp_path: Path) -> None:
    env = {**_host_env(tmp_path / "missing", default_runner=None), "CLAUDECODE": "1"}
    assert flow_authorisation.gated_options(_flow_args(agent="claude-agent"), env) == ()
    assert flow_authorisation.gated_options(_flow_args(agent="antigravity-agent"), env) == ("--agent",)


@pytest.mark.parametrize(("options", "option_name"), GATED_OPTION_CASES)
def test_each_gated_option_is_refused_without_the_token_and_allowed_with_it(
    tmp_path: Path, options: dict[str, object], option_name: str
) -> None:
    env = _authorised_env(tmp_path)
    token_file = Path(env[TOKEN_FILE_VARIABLE])
    assert authorise(_flow_args(**options), env, token_file) == FlowAuthorisation(gated=(option_name,), allowed=True)
    env[TOKEN_VARIABLE] = make_probe("w")
    assert authorise(_flow_args(**options), env, token_file) == FlowAuthorisation(gated=(option_name,), allowed=False)


def test_refusal_names_every_gated_option_and_how_to_authorise(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    token_file = tmp_path / "missing"
    args = _flow_args(agent=OTHER_RUNNER, skip_preflight=True, allow_overlap=True)
    assert authorise_flow_run(args, _host_env(token_file)) is False
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "Error: --agent, --skip-preflight, --allow-overlap requires maintainer authorisation. "
        f"Set HOLON_MAINTAINER_AUTH to the first line of the token file {token_file}; "
        "set HOLON_MAINTAINER_AUTH_FILE to name another token file.\n"
    )


@pytest.mark.parametrize(("presented", "file_content"), REFUSAL_CASES)
def test_gated_option_is_refused(tmp_path: Path, presented: str | None, file_content: str | None) -> None:
    token = make_probe("m")
    token_file = _write_token_file(tmp_path, file_content and file_content.format(token=token))
    env = _host_env(token_file, presented and presented.format(token=token))
    assert authorise(_flow_args(allow_overlap=True), env, token_file) == FlowAuthorisation(
        gated=("--allow-overlap",), allowed=False
    )


@pytest.mark.parametrize("line_terminator", ["", "\n", "\r\n"], ids=["none", "line-feed", "carriage-return-line-feed"])
def test_first_line_matches_whatever_its_line_terminator(tmp_path: Path, line_terminator: str) -> None:
    token = make_probe("m")
    token_file = _write_token_file(tmp_path, f"{token}{line_terminator}")
    assert authorise(_flow_args(skip_preflight=True), _host_env(token_file, token), token_file).allowed is True


def test_first_line_longer_than_the_read_cap_is_refused(tmp_path: Path) -> None:
    read_cap = flow_authorisation._TOKEN_LINE_BYTE_CAP
    token_file = _write_token_file(tmp_path, "t" * (read_cap + 1) + "\n")
    env = _host_env(token_file, "t" * read_cap)
    assert authorise(_flow_args(skip_preflight=True), env, token_file).allowed is False


def test_token_that_is_not_valid_utf8_is_compared_by_its_bytes(tmp_path: Path) -> None:
    token_bytes = b"\xff\xfe" + make_probe("m").encode("ascii")
    token_file = tmp_path / "maintainer_auth"
    token_file.write_bytes(token_bytes + b"\n")
    env = _host_env(token_file, token_bytes.decode("utf-8", "surrogateescape"))
    assert authorise(_flow_args(allow_overlap=True), env, token_file).allowed is True


def test_token_that_cannot_be_encoded_is_refused_without_an_error(tmp_path: Path) -> None:
    env = _authorised_env(tmp_path)
    env[TOKEN_VARIABLE] = "\ud800" + env[TOKEN_VARIABLE]
    assert authorise(_flow_args(allow_overlap=True), env, Path(env[TOKEN_FILE_VARIABLE])).allowed is False


def test_default_token_file_is_under_the_user_configuration_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    xdg_config_home = tmp_path / "xdg"
    home_default = tmp_path / "home" / ".config" / "holon" / "maintainer_auth"
    assert flow_authorisation.maintainer_token_file({"XDG_CONFIG_HOME": str(xdg_config_home)}) == (
        xdg_config_home / "holon" / "maintainer_auth"
    )
    assert flow_authorisation.maintainer_token_file({}) == home_default
    assert flow_authorisation.maintainer_token_file({"XDG_CONFIG_HOME": "relative/config"}) == home_default
    assert flow_authorisation.maintainer_token_file({TOKEN_FILE_VARIABLE: "  "}) == home_default
    assert flow_authorisation.maintainer_token_file({TOKEN_FILE_VARIABLE: "~/elsewhere"}) == (
        tmp_path / "home" / "elsewhere"
    )


def test_default_token_file_authorises_when_none_is_named(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    token = make_probe("m")
    default_file = tmp_path / "holon" / "maintainer_auth"
    default_file.parent.mkdir()
    default_file.write_text(f"{token}\n", encoding="utf-8")
    env = {"XDG_CONFIG_HOME": str(tmp_path), TOKEN_VARIABLE: token}
    assert authorise_flow_run(_flow_args(skip_preflight=True), env) is True
    assert capsys.readouterr().err == f"{ACCEPTED_PREFIX}--skip-preflight.\n"


def _reported_decision(
    env: dict, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> tuple[bool, str, str]:
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        allowed = authorise_flow_run(_flow_args(agent=OTHER_RUNNER, allow_overlap=True), env)
    captured = capsys.readouterr()
    assert captured.out == ""
    return allowed, captured.err, caplog.text


def test_token_never_appears_in_output_logs_or_the_decision(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    expected, presented_wrong = make_probe("m"), make_probe("w")
    env = _authorised_env(tmp_path, expected)
    token_file = Path(env[TOKEN_FILE_VARIABLE])
    for presented, is_allowed in ((expected, True), (presented_wrong, False)):
        env[TOKEN_VARIABLE] = presented
        allowed, stderr, log_text = _reported_decision(env, capsys, caplog)
        decision = authorise(_flow_args(allow_overlap=True), env, token_file)
        assert allowed is is_allowed and decision.allowed is is_allowed
        for token in (expected, presented_wrong):
            assert_no_fragment(stderr + log_text + repr(decision) + str(decision), token)


def test_decision_is_logged_with_the_option_names(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    env = _authorised_env(tmp_path)
    assert _reported_decision(env, capsys, caplog)[0] is True
    assert "Maintainer authorisation allowed for --agent, --allow-overlap" in caplog.messages
    env[TOKEN_VARIABLE] = make_probe("w")
    assert _reported_decision(env, capsys, caplog)[0] is False
    assert "Maintainer authorisation refused for --agent, --allow-overlap" in caplog.messages
    assert {record.name for record in caplog.records if "Maintainer authorisation" in record.message} == {
        "sandbox_executor.flow_authorisation"
    }


def test_exactly_one_stderr_line_reports_a_gated_decision_and_none_an_ungated_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    env = _authorised_env(tmp_path)
    _allowed, accepted_stderr, _log_text = _reported_decision(env, capsys, caplog)
    assert accepted_stderr == f"{ACCEPTED_PREFIX}--agent, --allow-overlap.\n"
    del env[TOKEN_VARIABLE]
    _allowed, refused_stderr, _log_text = _reported_decision(env, capsys, caplog)
    assert refused_stderr.startswith(ERROR_PREFIX) and refused_stderr.count("\n") == 1
    with caplog.at_level(logging.DEBUG):
        caplog.clear()
        assert authorise_flow_run(_flow_args(agent=DEFAULT_RUNNER), env) is True
    assert capsys.readouterr().err == ""
    assert not [message for message in caplog.messages if "Maintainer authorisation" in message]


def test_namespace_without_the_gated_attributes_is_ungated(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    env = _host_env(tmp_path / "missing")
    assert authorise(argparse.Namespace(), env, tmp_path / "missing") == FlowAuthorisation(gated=(), allowed=True)
    assert authorise_flow_run(argparse.Namespace(), env) is True
    assert capsys.readouterr().err == ""


_CHILD_AUTHORISES_AN_OVERLAP = (
    "import argparse, os; "
    "from sandbox_executor import flow_authorisation; "
    "token_file = flow_authorisation.maintainer_token_file(os.environ); "
    "print(flow_authorisation.authorise(argparse.Namespace(allow_overlap=True), os.environ, token_file))"
)


def _child_decision_under(forwarded: dict[str, str]) -> str:
    base_env = {key: value for key, value in os.environ.items() if not key.startswith("HOLON_")}
    # why: an ambient PYTHONPATH may put an installed copy of the package ahead of the one under test.
    import_path_under_test = {"PYTHONPATH": os.pathsep.join(entry for entry in sys.path if entry)}
    child = subprocess.run(
        [sys.executable, "-c", _CHILD_AUTHORISES_AN_OVERLAP],
        env={**base_env, **forwarded, **import_path_under_test},
        check=True,
        capture_output=True,
        text=True,
    )
    return child.stdout + child.stderr


def test_role_container_environment_withholds_the_maintainer_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = make_probe("m")
    token_file = _write_token_file(tmp_path, f"{token}\n")
    monkeypatch.setenv(TOKEN_VARIABLE, token)
    monkeypatch.setenv(TOKEN_FILE_VARIABLE, str(token_file))
    monkeypatch.setenv("HOLON_AGENT_LOG_BYTES", "4096")
    monkeypatch.setattr(container_env.mounts, "find_github_token", lambda: None)
    assert authorise(_flow_args(allow_overlap=True), os.environ, token_file).allowed is True

    forwarded = container_env.forwarded_env("executor", DEFAULT_RUNNER, pin_workspace=False)

    assert TOKEN_VARIABLE not in forwarded and TOKEN_FILE_VARIABLE not in forwarded
    assert forwarded["HOLON_AGENT_LOG_BYTES"] == "4096"
    assert str(token_file) not in forwarded.values()
    assert_no_fragment(" ".join(forwarded.values()), token)
    child_output = _child_decision_under(forwarded)
    assert "FlowAuthorisation(gated=('--allow-overlap',), allowed=False)" in child_output
    assert_no_fragment(child_output, token)
