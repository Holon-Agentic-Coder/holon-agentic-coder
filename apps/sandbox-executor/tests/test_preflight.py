import json
import logging
import os
import pathlib
import re
import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest
from sandbox_executor import claude_keychain, preflight, preflight_image_commit, preflight_outage
from sandbox_executor.cli import PACKAGE_LOGGER_NAME, _CurrentStderrHandler, configure_cli_logging, main
from sandbox_executor.cli.preflight import preflight_gate
from sandbox_executor.flow import get_default_checkpoint_path
from sandbox_executor.launcher.coherence import FlowProxyChoice
from sandbox_executor.preflight import (
    PROBE_PROMPT,
    PreflightResult,
    PreflightStatus,
    classify_probe_output,
    resolve_timeout,
    run_preflight_probe,
)
from sandbox_executor.preflight_secret_args import reference_secret_args

from tests.flow.lookup_patch import patch_lookup_sites
from tests.leak_assertions import CREDENTIAL_FREE_URLS, assert_no_leak, make_probe, make_url_probe, url_userinfo_cases

_NO_PROXY = FlowProxyChoice(spawn_sidecar=False, attach_running_proxy=False)


@pytest.fixture
def probe_env(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("HOLON_ROLE", "HOLON_IN_SANDBOX", "HOLON_SKIP_PREFLIGHT", "HOLON_AGENT_SETTINGS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOLON_AGENT_KEY", "sk-test-very-secret-value")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-test-very-secret-value")
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setattr(preflight, "DEFAULT_RETRY_DELAY_SECONDS", 0.0)
    return tmp_path


def _result(status: PreflightStatus, agent: str = "antigravity-agent") -> PreflightResult:
    return PreflightResult(
        status=status,
        agent=agent,
        model="m",
        image="holon/agent-antigravity",
        exit_code=0 if status is PreflightStatus.OK else 1,
        output_excerpt="",
        hint="",
    )


@pytest.mark.parametrize(
    ("exit_code", "output", "expected"),
    [
        (0, "OK", PreflightStatus.OK),
        (0, "", PreflightStatus.UNKNOWN),
        (0, "   \n", PreflightStatus.UNKNOWN),
        (1, "Error 429: Too Many Requests", PreflightStatus.QUOTA_EXHAUSTED),
        (1, "status: RESOURCE_EXHAUSTED quota", PreflightStatus.QUOTA_EXHAUSTED),
        (1, "You exceeded your current quota, please check your plan", PreflightStatus.QUOTA_EXHAUSTED),
        (1, "Error: org spend limit reached", PreflightStatus.QUOTA_EXHAUSTED),
        (1, "Billing hard limit has been reached", PreflightStatus.QUOTA_EXHAUSTED),
        (1, "Your credit balance is too low to access the API", PreflightStatus.QUOTA_EXHAUSTED),
        (1, "Account is out of credits", PreflightStatus.QUOTA_EXHAUSTED),
        (0, "rate limit reached", PreflightStatus.QUOTA_EXHAUSTED),
        (1, "Error: not logged in. Please run agy login", PreflightStatus.NOT_LOGGED_IN),
        (1, "Error: Missing required API credentials for agent 'antigravity'.", PreflightStatus.NOT_LOGGED_IN),
        (1, "session directory does not exist", PreflightStatus.NOT_LOGGED_IN),
        (1, "Your API key has expired", PreflightStatus.EXPIRED_KEY),
        (1, "401 Unauthorized: invalid x-api-key", PreflightStatus.EXPIRED_KEY),
        (1, "rpc error: UNAUTHENTICATED", PreflightStatus.EXPIRED_KEY),
        (1, "invalid model selection (--model 'x' --effort 'medium')", PreflightStatus.UNKNOWN),
        (None, "", PreflightStatus.UNKNOWN),
        (125, "docker: Error response from daemon: pull access denied", PreflightStatus.UNKNOWN),
        # why: an exit-0 probe that answered is ok, whatever incidental output the runner logged around the reply
        (0, "OK\nwarning: cached session token expired, refreshed", PreflightStatus.OK),
        (0, "OK\n...token expired...", PreflightStatus.OK),
        (0, "[debug] HTTP 401 retry succeeded\nOK.", PreflightStatus.OK),
        (0, "OK\nrate limit headroom: 12 requests", PreflightStatus.OK),
        # why: bare status codes and a bare "expired" are not failure signals on their own
        (1, "request id req-429-abc failed", PreflightStatus.UNKNOWN),
        (1, "cache expired; aborting", PreflightStatus.UNKNOWN),
        (1, "HTTP 401", PreflightStatus.EXPIRED_KEY),
        (1, "status code: 429", PreflightStatus.QUOTA_EXHAUSTED),
        (1, "OK", PreflightStatus.UNKNOWN),
    ],
)
def test_classifier_truth_table(exit_code, output, expected):
    assert classify_probe_output(exit_code, output) is expected


def test_timeout_resolution(monkeypatch):
    monkeypatch.delenv("HOLON_PREFLIGHT_TIMEOUT", raising=False)
    assert resolve_timeout() == 60.0
    monkeypatch.setenv("HOLON_PREFLIGHT_TIMEOUT", "5")
    assert resolve_timeout() == 5.0
    assert resolve_timeout(2) == 2.0
    monkeypatch.setenv("HOLON_PREFLIGHT_TIMEOUT", "nonsense")
    assert resolve_timeout() == 60.0


def test_probe_runs_runner_in_its_container_and_redacts(probe_env):
    env_files: list[list[str]] = []

    def run(cmd, **kwargs):
        with open(_env_file_of(cmd), encoding="utf-8") as fh:
            env_files.append(fh.read().splitlines())
        return subprocess.CompletedProcess(
            args=[], returncode=1, stdout="", stderr="429 quota hit for key sk-test-very-secret-value"
        )

    runner_fn = MagicMock(side_effect=run)
    res = run_preflight_probe("antigravity-agent", "gemini-3.8-flash-medium", timeout=7, runner_fn=runner_fn)

    assert res.status is PreflightStatus.QUOTA_EXHAUSTED
    assert "sk-test-very-secret-value" not in res.output_excerpt
    assert "sk-test-very-secret-value" not in res.format_report()
    assert "sk-test-very-secret-value" not in json.dumps(res.to_dict())

    cmd = runner_fn.call_args[0][0]
    assert cmd[:2] == ["docker", "run"] and "--rm" in cmd
    assert "sk-test-very-secret-value" not in " ".join(cmd)
    assert runner_fn.call_args[1]["timeout"] == 7
    assert "holon/agent-antigravity" in cmd
    assert "--cap-drop=ALL" in cmd
    assert "HOLON_AGENT_ID=antigravity" in env_files[0]
    assert not any(item.startswith("HOLON_") for item in cmd)
    assert not any(line.startswith("HOLON_ROLE=") for line in env_files[0])
    tail = cmd[cmd.index("holon/agent-antigravity") + 1 :]
    assert tail[0] == "agy"
    assert tail[tail.index("--model") : tail.index("--model") + 2] == ["--model", "gemini-3.8-flash-medium"]
    assert "--effort" in tail
    assert tail[-1] == PROBE_PROMPT


def _set_probe_values(monkeypatch):
    # why: the claude runner ignores HOLON_AGENT_KEY, so the key goes in ANTHROPIC_API_KEY
    agent_probe = make_probe("key")
    settings_probe = make_probe("settings")
    settings = '{"env":{"CLAUDE_CODE_OAUTH_TOKEN":"' + settings_probe + '"}}'
    monkeypatch.setenv("ANTHROPIC_API_KEY", agent_probe)
    monkeypatch.setenv("HOLON_AGENT_SETTINGS", settings)
    return agent_probe, settings


def _env_file_of(cmd):
    return cmd[cmd.index("--env-file") + 1]


def test_probe_keeps_credentials_off_the_docker_argv(probe_env, monkeypatch, isolated_env_file_dir):
    agent_probe, settings = _set_probe_values(monkeypatch)
    seen = {}

    def runner_fn(cmd, **kwargs):
        path = _env_file_of(cmd)
        seen["path"] = path
        seen["mode"] = os.stat(path).st_mode & 0o777
        with open(path, encoding="utf-8") as fh:
            seen["lines"] = fh.read().splitlines()
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="OK\n", stderr="")

    res = run_preflight_probe("claude-agent", "claude-opus-5-5", runner_fn=runner_fn)

    assert res.ok
    argv = " ".join(seen["cmd"])
    for sample in (agent_probe, settings):
        assert sample not in argv
    assert "HOLON_SKIP_PREFLIGHT=1" in seen["lines"]
    assert not any(item.startswith("HOLON_") for item in seen["cmd"])
    assert seen["cmd"][2] == "--env-file"
    assert os.path.dirname(seen["path"]) == str(isolated_env_file_dir)
    assert seen["mode"] == 0o600
    assert f"ANTHROPIC_API_KEY={agent_probe}" in seen["lines"]
    assert not any(line.startswith("HOLON_AGENT_KEY=") for line in seen["lines"])
    assert f"HOLON_AGENT_SETTINGS={settings}" in seen["lines"]
    tail = seen["cmd"][seen["cmd"].index("holon/agent-claude") + 1 :]
    assert tail[:2] == ["sh", "-c"]
    assert 'printf %s "${HOLON_AGENT_SETTINGS}" >"$s' in tail[2]
    assert '--settings "$s' in tail[2]
    assert not os.path.exists(seen["path"])


