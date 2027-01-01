import json
import logging
import os
import subprocess
import sys

import pytest
from sandbox_executor import claude_keychain, doctor_setup, preflight, preflight_image_commit
from sandbox_executor.cli import PACKAGE_LOGGER_NAME, _CurrentStderrHandler, configure_cli_logging, main
from sandbox_executor.exit_errors import MissingAntigravitySessionError
from sandbox_executor.preflight import (
    PreflightResult,
    PreflightStatus,
    resolve_timeout,
    run_preflight_probe,
)
from sandbox_executor.preflight_output import classify_probe_output
from sandbox_executor.preflight_probe_cmd import PROBE_PROMPT
from sandbox_executor.preflight_secret_args import reference_secret_args

from tests.flow.sleep_patch import time_with_sleep
from tests.leak_assertions import CREDENTIAL_FREE_URLS, assert_no_leak, make_probe, make_url_probe, url_userinfo_cases
from tests.test_provider_limits import (
    DAILY_LIMIT,
    FABLE_LIMIT,
    MONTHLY_SPEND_LIMIT,
    ORG_SPEND_LIMIT,
    SESSION_LIMIT,
    UNRELATED_PROBE_ERROR,
    WEEKLY_LIMIT,
)

_CLI_PROBE = "sandbox_executor.cli.preflight.run_preflight_probe"


class _CallRecorder:
    def __init__(self, return_value=None, side_effect=None):
        self.return_value = return_value
        self.side_effect = side_effect
        self.calls: list[tuple[tuple, dict]] = []

    @property
    def called(self) -> bool:
        return bool(self.calls)

    @property
    def call_count(self) -> int:
        return len(self.calls)

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if isinstance(self.side_effect, BaseException):
            raise self.side_effect
        if callable(self.side_effect):
            return self.side_effect(*args, **kwargs)
        return self.return_value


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
    exit_code = 0 if status is PreflightStatus.OK else 1
    return PreflightResult(status, agent, "m", "holon/agent-antigravity", exit_code, output_excerpt="", hint="")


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
        (1, FABLE_LIMIT, PreflightStatus.QUOTA_EXHAUSTED),
        (1, SESSION_LIMIT, PreflightStatus.QUOTA_EXHAUSTED),
        (1, DAILY_LIMIT, PreflightStatus.QUOTA_EXHAUSTED),
        (1, WEEKLY_LIMIT, PreflightStatus.QUOTA_EXHAUSTED),
        (1, MONTHLY_SPEND_LIMIT, PreflightStatus.QUOTA_EXHAUSTED),
        (1, ORG_SPEND_LIMIT, PreflightStatus.QUOTA_EXHAUSTED),
        (None, f"starting the runner\n{SESSION_LIMIT}\n", PreflightStatus.QUOTA_EXHAUSTED),
        # why: a probe that answered is never a quota answer, whatever limit sentence its output quotes
        (0, f"OK\n{SESSION_LIMIT}", PreflightStatus.OK),
        (0, f"OK\nthe log said: {FABLE_LIMIT}", PreflightStatus.OK),
        (0, f"I would quote it as: {SESSION_LIMIT}", PreflightStatus.OK),
        # why: quoted limit sentences above an unrelated final error line never classify as quota exhaustion
        (1, f"{SESSION_LIMIT}\n{UNRELATED_PROBE_ERROR}", PreflightStatus.UNKNOWN),
        (1, f"the log said: {FABLE_LIMIT}\n{UNRELATED_PROBE_ERROR}\n", PreflightStatus.UNKNOWN),
        (1, f"status code: 429\n{UNRELATED_PROBE_ERROR}", PreflightStatus.UNKNOWN),
        (1, f"Error: 429 Too Many Requests\n{UNRELATED_PROBE_ERROR}\n", PreflightStatus.UNKNOWN),
        (None, f"{ORG_SPEND_LIMIT}\n{UNRELATED_PROBE_ERROR}", PreflightStatus.UNKNOWN),
        (0, f"rate limit exceeded\n{UNRELATED_PROBE_ERROR}", PreflightStatus.OK),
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

    runner_fn = _CallRecorder(side_effect=run)
    res = run_preflight_probe("antigravity-agent", "gemini-3.8-flash-medium", timeout=7, runner_fn=runner_fn)
    assert res.status is PreflightStatus.QUOTA_EXHAUSTED
    assert "sk-test-very-secret-value" not in res.output_excerpt
    assert "sk-test-very-secret-value" not in res.format_report()
    assert "sk-test-very-secret-value" not in json.dumps(res.to_dict())
    cmd = runner_fn.calls[0][0][0]
    assert cmd[:2] == ["docker", "run"] and "--rm" in cmd
    assert "sk-test-very-secret-value" not in " ".join(cmd)
    assert runner_fn.calls[0][1]["timeout"] == 7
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


