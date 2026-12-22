from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from sandbox_executor import cli, flow_authorisation
from sandbox_executor.cli import main
from sandbox_executor.cli.commands import flow as flow_command
from sandbox_executor.cli.logging import PACKAGE_LOGGER_NAME, _CurrentStderrHandler, configure_cli_logging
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
    with caplog.at_level(logging.DEBUG, logger=PACKAGE_LOGGER_NAME):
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


def _decision_stderr(args: argparse.Namespace, env: dict, capsys: pytest.CaptureFixture[str]) -> str:
    authorise_flow_run(args, env)
    captured = capsys.readouterr()
    assert captured.out == ""
    return captured.err


def test_exactly_one_stderr_line_reports_a_gated_decision_and_none_an_ungated_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    gated, ungated = _flow_args(agent=OTHER_RUNNER, allow_overlap=True), _flow_args(agent=DEFAULT_RUNNER)
    env = _authorised_env(tmp_path)
    assert _decision_stderr(gated, env, capsys) == f"{ACCEPTED_PREFIX}--agent, --allow-overlap.\n"
    del env[TOKEN_VARIABLE]
    refused_stderr = _decision_stderr(gated, env, capsys)
    assert refused_stderr.startswith(ERROR_PREFIX) and refused_stderr.count("\n") == 1
    assert _decision_stderr(ungated, env, capsys) == ""
    with caplog.at_level(logging.DEBUG, logger=PACKAGE_LOGGER_NAME):
        caplog.clear()
        assert authorise_flow_run(ungated, env) is True
    assert not [message for message in caplog.messages if "Maintainer authorisation" in message]


@pytest.fixture
def cli_logging_configured() -> Iterator[None]:
    package_logger = logging.getLogger(PACKAGE_LOGGER_NAME)
    saved_level, saved_handlers = package_logger.level, list(package_logger.handlers)
    package_logger.handlers = [h for h in saved_handlers if not isinstance(h, _CurrentStderrHandler)]
    package_logger.setLevel(logging.NOTSET)
    configure_cli_logging()
    yield
    package_logger.handlers = saved_handlers
    package_logger.setLevel(saved_level)