def test_probe_drops_a_stale_retired_repo_url(probe_env, monkeypatch, isolated_env_file_dir):
    def probe_once():
        seen = {}
        assert run_preflight_probe("claude-agent", "claude-opus-5-5", runner_fn=_record_probe(seen)).ok
        cmd = ["<env-file>" if arg == _env_file_of(seen["cmd"]) else arg for arg in seen["cmd"]]
        name = cmd.index("--name") + 1
        cmd[name] = "<name>"
        return cmd, seen["lines"]

    baseline = probe_once()
    monkeypatch.setenv("HOLON_REPO_URL", "https://ci-user:stale-secret@github.com/o/r.git")
    cmd, lines = probe_once()

    assert (cmd, lines) == baseline
    assert not any("HOLON_REPO_URL" in item or "stale-secret" in item for item in [*cmd, *lines])


def _record_probe(seen):
    def runner_fn(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["env"] = kwargs.get("env")
        if "--env-file" in cmd:
            with open(_env_file_of(cmd), encoding="utf-8") as fh:
                seen["lines"] = fh.read().splitlines()
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="OK\n", stderr="")

    return runner_fn


@pytest.mark.parametrize(
    ("form", "separators"), [pytest.param(form, seps, id=case_id) for case_id, form, seps in url_userinfo_cases()]
)
@pytest.mark.parametrize("name", ["HOLON_PROXY_URL", "HOLON_LOCAL_BASE_URL", "HOLON_MIRROR_ENDPOINT"])
def test_probe_keeps_url_userinfo_off_the_argv_in_every_shape(  # noqa: PLR0913
    probe_env, monkeypatch, isolated_env_file_dir, name, form, separators
):
    value, parts = make_url_probe(form, separators)
    monkeypatch.setenv(name, value)
    seen = {}

    assert run_preflight_probe("claude-agent", "claude-opus-5-5", runner_fn=_record_probe(seen)).ok

    for part in parts:
        assert_no_leak(part, seen["cmd"])
    assert f"{name}={value}" in seen["lines"]


@pytest.mark.parametrize("value", CREDENTIAL_FREE_URLS)
def test_probe_passes_a_credential_free_url_verbatim_in_the_env_file(
    probe_env, monkeypatch, isolated_env_file_dir, value
):
    monkeypatch.setenv("HOLON_PROXY_URL", value)
    seen = {}

    assert run_preflight_probe("claude-agent", "claude-opus-5-5", runner_fn=_record_probe(seen)).ok

    assert f"HOLON_PROXY_URL={value}" in seen["lines"]
    assert not any("HOLON_PROXY_URL" in item for item in seen["cmd"])


def test_probe_names_a_multiline_settings_json_bare_and_hands_its_value_to_docker(probe_env, monkeypatch):
    # why: a docker env-file cannot carry a line break, so a multi-line value goes as `-e NAME` with docker's env
    sample = make_probe("bare")
    settings = '{\n  "model": "m",\n  "apiKeyHelper": "' + sample + '"\n}'
    monkeypatch.setenv("HOLON_AGENT_SETTINGS", settings)
    seen = {}

    assert run_preflight_probe("claude-agent", "claude-opus-5-5", runner_fn=_record_probe(seen)).ok

    assert_no_leak(sample, seen["cmd"])
    assert seen["cmd"][seen["cmd"].index("HOLON_AGENT_SETTINGS") - 1] == "-e"
    assert seen["env"]["HOLON_AGENT_SETTINGS"] == settings
    assert '--settings "$s' in seen["cmd"][-1]


def test_probe_passes_a_credential_free_single_line_settings_json_in_the_env_file(
    probe_env, monkeypatch, isolated_env_file_dir
):
    settings = '{"model": "' + make_probe("model") + '"}'
    monkeypatch.setenv("HOLON_AGENT_SETTINGS", settings)
    seen = {}

    assert run_preflight_probe("claude-agent", "claude-opus-5-5", runner_fn=_record_probe(seen)).ok

    assert f"HOLON_AGENT_SETTINGS={settings}" in seen["lines"]
    assert settings not in " ".join(seen["cmd"])
    tail = seen["cmd"][seen["cmd"].index("holon/agent-claude") + 1 :]
    assert tail[:2] == ["sh", "-c"]
    assert "exec claude " in tail[2]
    assert 'printf %s "${HOLON_AGENT_SETTINGS}" >"$s' in tail[2]
    assert '--settings "$s' in tail[2]