@pytest.mark.usefixtures("probe_env", "isolated_env_file_dir")
@pytest.mark.parametrize(
    ("form", "separators"), [pytest.param(form, seps, id=case_id) for case_id, form, seps in url_userinfo_cases()]
)
@pytest.mark.parametrize("name", ["HOLON_PROXY_URL", "HOLON_LOCAL_BASE_URL", "HOLON_MIRROR_ENDPOINT"])
def test_probe_keeps_url_userinfo_off_the_argv_in_every_shape(monkeypatch, name, form, separators):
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
        result = run_preflight_probe("antigravity-agent", "m", timeout=1, runner_fn=runner_fn)
        assert result.status is PreflightStatus.UNKNOWN
    assert paths and not os.path.exists(paths[0])
    assert os.listdir(isolated_env_file_dir) == []


def test_probe_returns_unknown_when_the_env_file_dir_cannot_be_created(probe_env, monkeypatch):
    from sandbox_executor.launcher import env_files

    _set_probe_values(monkeypatch)
    monkeypatch.setattr(
        env_files, "env_file_dir", _CallRecorder(side_effect=PermissionError("env-file dir not creatable"))
    )
    runner_fn = _CallRecorder()
    res = run_preflight_probe("claude-agent", "claude-opus-5-5", runner_fn=runner_fn)
    assert res.status is PreflightStatus.UNKNOWN
    assert "env-file dir not creatable" in res.output_excerpt
    assert not runner_fn.called


def test_probe_rejects_a_multiline_credential_without_running(probe_env, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", make_probe("line") + "\n" + make_probe("break"))
    runner_fn = _CallRecorder()
    res = run_preflight_probe("claude-agent", "claude-opus-5-5", runner_fn=runner_fn)
    assert res.status is PreflightStatus.UNKNOWN
    assert "ANTHROPIC_API_KEY" in res.output_excerpt
    assert not runner_fn.called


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
    runner_fn = _CallRecorder(return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="OK\n", stderr=""))
    res = run_preflight_probe("claude-agent", "claude-opus-5-5", runner_fn=runner_fn)
    assert res.ok
    assert res.image == "holon/agent-claude"


def _probe_answer(stdout, stderr=""):
    runner_fn = _CallRecorder(return_value=subprocess.CompletedProcess([], 1, stdout=stdout, stderr=stderr))
    return run_preflight_probe("claude-agent", "claude-opus-5-5", runner_fn=runner_fn)


def test_a_limit_answer_keeps_only_the_text_of_the_stream_that_states_the_limit(probe_env):
    result = _probe_answer(f"starting\n{SESSION_LIMIT}\n", "warning: cleanup failed\n")

    assert result.status is PreflightStatus.QUOTA_EXHAUSTED
    assert result.output_excerpt == SESSION_LIMIT


def test_a_limit_answer_in_a_long_json_result_still_opens_with_the_limit(probe_env):
    payload = {"type": "result", "is_error": True, "result": SESSION_LIMIT, "usage": {"notes": "x" * 2000}}

    result = _probe_answer(json.dumps(payload), "warning: cleanup failed\n")

    assert result.status is PreflightStatus.QUOTA_EXHAUSTED
    assert result.output_excerpt == SESSION_LIMIT


def test_a_named_scope_on_one_stream_outranks_an_unnamed_limit_on_the_other(probe_env):
    assert _probe_answer(SESSION_LIMIT, "HTTP 429 Too Many Requests").output_excerpt == SESSION_LIMIT


def _patch_preflight_sleep(monkeypatch):
    sleeps = []
    monkeypatch.setattr(preflight, "time", time_with_sleep(sleeps.append))
    return sleeps


def test_probe_without_any_credential_reports_not_logged_in_without_calling(probe_env, monkeypatch):
    monkeypatch.setattr(preflight, "DEFAULT_RETRY_DELAY_SECONDS", 2.0)
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    sleeps = _patch_preflight_sleep(monkeypatch)
    runner_fn = _CallRecorder()
    res = run_preflight_probe("claude-agent", "claude-opus-5-5", runner_fn=runner_fn)
    assert res.status is PreflightStatus.NOT_LOGGED_IN
    for text in (res.hint, res.output_excerpt):
        assert claude_keychain.secret_store().store_command in text
        assert "claude setup-token" in text
        assert ".holon/secrets" not in text
    assert "HOLON_AGENT_KEY" not in res.hint
    index = res.hint.index
    assert index("claude setup-token") < index("CLAUDE_CODE_OAUTH_TOKEN") < index("ANTHROPIC_API_KEY")
    assert not runner_fn.called
    assert sleeps == []