@pytest.mark.usefixtures("cli_logging_configured")
def test_configured_cli_logging_adds_no_stderr_line_to_a_decision(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gated = _flow_args(agent=OTHER_RUNNER, allow_overlap=True)
    env = _authorised_env(tmp_path)
    assert _decision_stderr(gated, env, capsys) == f"{ACCEPTED_PREFIX}--agent, --allow-overlap.\n"
    env[TOKEN_VARIABLE] = make_probe("w")
    refused_stderr = _decision_stderr(gated, env, capsys)
    assert refused_stderr.startswith(ERROR_PREFIX) and refused_stderr.count("\n") == 1
    assert _decision_stderr(_flow_args(agent=DEFAULT_RUNNER), env, capsys) == ""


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
    monkeypatch.setattr(container_env.mounts, "resolve_github_token", lambda: (None, "none"))
    assert authorise(_flow_args(allow_overlap=True), os.environ, token_file).allowed is True

    forwarded = container_env.forwarded_env("executor", DEFAULT_RUNNER, pin_workspace=False)

    assert TOKEN_VARIABLE not in forwarded and TOKEN_FILE_VARIABLE not in forwarded
    assert forwarded["HOLON_AGENT_LOG_BYTES"] == "4096"
    assert str(token_file) not in forwarded.values()
    assert_no_fragment(" ".join(forwarded.values()), token)
    child_output = _child_decision_under(forwarded)
    assert "FlowAuthorisation(gated=('--allow-overlap',), allowed=False)" in child_output
    assert_no_fragment(child_output, token)


UNGATED_STAGES = ["checkpoint", "pipeline"]
GATED_COMMAND_CASES = [
    pytest.param(["--agent", OTHER_RUNNER, "--model", "claude-opus-5-5"], "--agent", id="non-default-agent"),
    pytest.param(["--skip-preflight"], "--skip-preflight", id="skip-preflight"),
    pytest.param(["--allow-overlap"], "--allow-overlap", id="allow-overlap"),
]


@dataclass
class _FlowCommand:
    monkeypatch: pytest.MonkeyPatch
    directory: Path
    stages_reached: list[str] = field(default_factory=list)

    @property
    def token_file(self) -> Path:
        return self.directory / "maintainer_auth"

    def present_token(self, presented: str | None, file_content: str | None) -> None:
        _write_token_file(self.directory, file_content)
        self.monkeypatch.setenv(TOKEN_FILE_VARIABLE, str(self.token_file))
        if presented is not None:
            self.monkeypatch.setenv(TOKEN_VARIABLE, presented)

    def authorise_with(self, token: str) -> None:
        self.present_token(token, f"{token}\n")

    def invoke(self, *options: str) -> None:
        intent_file = self.directory / "intent.json"
        intent_file.write_text(json.dumps({"slug": "authorisation-gate", "goal": "gate test"}), encoding="utf-8")
        self.stages_reached.clear()
        self.monkeypatch.setattr(sys, "argv", ["holon", "flow", str(intent_file), "--dry-run", *options])
        main()

    def exit_code(self, *options: str) -> object:
        with pytest.raises(SystemExit) as flow_exit:
            self.invoke(*options)
        return flow_exit.value.code


@pytest.fixture
def flow(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, feature_worktree_cwd: str) -> _FlowCommand:
    command = _FlowCommand(monkeypatch, tmp_path)
    resolve_checkpoint_and_intent = flow_command._resolve_checkpoint_and_intent

    def record_checkpoint_resolution(args: argparse.Namespace) -> object:
        command.stages_reached.append("checkpoint")
        return resolve_checkpoint_and_intent(args)

    def record_pipeline(**_pipeline_arguments: object) -> dict[str, str]:
        command.stages_reached.append("pipeline")
        return {"status": "ok"}

    monkeypatch.setenv("HOLON_AGENT", DEFAULT_RUNNER)
    monkeypatch.setenv("HOLON_MODEL", "gemini-3.8-flash-medium")
    monkeypatch.setattr(flow_command, "_resolve_checkpoint_and_intent", record_checkpoint_resolution)
    monkeypatch.setattr(cli, "run_flow_pipeline", record_pipeline)
    monkeypatch.setattr(cli, "preflight_gate", lambda *_probe, **_options: command.stages_reached.append("preflight"))
    return command


def _authorisation_lines(stderr: str) -> list[str]:
    return [line for line in stderr.splitlines() if line.startswith((ERROR_PREFIX, ACCEPTED_PREFIX))]


@pytest.mark.parametrize("options", [[], ["--agent", DEFAULT_RUNNER], ["--agent", "antigravity"]])
def test_flow_on_the_default_runner_needs_no_authorisation(
    flow: _FlowCommand, capsys: pytest.CaptureFixture[str], options: list[str]
) -> None:
    assert flow.exit_code(*options) == 0
    assert flow.stages_reached == UNGATED_STAGES
    assert _authorisation_lines(capsys.readouterr().err) == []


@pytest.mark.parametrize(("options", "option_name"), GATED_COMMAND_CASES)
def test_flow_refuses_each_gated_option_before_any_stage(
    flow: _FlowCommand, capsys: pytest.CaptureFixture[str], options: list[str], option_name: str
) -> None:
    flow.monkeypatch.setenv(TOKEN_FILE_VARIABLE, str(flow.token_file))
    assert flow.exit_code(*options) == 1
    assert flow.stages_reached == []
    assert _authorisation_lines(capsys.readouterr().err) == [
        f"Error: {option_name} requires maintainer authorisation. Set HOLON_MAINTAINER_AUTH to the first line of "
        f"the token file {flow.token_file}; set HOLON_MAINTAINER_AUTH_FILE to name another token file."
    ]


def test_flow_refusal_names_every_gated_option(flow: _FlowCommand, capsys: pytest.CaptureFixture[str]) -> None:
    assert flow.exit_code("--skip-preflight", "--allow-overlap", "--agent", OTHER_RUNNER) == 1
    assert flow.stages_reached == []
    (refusal,) = _authorisation_lines(capsys.readouterr().err)
    assert refusal.startswith("Error: --agent, --skip-preflight, --allow-overlap requires maintainer authorisation.")


@pytest.mark.parametrize(("options", "option_name"), GATED_COMMAND_CASES)
def test_flow_proceeds_with_each_gated_option_once_authorised(
    flow: _FlowCommand, capsys: pytest.CaptureFixture[str], options: list[str], option_name: str
) -> None:
    flow.authorise_with(make_probe("m"))
    assert flow.exit_code(*options) == 0
    assert flow.stages_reached == UNGATED_STAGES
    assert _authorisation_lines(capsys.readouterr().err) == [f"{ACCEPTED_PREFIX}{option_name}."]


@pytest.mark.parametrize(
    ("presented", "file_content"),
    [
        pytest.param("", "{token}\n", id="empty-token"),
        pytest.param("{token}", ABSENT, id="missing-file"),
        pytest.param("{token}x", "{token}\n", id="mismatch"),
    ],
)
def test_flow_refuses_a_gated_option_without_a_matching_token(
    flow: _FlowCommand, presented: str, file_content: str | None
) -> None:
    token = make_probe("m")
    flow.present_token(presented.format(token=token), file_content and file_content.format(token=token))
    assert flow.exit_code("--allow-overlap") == 1
    assert flow.stages_reached == []


def test_flow_never_shows_the_token(
    flow: _FlowCommand, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    expected, presented_wrong = make_probe("m"), make_probe("w")
    flow.present_token(expected, f"{expected}\n")
    with caplog.at_level(logging.DEBUG, logger=PACKAGE_LOGGER_NAME):
        assert flow.exit_code("--allow-overlap", "--skip-preflight") == 0
        flow.monkeypatch.setenv(TOKEN_VARIABLE, presented_wrong)
        assert flow.exit_code("--allow-overlap", "--skip-preflight") == 1
    captured = capsys.readouterr()
    assert [line.split(" for ")[0] for line in caplog.messages if line.startswith("Maintainer authorisation")] == [
        "Maintainer authorisation allowed",
        "Maintainer authorisation refused",
    ]
    for token in (expected, presented_wrong):
        assert_no_fragment(captured.out + captured.err + caplog.text, token)


def test_flow_refusal_stops_the_run_even_when_exit_returns(flow: _FlowCommand) -> None:
    exit_codes: list[object] = []
    flow.monkeypatch.setattr(sys, "exit", exit_codes.append)
    flow.invoke("--allow-overlap")
    assert exit_codes == [1]
    assert flow.stages_reached == []


def test_flow_refuses_when_the_gate_itself_fails(flow: _FlowCommand, capsys: pytest.CaptureFixture[str]) -> None:
    def failing_gate(*_gate_arguments: object) -> FlowAuthorisation:
        raise RuntimeError("the gate could not be evaluated")

    flow.authorise_with(make_probe("m"))
    flow.monkeypatch.setattr(flow_authorisation, "authorise", failing_gate)
    assert flow.exit_code("--allow-overlap") == 1
    assert flow.stages_reached == []
    assert "Error during flow execution: the gate could not be evaluated" in capsys.readouterr().err


def test_parser_still_rejects_the_removed_skip_review_flag(
    flow: _FlowCommand, capsys: pytest.CaptureFixture[str]
) -> None:
    flow.authorise_with(make_probe("m"))
    assert flow.exit_code("--skip-review", "--allow-overlap") == 2
    assert flow.stages_reached == []
    stderr = capsys.readouterr().err
    assert "unrecognized arguments: --skip-review" in stderr
    assert _authorisation_lines(stderr) == []


def test_maintainer_authorised_accepts_the_matching_token(tmp_path: Path) -> None:
    token = make_probe("m")
    token_file = _write_token_file(tmp_path, f"{token}\nan ignored second line\n")
    assert flow_authorisation.maintainer_authorised(_host_env(token_file, token)) is True


def test_maintainer_authorised_refuses_a_mismatched_token(tmp_path: Path) -> None:
    token_file = _write_token_file(tmp_path, f"{make_probe('m')}\n")
    assert flow_authorisation.maintainer_authorised(_host_env(token_file, make_probe("x"))) is False


def test_maintainer_authorised_refuses_when_the_token_file_is_missing(tmp_path: Path) -> None:
    assert flow_authorisation.maintainer_authorised(_host_env(tmp_path / "missing", make_probe("m"))) is False


def test_maintainer_authorised_refuses_when_the_variable_is_unset(tmp_path: Path) -> None:
    token_file = _write_token_file(tmp_path, f"{make_probe('m')}\n")
    assert flow_authorisation.maintainer_authorised(_host_env(token_file)) is False


def test_maintainer_authorised_reads_the_process_environment_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = make_probe("m")
    monkeypatch.setenv(TOKEN_FILE_VARIABLE, str(_write_token_file(tmp_path, f"{token}\n")))
    assert flow_authorisation.maintainer_authorised() is False
    monkeypatch.setenv(TOKEN_VARIABLE, token)
    assert flow_authorisation.maintainer_authorised() is True