def test_probe_keeps_a_file_path_settings_value_as_a_variable_reference():
    # why: only inline JSON is materialised to a file; a path value already names the file claude should read
    path = "/run/secrets/" + make_probe("settings") + ".json"

    cmd = reference_secret_args(["claude", "--settings", path, "-p", "hi"], {"HOLON_AGENT_SETTINGS": path})

    assert cmd == ["sh", "-c", 'exec claude --settings "${HOLON_AGENT_SETTINGS}" -p hi']


def test_probe_passes_a_bare_credential_under_a_plain_holon_name_only_in_the_env_file(
    probe_env, monkeypatch, isolated_env_file_dir
):
    sample = make_probe("bare")
    monkeypatch.setenv("HOLON_EXAMPLE_SETTING", sample)
    seen = {}

    assert run_preflight_probe("antigravity-agent", "gemini-3.8-flash-medium", runner_fn=_record_probe(seen)).ok

    assert_no_leak(sample, seen["cmd"])
    assert f"HOLON_EXAMPLE_SETTING={sample}" in seen["lines"]


def test_probe_keeps_the_runner_binary_literal_without_a_referenced_argument(
    probe_env, monkeypatch, isolated_env_file_dir
):
    seen = {}

    assert run_preflight_probe("claude-agent", "claude-opus-5-5", runner_fn=_record_probe(seen)).ok

    assert "HOLON_AGENT_ID=claude" in seen["lines"]
    tail = seen["cmd"][seen["cmd"].index("holon/agent-claude") + 1 :]
    assert tail[0] == "claude"


@pytest.mark.parametrize(
    "failure",
    [subprocess.TimeoutExpired(["docker"], 1), OSError("docker vanished"), RuntimeError("unexpected")],
    ids=["timeout", "oserror", "unexpected"],
)
def test_probe_env_file_is_removed_when_the_probe_fails(probe_env, monkeypatch, isolated_env_file_dir, failure):
    _set_probe_values(monkeypatch)
    paths = []

    def runner_fn(cmd, **kwargs):
        if cmd[:2] == ["docker", "run"]:
            paths.append(_env_file_of(cmd))
            assert os.path.exists(paths[-1])
            raise failure
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    if isinstance(failure, RuntimeError):
        with pytest.raises(RuntimeError):
            run_preflight_probe("antigravity-agent", "m", timeout=1, runner_fn=runner_fn)
    else:
        assert run_preflight_probe("antigravity-agent", "m", timeout=1, runner_fn=runner_fn).status is (
            PreflightStatus.UNKNOWN
        )
    assert paths and not os.path.exists(paths[0])
    assert os.listdir(isolated_env_file_dir) == []


def test_probe_returns_unknown_when_the_env_file_dir_cannot_be_created(probe_env, monkeypatch):
    from sandbox_executor.launcher import env_files

    _set_probe_values(monkeypatch)

    def failing_dir():
        raise PermissionError("env-file dir not creatable")

    monkeypatch.setattr(env_files, "env_file_dir", failing_dir)
    runner_fn = MagicMock()
    res = run_preflight_probe("claude-agent", "claude-opus-5-5", runner_fn=runner_fn)
    assert res.status is PreflightStatus.UNKNOWN
    assert "env-file dir not creatable" in res.output_excerpt
    runner_fn.assert_not_called()


def test_probe_rejects_a_multiline_credential_without_running(probe_env, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", make_probe("line") + "\n" + make_probe("break"))
    runner_fn = MagicMock()
    res = run_preflight_probe("claude-agent", "claude-opus-5-5", runner_fn=runner_fn)
    assert res.status is PreflightStatus.UNKNOWN
    assert "ANTHROPIC_API_KEY" in res.output_excerpt
    runner_fn.assert_not_called()


def test_redact_output_masks_agent_settings_and_bare_anthropic_tokens(probe_env, monkeypatch):
    settings = '{"env":{"CLAUDE_CODE_OAUTH_TOKEN":"fake-settings-oauth-value"}}'
    monkeypatch.setenv("HOLON_AGENT_SETTINGS", settings)
    text = f"settings {settings} rejected; token sk-ant-oat01-fakeFAKE_value-123 expired"

    redacted = preflight.redact_output(text)

    assert settings not in redacted
    assert "fake-settings-oauth-value" not in redacted
    assert "sk-ant-" not in redacted
    assert "expired" in redacted


def test_redact_output_routes_through_canonical_provider_token_sweep(probe_env):
    fake = "gh" + "p_" + "fakeProbeValue" * 3
    redacted = preflight.redact_output(f"probe said: {fake} rejected")
    assert fake not in redacted
    assert "rejected" in redacted


def test_probe_ok(probe_env):
    runner_fn = MagicMock(return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="OK\n", stderr=""))
    res = run_preflight_probe("claude-agent", "claude-opus-5-5", runner_fn=runner_fn)
    assert res.ok
    assert res.image == "holon/agent-claude"