def test_probe_missing_antigravity_session_fails_immediately_without_retry(probe_env, monkeypatch):
    from sandbox_executor.launcher import mounts

    monkeypatch.setattr(preflight, "DEFAULT_RETRY_DELAY_SECONDS", 2.0)
    monkeypatch.setattr(
        mounts,
        "get_agent_session_mounts",
        _CallRecorder(side_effect=MissingAntigravitySessionError("missing antigravity session")),
    )
    sleeps = _patch_preflight_sleep(monkeypatch)
    runner_fn = _CallRecorder()
    res = run_preflight_probe("antigravity-agent", "m", runner_fn=runner_fn)
    assert res.status is PreflightStatus.NOT_LOGGED_IN
    assert "missing antigravity session" in res.output_excerpt
    assert not runner_fn.called
    assert sleeps == []


def test_probe_missing_host_key_without_session_mounts_fails_immediately_without_retry(probe_env, monkeypatch):
    from sandbox_executor.launcher import mounts

    monkeypatch.setattr(preflight, "DEFAULT_RETRY_DELAY_SECONDS", 2.0)
    monkeypatch.delenv("HOLON_AGENT_KEY")
    monkeypatch.setattr(mounts, "get_agent_session_mounts", _CallRecorder(return_value=[]))
    sleeps = _patch_preflight_sleep(monkeypatch)
    runner_fn = _CallRecorder()
    res = run_preflight_probe("antigravity-agent", "m", runner_fn=runner_fn)
    assert res.status is PreflightStatus.NOT_LOGGED_IN
    assert "No HOLON_AGENT_KEY" in res.output_excerpt
    assert not runner_fn.called
    assert sleeps == []


def test_probe_without_docker(probe_env, monkeypatch):
    monkeypatch.setattr("sandbox_executor.preflight.shutil.which", lambda _: None)
    res = run_preflight_probe("antigravity-agent", "m")
    assert res.status is PreflightStatus.UNKNOWN
    assert "docker" in res.hint


def test_probe_skipped_in_pi_host_local_mode(probe_env, monkeypatch):
    old_sha = "a" * 40
    stale_check = preflight_image_commit.ImageCommitCheck(
        "holon/agent-claude", old_sha, "b" * 40, build_inputs_changed=True
    )
    monkeypatch.setattr("sandbox_executor.preflight.local_llm.local_llm_requested", lambda *_, **__: True)
    res = run_preflight_probe("pi-agent", "m", runner_fn=_CallRecorder())
    monkeypatch.setattr("sandbox_executor.preflight.shutil.which", lambda _: "/usr/bin/docker")
    monkeypatch.setattr(
        "sandbox_executor.preflight_image_commit.check_image_source_commit", lambda *_, **__: stale_check
    )
    monkeypatch.setattr("sandbox_executor.preflight.subprocess.run", _CallRecorder())
    stale = run_preflight_probe("pi-agent", "m")
    assert res.ok and res.skipped
    assert not stale.ok and old_sha in stale.output_excerpt and "--skip-preflight" in stale.hint


def _run_main(monkeypatch, argv: list[str]) -> int:
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as exc_info:
        main()
    return exc_info.value.code


@pytest.mark.parametrize(("status", "code"), [(PreflightStatus.OK, 0), (PreflightStatus.EXPIRED_KEY, 1)])
def test_doctor_exit_codes_and_json(probe_env, monkeypatch, capsys, status, code):
    probe = _CallRecorder(return_value=_result(status))
    monkeypatch.setattr("sandbox_executor.cli.doctor.run_preflight_probe", probe)
    monkeypatch.setattr(
        doctor_setup,
        "collect_setup_report",
        lambda *_a, **_kw: doctor_setup.SetupReport(
            items=(doctor_setup.SetupItem("docker", "ready", True, "docker and buildx ready", ""),)
        ),
    )
    argv = ["--agent", "antigravity-agent", "--model", "gemini-3.8-flash-medium", "--json", "--timeout", "3"]
    assert _run_main(monkeypatch, ["holon", "doctor", *argv]) == code
    payload = json.loads(capsys.readouterr().out)
    assert payload["agent"]["value"] == "antigravity-agent"
    assert payload["agent"]["source"] == "flag"
    assert payload["model"]["value"] == "gemini-3.8-flash-medium"
    assert payload["model"]["source"] == "flag"
    assert payload["preflight"]["status"] == status.value
    assert probe.calls[0][1]["timeout"] == 3