def test_probe_without_any_credential_reports_not_logged_in_without_calling(probe_env, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    runner_fn = MagicMock()
    res = run_preflight_probe("claude-agent", "claude-opus-5-5", runner_fn=runner_fn)
    assert res.status is PreflightStatus.NOT_LOGGED_IN
    for text in (res.hint, res.output_excerpt):
        assert claude_keychain.store_command() in text
        assert "claude setup-token" in text
        assert ".holon/secrets" not in text
    assert "HOLON_AGENT_KEY" not in res.hint
    assert (
        res.hint.index("claude setup-token")
        < res.hint.index("CLAUDE_CODE_OAUTH_TOKEN")
        < res.hint.index("ANTHROPIC_API_KEY")
    )
    runner_fn.assert_not_called()


def test_probe_without_docker(probe_env):
    with patch("sandbox_executor.preflight.shutil.which", return_value=None):
        res = run_preflight_probe("antigravity-agent", "m")
    assert res.status is PreflightStatus.UNKNOWN
    assert "docker" in res.hint


def test_probe_skipped_in_pi_host_local_mode(probe_env, monkeypatch):
    with patch("sandbox_executor.preflight.local_llm.local_llm_requested", return_value=True):
        res = run_preflight_probe("pi-agent", "m", runner_fn=MagicMock())
    assert res.ok and res.skipped


def _run_main(argv: list[str]) -> int:
    with patch.object(sys, "argv", argv), pytest.raises(SystemExit) as exc_info:
        main()
    return exc_info.value.code


@pytest.mark.parametrize(("status", "code"), [(PreflightStatus.OK, 0), (PreflightStatus.EXPIRED_KEY, 1)])
def test_doctor_exit_codes_and_json(probe_env, capsys, status, code):
    with patch("sandbox_executor.cli.doctor.run_preflight_probe", return_value=_result(status)) as probe:
        assert (
            _run_main(
                [
                    "holon",
                    "doctor",
                    "--agent",
                    "antigravity-agent",
                    "--model",
                    "gemini-3.8-flash-medium",
                    "--json",
                    "--timeout",
                    "3",
                ]
            )
            == code
        )
    payload = json.loads(capsys.readouterr().out)
    assert payload["agent"]["value"] == "antigravity-agent"
    assert payload["agent"]["source"] == "flag"
    assert payload["model"]["value"] == "gemini-3.8-flash-medium"
    assert payload["model"]["source"] == "flag"
    assert payload["preflight"]["status"] == status.value
    assert probe.call_args[1]["timeout"] == 3


def test_doctor_exits_with_error_without_agent(probe_env, capsys):
    with patch("sandbox_executor.cli.doctor.run_preflight_probe") as probe:
        assert _run_main(["holon", "doctor"]) == 1
    probe.assert_not_called()
    assert "mandatory" in capsys.readouterr().err


def test_doctor_reports_harness_detection(probe_env, monkeypatch, capsys):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("HOLON_MODEL", "claude-opus-5-5")
    with patch("sandbox_executor.cli.doctor.run_preflight_probe", return_value=_result(PreflightStatus.OK)) as probe:
        assert _run_main(["holon", "doctor"]) == 0
    out = capsys.readouterr().out
    assert "claude-agent (source: harness, harness detection, marker CLAUDECODE)" in out
    assert probe.call_args[0][:2] == ("claude-agent", "claude-opus-5-5")


def test_doctor_unmapped_runner(probe_env, monkeypatch, capsys):
    monkeypatch.setenv("HOLON_AGENT", "foo-agent")
    with patch("sandbox_executor.cli.doctor.run_preflight_probe") as probe:
        assert _run_main(["holon", "doctor"]) == 1
    probe.assert_not_called()
    assert "HOLON_AGENT" in capsys.readouterr().err


@pytest.mark.parametrize(("command", "target"), [("plan", "I-1/_"), ("execute", "I-1/P-2/_")])
def test_plan_and_execute_abort_before_container_on_failed_probe(probe_env, monkeypatch, capsys, command, target):
    monkeypatch.setenv("HOLON_AGENT", "antigravity-agent")
    monkeypatch.setenv("HOLON_MODEL", "gemini-3.8-flash-medium")
    with (
        patch(
            "sandbox_executor.cli.preflight.run_preflight_probe", return_value=_result(PreflightStatus.QUOTA_EXHAUSTED)
        ) as probe,
        patch("sandbox_executor.launcher.containers.run_docker_container") as docker,
    ):
        assert _run_main(["holon", command, target]) == 1
    probe.assert_called_once()
    docker.assert_not_called()
    assert "QUOTA_EXHAUSTED" in capsys.readouterr().err


@pytest.fixture
def host_publish():
    with (
        patch("sandbox_executor.cli.commands.plan.prepare_worktree", return_value="/wt") as prepare,
        patch("sandbox_executor.cli.commands.plan.push_checked_out_branch", return_value="I-1/P-2/_") as push,
    ):
        yield prepare, push


@pytest.mark.usefixtures("host_publish")
@pytest.mark.parametrize("bypass", ["flag", "env"])
def test_skip_preflight_bypasses_probe(probe_env, monkeypatch, bypass):
    monkeypatch.setenv("HOLON_AGENT", "antigravity-agent")
    monkeypatch.setenv("HOLON_MODEL", "gemini-3.8-flash-medium")
    argv = ["holon", "plan", "I-1/_"]
    if bypass == "flag":
        argv.append("--skip-preflight")
    else:
        monkeypatch.setenv("HOLON_SKIP_PREFLIGHT", "1")
    with (
        patch("sandbox_executor.cli.preflight.run_preflight_probe") as probe,
        patch("sandbox_executor.launcher.containers.run_docker_container", return_value=0) as docker,
    ):
        assert _run_main(argv) == 0
    probe.assert_not_called()
    docker.assert_called_once()


@pytest.fixture
def cli_logging():
    package_logger = logging.getLogger(PACKAGE_LOGGER_NAME)
    saved_level, saved_handlers = package_logger.level, list(package_logger.handlers)
    package_logger.handlers = [h for h in saved_handlers if not isinstance(h, _CurrentStderrHandler)]
    package_logger.setLevel(logging.NOTSET)
    yield package_logger
    package_logger.handlers = saved_handlers
    package_logger.setLevel(saved_level)


@pytest.mark.usefixtures("host_publish")
def test_cli_prints_harness_and_skipped_preflight_info_on_stderr(probe_env, monkeypatch, capsys, cli_logging):
    monkeypatch.setenv("PI_CODING_AGENT", "1")
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("HOLON_MODEL", "claude-opus-5-5")
    with (
        patch("sandbox_executor.cli.preflight.run_preflight_probe") as probe,
        patch("sandbox_executor.launcher.containers.run_docker_container", return_value=0),
    ):
        assert _run_main(["holon", "plan", "I-1/_", "--skip-preflight"]) == 0
    probe.assert_not_called()
    captured = capsys.readouterr()
    assert "Several agent harnesses detected; using pi from PI_CODING_AGENT and ignoring" in captured.err
    assert "CLAUDECODE (claude)" in captured.err
    assert "Pre-flight probe skipped" in captured.err
    assert captured.err.count("Agent runner resolved to pi-agent") == 1
    assert "Pre-flight" not in captured.out


@pytest.mark.parametrize("as_json", [False, True])
def test_doctor_reports_each_decision_once(probe_env, monkeypatch, capsys, cli_logging, as_json):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("HOLON_MODEL", "claude-opus-5-5")
    argv = ["holon", "doctor", "--json"] if as_json else ["holon", "doctor"]
    with patch("sandbox_executor.cli.doctor.run_preflight_probe", return_value=_result(PreflightStatus.OK)):
        assert _run_main(argv) == 0
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    expected = 0 if as_json else 1
    assert combined.count("Agent runner resolved to claude-agent") == expected
    assert combined.count("Model resolved to claude-opus-5-5") == expected
    if as_json:
        assert json.loads(captured.out)["agent"]["value"] == "claude-agent"


def test_configure_cli_logging_is_idempotent_and_scoped(cli_logging):
    configure_cli_logging()
    configure_cli_logging()
    assert sum(isinstance(h, _CurrentStderrHandler) for h in cli_logging.handlers) == 1
    assert cli_logging.level == logging.INFO
    assert not any(isinstance(h, _CurrentStderrHandler) for h in logging.getLogger().handlers)


def test_plan_uses_harness_runner_and_explicit_model(probe_env, monkeypatch, host_publish):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("HOLON_MODEL", "claude-opus-5-5")
    with (
        patch("sandbox_executor.cli.preflight.run_preflight_probe", return_value=_result(PreflightStatus.OK)),
        patch("sandbox_executor.launcher.containers.run_docker_container", return_value=0) as docker,
    ):
        assert _run_main(["holon", "plan", "I-1/_"]) == 0
    docker.assert_called_once_with(
        "planner",
        "holon/agent-claude",
        ["I-1/_", "claude-agent", "claude-opus-5-5"],
        agent_id="claude",
        token_reduce=False,
        target_worktree="/wt",
    )
    prepare, push = host_publish
    prepare.assert_called_once()
    push.assert_called_once_with("/wt")


def test_plan_exits_with_error_without_model(probe_env, monkeypatch, capsys):
    monkeypatch.setenv("HOLON_AGENT", "antigravity-agent")
    with patch("sandbox_executor.launcher.containers.run_docker_container") as docker:
        assert _run_main(["holon", "plan", "I-1/_", "--skip-preflight"]) == 1
    docker.assert_not_called()
    assert "mandatory" in capsys.readouterr().err


def test_execute_with_unmapped_env_runner_fails_before_docker(probe_env, monkeypatch, capsys):
    monkeypatch.setenv("HOLON_AGENT", "foo-agent")
    with patch("sandbox_executor.launcher.containers.run_docker_container") as docker:
        assert _run_main(["holon", "execute", "I-1/P-2/_"]) == 1
    docker.assert_not_called()
    assert "Supported runners" in capsys.readouterr().err


def test_run_docker_container_disables_nested_preflight(probe_env):
    with (
        patch("shutil.which", return_value="/usr/bin/docker"),
        patch("sandbox_executor.cli.git_flow.sandbox_worktree_mounts", return_value=[]),
        patch("sandbox_executor.launcher.mounts.find_github_token", return_value=None),
        patch("subprocess.run", side_effect=_record_probe(seen := {})) as run,
    ):
        from sandbox_executor.cli import run_docker_container

        assert run_docker_container("planner", "holon/agent-antigravity", [], agent_id="antigravity") == 0
    assert "HOLON_SKIP_PREFLIGHT=1" in seen["lines"]
    assert not any(item.startswith("HOLON_") for item in run.call_args[0][0])


@pytest.mark.usefixtures("feature_worktree_cwd")
def test_bare_review_loop_still_runs_in_a_container(probe_env, monkeypatch):
    monkeypatch.setenv("HOLON_AGENT", "antigravity-agent")
    monkeypatch.setenv("HOLON_MODEL", "gemini-3.8-flash-medium")
    with (
        patch("sandbox_executor.cli.detect_holon_coherence", return_value=False),
        patch("sandbox_executor.cli.run_docker_container", return_value=0) as docker,
        patch("sandbox_executor.flow.run_review_loop_cli") as local,
        patch("sandbox_executor.git_flow.resolve_review_worktree", side_effect=lambda path, *_: path),
    ):
        assert _run_main(["holon", "review-loop", "I-1/P-2/E-3/_"]) == 0
    local.assert_not_called()
    role, image, container_args = docker.call_args[0]
    assert (role, image) == ("review-loop", "holon/agent-antigravity")
    assert container_args[:3] == ["I-1/P-2/E-3/_", "antigravity-agent", "gemini-3.8-flash-medium"]


@pytest.mark.usefixtures("feature_worktree_cwd")
def test_local_review_loop_records_resolved_runner(probe_env, monkeypatch):
    monkeypatch.setenv("HOLON_AGENT", "pi-agent")
    monkeypatch.setenv("HOLON_MODEL", "claude-opus-5-5")
    with (
        patch("sandbox_executor.cli.detect_holon_coherence", return_value=False),
        patch("sandbox_executor.flow.run_review_loop_cli", return_value=0) as local,
    ):
        assert _run_main(["holon", "review-loop", "I-1/P-2/E-3/_", "--local"]) == 0
    args = local.call_args[0][0]
    assert (args.agent, args.model) == ("pi-agent", "claude-opus-5-5")


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


@pytest.fixture
def flow_repo(probe_env):
    repo = probe_env / "repo"
    ledger_dir = repo / "holon-knowledge" / "ledger"
    ledger_dir.mkdir(parents=True)
    for name in ("intents", "plans", "executions"):
        (ledger_dir / f"{name}.jsonl").write_text(json.dumps({"seed": name}) + "\n", encoding="utf-8")
    intent_file = repo / "intent.json"
    intent_file.write_text(json.dumps({"slug": "preflight-abort", "description": "d", "goal": "g"}), encoding="utf-8")
    _git(repo.parent, "init", "-q", str(repo))
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "add", ".")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "seed")
    return repo, intent_file