def test_doctor_exits_with_error_without_agent(probe_env, monkeypatch, capsys):
    probe = _CallRecorder()
    monkeypatch.setattr("sandbox_executor.cli.doctor.run_preflight_probe", probe)
    assert _run_main(monkeypatch, ["holon", "doctor"]) == 1
    assert not probe.called
    assert "mandatory" in capsys.readouterr().err


def test_doctor_reports_harness_detection(probe_env, monkeypatch, capsys):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("HOLON_MODEL", "claude-opus-5-5")
    probe = _CallRecorder(return_value=_result(PreflightStatus.OK))
    monkeypatch.setattr("sandbox_executor.cli.doctor.run_preflight_probe", probe)
    monkeypatch.setattr(
        doctor_setup,
        "collect_setup_report",
        lambda *_a, **_kw: doctor_setup.SetupReport(
            items=(doctor_setup.SetupItem("docker", "ready", True, "docker and buildx ready", ""),)
        ),
    )
    assert _run_main(monkeypatch, ["holon", "doctor"]) == 0
    out = capsys.readouterr().out
    assert "claude-agent (source: harness, harness detection, marker CLAUDECODE)" in out
    assert probe.calls[0][0][:2] == ("claude-agent", "claude-opus-5-5")


def test_doctor_unmapped_runner(probe_env, monkeypatch, capsys):
    monkeypatch.setenv("HOLON_AGENT", "foo-agent")
    probe = _CallRecorder()
    monkeypatch.setattr("sandbox_executor.cli.doctor.run_preflight_probe", probe)
    assert _run_main(monkeypatch, ["holon", "doctor"]) == 1
    assert not probe.called
    assert "HOLON_AGENT" in capsys.readouterr().err


@pytest.mark.parametrize(("command", "target"), [("plan", "I-1/_"), ("execute", "I-1/P-2/_")])
def test_plan_and_execute_abort_before_container_on_failed_probe(probe_env, monkeypatch, capsys, command, target):
    monkeypatch.setenv("HOLON_AGENT", "antigravity-agent")
    monkeypatch.setenv("HOLON_MODEL", "gemini-3.8-flash-medium")
    probe = _CallRecorder(return_value=_result(PreflightStatus.QUOTA_EXHAUSTED))
    docker = _CallRecorder()
    monkeypatch.setattr(_CLI_PROBE, probe)
    monkeypatch.setattr("sandbox_executor.launcher.containers.run_docker_container", docker)
    assert _run_main(monkeypatch, ["holon", command, target]) == 1
    assert probe.call_count == 1
    assert not docker.called
    assert "QUOTA_EXHAUSTED" in capsys.readouterr().err


@pytest.fixture
def host_publish(monkeypatch):
    prepare = _CallRecorder(return_value="/wt")
    push = _CallRecorder(return_value="I-1/P-2/_")
    monkeypatch.setattr("sandbox_executor.cli.commands.plan.prepare_worktree", prepare)
    monkeypatch.setattr("sandbox_executor.cli.commands.plan.push_checked_out_branch", push)
    return prepare, push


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
    probe = _CallRecorder()
    docker = _CallRecorder(return_value=0)
    monkeypatch.setattr(_CLI_PROBE, probe)
    monkeypatch.setattr("sandbox_executor.launcher.containers.run_docker_container", docker)
    assert _run_main(monkeypatch, argv) == 0
    assert not probe.called
    assert docker.call_count == 1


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
    probe = _CallRecorder()
    monkeypatch.setattr(_CLI_PROBE, probe)
    monkeypatch.setattr("sandbox_executor.launcher.containers.run_docker_container", lambda *_, **__: 0)
    assert _run_main(monkeypatch, ["holon", "plan", "I-1/_", "--skip-preflight"]) == 0
    assert not probe.called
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
    monkeypatch.setattr("sandbox_executor.cli.doctor.run_preflight_probe", lambda *_, **__: _result(PreflightStatus.OK))
    monkeypatch.setattr(
        doctor_setup,
        "collect_setup_report",
        lambda *_a, **_kw: doctor_setup.SetupReport(
            items=(doctor_setup.SetupItem("docker", "ready", True, "docker and buildx ready", ""),)
        ),
    )
    assert _run_main(monkeypatch, argv) == 0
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
    docker = _CallRecorder(return_value=0)
    monkeypatch.setattr(_CLI_PROBE, lambda *_, **__: _result(PreflightStatus.OK))
    monkeypatch.setattr("sandbox_executor.launcher.containers.run_docker_container", docker)
    assert _run_main(monkeypatch, ["holon", "plan", "I-1/_"]) == 0
    assert docker.calls == [
        (
            ("planner", "holon/agent-claude", ["I-1/_", "claude-agent", "claude-opus-5-5"]),
            {"agent_id": "claude", "token_reduce": False, "model": "claude-opus-5-5", "target_worktree": "/wt"},
        )
    ]
    prepare, push = host_publish
    assert prepare.call_count == 1
    assert push.calls == [(("/wt",), {})]


def test_plan_exits_with_error_without_model(probe_env, monkeypatch, capsys):
    monkeypatch.setenv("HOLON_AGENT", "antigravity-agent")
    docker = _CallRecorder()
    monkeypatch.setattr("sandbox_executor.launcher.containers.run_docker_container", docker)
    assert _run_main(monkeypatch, ["holon", "plan", "I-1/_", "--skip-preflight"]) == 1
    assert not docker.called
    assert "mandatory" in capsys.readouterr().err


def test_execute_with_unmapped_env_runner_fails_before_docker(probe_env, monkeypatch, capsys):
    monkeypatch.setenv("HOLON_AGENT", "foo-agent")
    docker = _CallRecorder()
    monkeypatch.setattr("sandbox_executor.launcher.containers.run_docker_container", docker)
    assert _run_main(monkeypatch, ["holon", "execute", "I-1/P-2/_"]) == 1
    assert not docker.called
    assert "Supported runners" in capsys.readouterr().err


def test_run_docker_container_disables_nested_preflight(probe_env, monkeypatch):
    seen = {}
    run = _CallRecorder(side_effect=_record_probe(seen))
    monkeypatch.setattr("shutil.which", lambda _: "/usr/bin/docker")
    monkeypatch.setattr("sandbox_executor.cli.git_flow.sandbox_worktree_mounts", lambda *_, **__: [])
    monkeypatch.setattr("sandbox_executor.launcher.mounts.resolve_github_token", lambda *_, **__: (None, "none"))
    monkeypatch.setattr("subprocess.run", run)
    from sandbox_executor.cli import run_docker_container

    assert run_docker_container("planner", "holon/agent-antigravity", [], agent_id="antigravity") == 0
    assert "HOLON_SKIP_PREFLIGHT=1" in seen["lines"]
    assert not any(item.startswith("HOLON_") for item in run.calls[0][0][0])


@pytest.mark.usefixtures("feature_worktree_cwd")
def test_bare_review_loop_still_runs_in_a_container(probe_env, monkeypatch):
    monkeypatch.setenv("HOLON_AGENT", "antigravity-agent")
    monkeypatch.setenv("HOLON_MODEL", "gemini-3.8-flash-medium")
    docker = _CallRecorder(return_value=0)
    local = _CallRecorder()
    monkeypatch.setattr("sandbox_executor.cli.detect_holon_coherence", lambda *_, **__: False)
    monkeypatch.setattr("sandbox_executor.cli.run_docker_container", docker)
    monkeypatch.setattr("sandbox_executor.flow.run_review_loop_cli", local)
    monkeypatch.setattr("sandbox_executor.git_flow_worktrees.resolve_review_worktree", lambda path, *_: path)
    assert _run_main(monkeypatch, ["holon", "review-loop", "I-1/P-2/E-3/_"]) == 1
    assert not local.called
    role, image, container_args = docker.calls[0][0]
    assert (role, image) == ("review-loop", "holon/agent-antigravity")
    assert container_args[:3] == ["I-1/P-2/E-3/_", "antigravity-agent", "gemini-3.8-flash-medium"]


@pytest.mark.usefixtures("feature_worktree_cwd")
def test_local_review_loop_records_resolved_runner(probe_env, monkeypatch):
    monkeypatch.setenv("HOLON_AGENT", "pi-agent")
    monkeypatch.setenv("HOLON_MODEL", "claude-opus-5-5")
    local = _CallRecorder(return_value=0)
    monkeypatch.setattr("sandbox_executor.cli.detect_holon_coherence", lambda *_, **__: False)
    monkeypatch.setattr("sandbox_executor.flow.run_review_loop_cli", local)
    assert _run_main(monkeypatch, ["holon", "review-loop", "I-1/P-2/E-3/_", "--local"]) == 0
    args = local.calls[0][0][0]
    assert (args.agent, args.model) == ("pi-agent", "claude-opus-5-5")


def test_module_constants():
    assert preflight.SKIP_ENV_VAR == "HOLON_SKIP_PREFLIGHT"
    assert preflight.TIMEOUT_ENV_VAR == "HOLON_PREFLIGHT_TIMEOUT"