def test_quota_exhausted_probe_aborts_flow_before_stage_one(flow_repo, monkeypatch, capsys):
    repo, intent_file = flow_repo
    monkeypatch.setenv("HOLON_AGENT", "antigravity-agent")
    monkeypatch.setenv("HOLON_MODEL", "gemini-3.8-flash-medium")
    ledger_dir = repo / "holon-knowledge" / "ledger"
    before = {p.name: p.read_bytes() for p in ledger_dir.iterdir()}
    refs_before = _git(repo, "for-each-ref")

    with (
        patch(
            "sandbox_executor.cli.preflight.run_preflight_probe", return_value=_result(PreflightStatus.QUOTA_EXHAUSTED)
        ) as probe,
        patch("sandbox_executor.flow.pipeline.run_intent_stage") as intent_stage,
        patch("sandbox_executor.cli.run_flow_pipeline") as pipeline,
        patch("sandbox_executor.launcher.coherence.resolve_flow_proxy_choice", return_value=_NO_PROXY),
        patch_lookup_sites(
            "sandbox_executor.flow.git_refs.run_git",
            "sandbox_executor.flow.github.pr.run_git",
            "sandbox_executor.flow.stage_conflicts.run_git",
            "sandbox_executor.flow.stages.calibrate.run_git",
            "sandbox_executor.flow.calibrate_sync.run_git",
            "sandbox_executor.flow.stages.review.run_git",
        ) as flow_git,
    ):
        code = _run_main(["holon", "flow", str(intent_file), "--target-worktree", str(repo)])

    assert code == 1
    probe.assert_called_once()
    intent_stage.assert_not_called()
    pipeline.assert_not_called()
    flow_git.assert_not_called()
    assert _git(repo, "branch", "--list", "I-*").strip() == ""
    assert _git(repo, "for-each-ref") == refs_before
    assert {p.name: p.read_bytes() for p in ledger_dir.iterdir()} == before
    assert not os.path.exists(get_default_checkpoint_path(str(repo), "preflight-abort"))
    assert not (repo / ".holon").exists()
    assert "Aborting before any branch" in capsys.readouterr().err


def test_dry_run_flow_skips_probe(flow_repo, monkeypatch):
    repo, intent_file = flow_repo
    monkeypatch.setenv("HOLON_AGENT", "antigravity-agent")
    monkeypatch.setenv("HOLON_MODEL", "gemini-3.8-flash-medium")
    with (
        patch("sandbox_executor.cli.preflight.run_preflight_probe") as probe,
        patch("sandbox_executor.cli.run_flow_pipeline", return_value={}) as pipeline,
        patch("sandbox_executor.launcher.coherence.resolve_flow_proxy_choice", return_value=_NO_PROXY),
    ):
        assert _run_main(["holon", "flow", str(intent_file), "--target-worktree", str(repo), "--dry-run"]) == 0
    probe.assert_not_called()
    ctx = pipeline.call_args[1]["context"]
    assert (ctx.agent, ctx.model) == ("antigravity-agent", "gemini-3.8-flash-medium")


def test_flow_explicit_runner_provenance_is_unchanged(flow_repo):
    repo, intent_file = flow_repo
    with (
        patch("sandbox_executor.cli.preflight.run_preflight_probe", return_value=_result(PreflightStatus.OK)) as probe,
        patch("sandbox_executor.cli.run_flow_pipeline", return_value={}) as pipeline,
        patch("sandbox_executor.launcher.coherence.resolve_flow_proxy_choice", return_value=_NO_PROXY),
    ):
        argv = ["holon", "flow", str(intent_file), "--target-worktree", str(repo)]
        assert _run_main([*argv, "--agent", "antigravity-agent", "--model", "gemini-3.8-flash-medium"]) == 0
    assert probe.call_args[0][:2] == ("antigravity-agent", "gemini-3.8-flash-medium")
    ctx = pipeline.call_args[1]["context"]
    assert (ctx.agent, ctx.model) == ("antigravity-agent", "gemini-3.8-flash-medium")


def _write_checkpoint(repo, stage: str) -> str:
    from sandbox_executor.flow import FlowCheckpoint, FlowContext, FlowStage

    ctx = FlowContext(
        target_worktree=str(repo),
        intent_data={"slug": "resume"},
        agent="antigravity-agent",
        model="gemini-3.8-flash-medium",
    )
    path = repo / "resume_checkpoint.json"
    checkpoint = FlowCheckpoint(intent_slug="resume", current_stage=FlowStage(stage), context=ctx)
    path.write_text(json.dumps(checkpoint.to_dict()), encoding="utf-8")
    return str(path)


_CHECKPOINT_SOURCE = "(source: checkpoint, recorded in "


@pytest.mark.parametrize(
    ("extra", "expected", "agent_source", "model_source"),
    [
        (
            ["--agent", "claude-agent", "--model", "claude-opus-5-5"],
            ("claude-agent", "claude-opus-5-5"),
            "(source: flag, --agent)",
            "(source: flag, --model)",
        ),
        (
            ["--agent", "claude-agent", "--model", "m-x"],
            ("claude-agent", "m-x"),
            "(source: flag, --agent)",
            "(source: flag, --model)",
        ),
        (
            ["--agent", "antigravity"],
            ("antigravity-agent", "gemini-3.8-flash-medium"),
            "(source: flag, --agent)",
            _CHECKPOINT_SOURCE,
        ),
        ([], ("antigravity-agent", "gemini-3.8-flash-medium"), _CHECKPOINT_SOURCE, _CHECKPOINT_SOURCE),
    ],
)
def test_resume_with_new_runner_resolves_its_default_model(  # noqa: PLR0913
    flow_repo, monkeypatch, capsys, cli_logging, extra, expected, agent_source, model_source
):
    repo, _ = flow_repo
    monkeypatch.delenv("HOLON_MODEL", raising=False)
    checkpoint = _write_checkpoint(repo, "plan")
    with (
        patch("sandbox_executor.cli.preflight.run_preflight_probe", return_value=_result(PreflightStatus.OK)) as probe,
        patch("sandbox_executor.cli.run_flow_pipeline", return_value={}) as pipeline,
        patch("sandbox_executor.launcher.coherence.resolve_flow_proxy_choice", return_value=_NO_PROXY),
    ):
        assert _run_main(["holon", "flow", "--checkpoint", checkpoint, "--target-worktree", str(repo), *extra]) == 0
    assert probe.call_args[0][:2] == expected
    ctx = pipeline.call_args[1]["context"]
    assert (ctx.agent, ctx.model) == expected
    err = capsys.readouterr().err
    agent_lines = [line for line in err.splitlines() if line.startswith("Agent runner resolved to ")]
    model_lines = [line for line in err.splitlines() if line.startswith("Model resolved to ")]
    assert agent_lines == [line for line in agent_lines if f"to {expected[0]} {agent_source}" in line]
    assert model_lines == [line for line in model_lines if f"to {expected[1]} {model_source}" in line]
    assert (len(agent_lines), len(model_lines)) == (1, 1)
    assert "checkpoint or flag" not in err


@pytest.mark.parametrize(
    ("stage", "probed"), [("plan", True), ("execute", True), ("review", True), ("calibrate", False)]
)
def test_resume_probes_only_when_an_agent_stage_remains(flow_repo, stage, probed):
    repo, _ = flow_repo
    checkpoint = _write_checkpoint(repo, stage)
    with (
        patch(
            "sandbox_executor.cli.preflight.run_preflight_probe", return_value=_result(PreflightStatus.QUOTA_EXHAUSTED)
        ) as probe,
        patch("sandbox_executor.cli.run_flow_pipeline", return_value={}) as pipeline,
        patch("sandbox_executor.launcher.coherence.resolve_flow_proxy_choice", return_value=_NO_PROXY),
    ):
        code = _run_main(["holon", "flow", "--checkpoint", checkpoint, "--target-worktree", str(repo)])
    assert probe.called is probed
    assert code == (1 if probed else 0)
    assert pipeline.called is not probed


def test_checkpoint_without_attribution_resumes_with_legacy_default():
    from sandbox_executor.flow import FlowContext

    ctx = FlowContext.from_dict({"repo_dir": ".", "token_reduce": False})
    assert (ctx.agent, ctx.model) == ("antigravity-agent", "gemini-3.8-flash-medium")


def test_module_constants():
    assert preflight.SKIP_ENV_VAR == "HOLON_SKIP_PREFLIGHT"
    assert preflight.TIMEOUT_ENV_VAR == "HOLON_PREFLIGHT_TIMEOUT"


def test_probe_discovers_the_keychain_and_drops_a_stale_holon_agent_key(
    probe_env, monkeypatch, isolated_env_file_dir, fake_keychain
):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("HOLON_AGENT_KEY", make_probe("stale"))
    value = "sk-ant-" + "oat" + make_probe("k")
    fake_keychain.entry = value
    seen = {}

    assert run_preflight_probe("claude-agent", "claude-opus-5-5", runner_fn=_record_probe(seen)).ok

    assert f"CLAUDE_CODE_OAUTH_TOKEN={value}" in seen["lines"]
    assert not any(line.startswith(("HOLON_AGENT_KEY=", "ANTHROPIC_API_KEY=")) for line in seen["lines"])
    assert value not in " ".join(seen["cmd"])


def test_probe_remaps_a_mis_named_explicit_token_and_drops_the_wrong_variable(
    probe_env, monkeypatch, isolated_env_file_dir
):
    value = "sk-ant-" + "oat" + make_probe("mis")
    monkeypatch.setenv("ANTHROPIC_API_KEY", value)
    seen = {}

    assert run_preflight_probe("claude-agent", "claude-opus-5-5", runner_fn=_record_probe(seen)).ok

    assert f"CLAUDE_CODE_OAUTH_TOKEN={value}" in seen["lines"]
    assert not any(line.startswith("ANTHROPIC_API_KEY=") for line in seen["lines"])


APP_ROOT = pathlib.Path(__file__).resolve().parents[1]
IMAGE_BUILD_TARGETS = (
    "holon-base",
    "agent-claude",
    "agent-opencode",
    "agent-pi",
    "agent-codex",
    "agent-antigravity",
    "holon-orchestrator",
)
_REAL_RUN = subprocess.run
_OLD_SHA = "a" * 40
_NEW_SHA = "b" * 40


def _dockerfile_stages() -> dict[str, str]:
    text = (APP_ROOT / "Dockerfile").read_text(encoding="utf-8")
    parts = re.split(r"^FROM \S+ AS (\S+)$", text, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


@pytest.mark.parametrize("stage_name", IMAGE_BUILD_TARGETS)
def test_every_image_stage_stamps_the_source_commit_label(stage_name):
    stage = _dockerfile_stages()[stage_name]
    assert re.search(r"^ARG SOURCE_COMMIT=unknown$", stage, flags=re.MULTILINE)
    label = re.search(r'^LABEL org\.holon\.source-commit="\$\{SOURCE_COMMIT\}"$', stage, flags=re.MULTILINE)
    assert label, f"{stage_name} must label the image with SOURCE_COMMIT"
    assert not re.search(r"^RUN ", stage[label.end() :], flags=re.MULTILINE), "no RUN may depend on the commit"


def test_bake_passes_the_source_commit_as_arg_and_label_to_every_target():
    bake = (APP_ROOT / "docker-bake.hcl").read_text(encoding="utf-8")
    assert re.search(r'variable "SOURCE_COMMIT" \{\s*default = "unknown"\s*\}', bake)
    common = re.search(r'target "common" \{(.*?)\n\}', bake, flags=re.DOTALL)
    assert common
    assert re.search(r"args = \{\s*SOURCE_COMMIT = SOURCE_COMMIT\s*\}", common.group(1))
    assert re.search(r'labels = \{\s*"org\.holon\.source-commit" = SOURCE_COMMIT\s*\}', common.group(1))
    targets = re.findall(r'^target "([^"]+)"', bake, flags=re.MULTILINE)
    assert len(targets) - 1 == bake.count('inherits = ["common"]') == len(IMAGE_BUILD_TARGETS)


def _repo_head_or_unknown() -> str:
    completed = _REAL_RUN(
        ["git", "-C", str(APP_ROOT.parents[1]), "rev-parse", "--verify", "--quiet", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    return completed.stdout.strip() if completed.returncode == 0 else "unknown"


def _fake_docker_bin(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    capture = tmp_path / "docker-capture.txt"
    fake = bin_dir / "docker"
    fake.write_text(
        f'#!/usr/bin/env bash\nprintf "SOURCE_COMMIT=%s\\n%s\\n" "$SOURCE_COMMIT" "$*" >> "{capture}"\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)
    return bin_dir, capture


@pytest.mark.parametrize("preset", [None, "c" * 40])
def test_build_all_images_hands_the_source_commit_to_bake(tmp_path, preset):
    bin_dir, capture = _fake_docker_bin(tmp_path)
    env = {key: value for key, value in os.environ.items() if key != "SOURCE_COMMIT"}
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    if preset:
        env["SOURCE_COMMIT"] = preset

    completed = _REAL_RUN(
        ["bash", str(APP_ROOT / "build_all_images.sh")], env=env, capture_output=True, text=True, check=False
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    commit_line, args_line = capture.read_text(encoding="utf-8").splitlines()
    expected = preset or _repo_head_or_unknown()
    assert commit_line == f"SOURCE_COMMIT={expected}"
    assert args_line.startswith("buildx bake")
    assert str(APP_ROOT / "docker-bake.hcl") in args_line
    assert f"org.holon.source-commit={expected}" in completed.stdout


def test_resolve_source_commit_falls_back_to_unknown_outside_git(tmp_path):
    outside = tmp_path / "not-a-repo"
    outside.mkdir()
    script = APP_ROOT / "build_all_images.sh"
    env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(tmp_path), "OUTSIDE": str(outside), "SCRIPT": str(script)}
    completed = _REAL_RUN(
        ["bash", "-c", 'source "$SCRIPT"; REPO_ROOT="$OUTSIDE"; resolve_source_commit'],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout == "unknown\n"


def _inspect_reply(stdout: str, returncode: int = 0):
    def run(cmd, **_kwargs):
        run.calls.append(cmd)
        return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr="")

    run.calls = []
    return run


def _raising(exc: BaseException):
    def run(cmd, **_kwargs):
        raise exc

    return run


def test_read_image_source_commit_reads_the_label_back():
    run = _inspect_reply(json.dumps({preflight_image_commit.IMAGE_SOURCE_COMMIT_LABEL: _NEW_SHA}))
    assert preflight_image_commit.read_image_source_commit("holon/agent-claude", run) == _NEW_SHA
    assert run.calls == [["docker", "image", "inspect", "--format", "{{json .Config.Labels}}", "holon/agent-claude"]]


@pytest.mark.parametrize(
    "run",
    [
        _inspect_reply(json.dumps({"org.holon.source-commit": "unknown"})),
        _inspect_reply("null"),
        _inspect_reply(json.dumps({"other": _NEW_SHA})),
        _inspect_reply(json.dumps({"org.holon.source-commit": _NEW_SHA}), returncode=1),
        _inspect_reply("{not json"),
        _raising(OSError("docker missing")),
        _raising(subprocess.TimeoutExpired(["docker"], 10)),
    ],
    ids=["unknown-label", "no-labels", "missing-key", "nonzero-exit", "invalid-json", "os-error", "timeout"],
)
def test_read_image_source_commit_is_none_when_unreadable(run):
    assert preflight_image_commit.read_image_source_commit("holon/agent-claude", run) is None


def _git(repo: pathlib.Path, *args: str) -> str:
    identity = ["-c", "user.email=test@example.invalid", "-c", "user.name=Test"]
    completed = _REAL_RUN(["git", *identity, "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return completed.stdout.strip()


def _commit_all(repo: pathlib.Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _git_repo_with_image_inputs(tmp_path: pathlib.Path) -> tuple[pathlib.Path, str]:
    repo = tmp_path / "engine"
    (repo / "src").mkdir(parents=True)
    (repo / "entrypoint").mkdir()
    (repo / "src" / "x.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "entrypoint" / "e.sh").write_text("echo e\n", encoding="utf-8")
    (repo / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    (repo / "README.md").write_text("engine\n", encoding="utf-8")
    _git(repo, "init", "-q")
    return repo, _commit_all(repo, "image inputs")


def test_host_source_commit_reads_a_real_git_head(tmp_path):
    repo, commit = _git_repo_with_image_inputs(tmp_path)
    assert preflight_image_commit.host_source_commit(subprocess.run, repo) == commit
    assert preflight_image_commit.host_source_commit(subprocess.run, tmp_path / "missing") is None


def test_build_inputs_changed_since_detects_a_src_edit(tmp_path):
    repo, commit = _git_repo_with_image_inputs(tmp_path)
    changed_since = preflight_image_commit.build_inputs_changed_since
    assert changed_since(subprocess.run, repo, commit) is False

    (repo / "src" / "x.py").write_text("x = 2\n", encoding="utf-8")
    assert changed_since(subprocess.run, repo, commit) is True

    _git(repo, "checkout", "--", "src/x.py")
    (repo / "src" / "new_module.py").write_text("y = 1\n", encoding="utf-8")
    assert changed_since(subprocess.run, repo, commit) is True

    (repo / "src" / "new_module.py").unlink()
    (repo / "README.md").write_text("engine docs\n", encoding="utf-8")
    _commit_all(repo, "docs only")
    assert changed_since(subprocess.run, repo, commit) is False
    assert changed_since(subprocess.run, repo, "f" * 40) is True


def _docker_labels_then_real_git(image_commit: str):
    def run(cmd, **kwargs):
        if cmd[0] == "docker":
            labels = {preflight_image_commit.IMAGE_SOURCE_COMMIT_LABEL: image_commit}
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(labels), stderr="")
        return _REAL_RUN(cmd, **kwargs)

    return run


def test_check_image_source_commit_matches_an_image_built_at_head(tmp_path):
    repo, commit = _git_repo_with_image_inputs(tmp_path)
    check = preflight_image_commit.check_image_source_commit(
        "holon/agent-claude", _docker_labels_then_real_git(commit), repo
    )
    assert check is not None
    assert not check.stale
    assert (check.image_commit, check.host_commit) == (commit, commit)
    assert check.describe().endswith("match")


def test_check_image_source_commit_accepts_an_older_image_with_unchanged_inputs(tmp_path, caplog):
    repo, image_commit = _git_repo_with_image_inputs(tmp_path)
    (repo / "README.md").write_text("ledger bookkeeping\n", encoding="utf-8")
    host_commit = _commit_all(repo, "bookkeeping")

    with caplog.at_level(logging.INFO, logger=preflight_image_commit.__name__):
        check = preflight_image_commit.check_image_source_commit(
            "holon/agent-claude", _docker_labels_then_real_git(image_commit), repo
        )

    assert check is not None
    assert not check.stale
    assert image_commit in caplog.text and host_commit in caplog.text


def test_check_image_source_commit_flags_an_image_whose_src_changed_since(tmp_path):
    repo, image_commit = _git_repo_with_image_inputs(tmp_path)
    (repo / "src" / "x.py").write_text("x = 3\n", encoding="utf-8")
    host_commit = _commit_all(repo, "engine fix")

    check = preflight_image_commit.check_image_source_commit(
        "holon/agent-claude", _docker_labels_then_real_git(image_commit), repo
    )

    assert check is not None
    assert check.stale
    assert image_commit in check.describe() and host_commit in check.describe()
    assert "differ" in check.describe()


def test_check_image_source_commit_blocks_an_image_commit_missing_from_host_history(tmp_path):
    repo, host_commit = _git_repo_with_image_inputs(tmp_path)

    check = preflight_image_commit.check_image_source_commit(
        "holon/agent-claude", _docker_labels_then_real_git(_OLD_SHA), repo
    )

    assert check is not None
    assert check.stale
    assert not check.image_commit_found
    assert _OLD_SHA in check.describe() and host_commit in check.describe()
    assert "not in the host checkout's history" in check.describe()
    assert "differ" not in check.describe()


def test_check_image_source_commit_skips_an_unknown_label(tmp_path, caplog):
    repo, _commit = _git_repo_with_image_inputs(tmp_path)
    with caplog.at_level(logging.WARNING, logger=preflight_image_commit.__name__):
        check = preflight_image_commit.check_image_source_commit(
            "holon/agent-claude", _docker_labels_then_real_git("unknown"), repo
        )
    assert check is None
    assert "holon/agent-claude" in caplog.text


def test_check_image_source_commit_skips_an_engine_outside_git(tmp_path):
    outside = tmp_path / "installed"
    outside.mkdir()
    run = _docker_labels_then_real_git(_OLD_SHA)
    with patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": str(tmp_path)}):
        assert preflight_image_commit.check_image_source_commit("holon/agent-claude", run, outside) is None


_STALE_CHECK = preflight_image_commit.ImageCommitCheck(
    image="holon/agent-claude", image_commit=_OLD_SHA, host_commit=_NEW_SHA, build_inputs_changed=True
)
_CHECK_PATCH = "sandbox_executor.preflight_image_commit.check_image_source_commit"


def _fail_if_called(*_args, **_kwargs):
    pytest.fail("the runner container must not start for a stale image")


def test_probe_refuses_a_stale_image_before_running_the_runner(probe_env):
    with (
        patch("sandbox_executor.preflight.shutil.which", return_value="/usr/bin/docker"),
        patch(_CHECK_PATCH, return_value=_STALE_CHECK),
        patch("sandbox_executor.preflight.subprocess.run", side_effect=_fail_if_called),
    ):
        result = run_preflight_probe("claude-agent", "claude-opus-5-5")

    assert not result.ok
    assert _OLD_SHA in result.output_excerpt and _NEW_SHA in result.output_excerpt
    assert "--skip-preflight" in result.hint
    assert preflight_outage.connectivity_reason(result) is None
    assert not preflight.matching_statuses(result.output_excerpt + result.hint)


def test_flow_preflight_gate_aborts_and_reports_a_stale_image(probe_env, capsys):
    run = MagicMock(side_effect=_fail_if_called)
    with (
        patch("sandbox_executor.preflight.shutil.which", return_value="/usr/bin/docker"),
        patch(_CHECK_PATCH, return_value=_STALE_CHECK),
        patch("sandbox_executor.preflight.subprocess.run", run),
    ):
        result = preflight_gate("claude-agent", "claude-opus-5-5", sleep=lambda _seconds: None)

    assert result is not None and not result.ok
    stderr = capsys.readouterr().err
    assert _OLD_SHA in stderr and _NEW_SHA in stderr
    assert "Aborting before any branch" in stderr
    run.assert_not_called()


@pytest.mark.parametrize("override", ["flag", "env"])
def test_skip_preflight_is_the_explicit_override_for_a_stale_image(probe_env, monkeypatch, override):
    if override == "env":
        monkeypatch.setenv("HOLON_SKIP_PREFLIGHT", "1")
    with patch(_CHECK_PATCH, return_value=_STALE_CHECK) as check:
        assert preflight_gate("claude-agent", "claude-opus-5-5", skip=override == "flag") is None
    check.assert_not_called()


@pytest.mark.parametrize(
    "check",
    [
        preflight_image_commit.ImageCommitCheck(
            image="holon/agent-claude", image_commit=_OLD_SHA, host_commit=_NEW_SHA, build_inputs_changed=False
        ),
        None,
    ],
    ids=["matching-inputs", "unverifiable"],
)
def test_probe_with_matching_or_unverifiable_image_runs_the_runner(probe_env, isolated_env_file_dir, check):
    run = MagicMock(side_effect=lambda cmd, **_kwargs: subprocess.CompletedProcess(cmd, 0, stdout="OK", stderr=""))
    with (
        patch("sandbox_executor.preflight.shutil.which", return_value="/usr/bin/docker"),
        patch(_CHECK_PATCH, return_value=check),
        patch("sandbox_executor.preflight.subprocess.run", run),
    ):
        result = run_preflight_probe("claude-agent", "claude-opus-5-5")

    assert result.ok
    assert run.call_args.args[0][:2] == ["docker", "run"]
