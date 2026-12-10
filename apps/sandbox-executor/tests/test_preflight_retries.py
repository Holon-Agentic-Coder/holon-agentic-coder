"""Tests for pre-flight probe timeout handling, slow-exit OK classification, and transient retries."""

import logging
import os
import subprocess
import time

import pytest
from sandbox_executor import preflight
from sandbox_executor.preflight import PreflightStatus, run_preflight_probe
from sandbox_executor.preflight_cooldown import COOLDOWN_HINT_PREFIX, marker_path, read_active_marker


class _ScopedTime:
    # why: patching preflight.time instead of time.sleep avoids leaking into subprocess, threading, and ledger locks.
    def __init__(self, sleep):
        self.sleep = sleep

    def __getattr__(self, name):
        return getattr(time, name)


def _patch_preflight_sleep(monkeypatch):
    sleeps = []
    monkeypatch.setattr(preflight, "time", _ScopedTime(sleeps.append))
    return sleeps


def _constant_runner(result):
    calls = []

    def run(*args, **kwargs):
        calls.append((args, kwargs))
        return result

    return run, calls


def _forbid_runner(*_args, **_kwargs):
    raise AssertionError("runner_fn should not have been called")


@pytest.fixture
def probe_env(monkeypatch, tmp_path):
    """Isolated home, no sandbox markers, a dummy key and the real probe enabled."""
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("HOLON_ROLE", "HOLON_IN_SANDBOX", "HOLON_SKIP_PREFLIGHT", "HOLON_AGENT_SETTINGS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOLON_AGENT_KEY", "sk-test-very-secret-value")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-test-very-secret-value")
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setattr(preflight, "DEFAULT_RETRY_DELAY_SECONDS", 0.0)
    return tmp_path


def _env_file_of(cmd):
    return cmd[cmd.index("--env-file") + 1]


def test_probe_timeout_removes_container(probe_env):
    calls = []

    def runner_fn(cmd, **kwargs):
        calls.append(cmd)
        if cmd[:2] == ["docker", "run"]:
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    res = run_preflight_probe("antigravity-agent", "m", timeout=1, runner_fn=runner_fn)
    assert res.status is PreflightStatus.UNKNOWN
    assert "interactive login" in res.hint
    name = calls[0][calls[0].index("--name") + 1]
    assert calls[1] == ["docker", "rm", "-f", name]


def test_probe_timeout_cleanup_is_bounded_and_its_timeout_is_swallowed(probe_env, caplog):
    calls = []

    def runner_fn(cmd, **kwargs):
        calls.append((cmd, kwargs))
        raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))

    with caplog.at_level(logging.WARNING, logger="sandbox_executor.preflight"):
        res = run_preflight_probe("antigravity-agent", "m", timeout=1, runner_fn=runner_fn)
    assert res.status is PreflightStatus.UNKNOWN
    assert "interactive login" in res.hint
    cleanup_cmd, cleanup_kwargs = calls[1]
    assert cleanup_cmd[:3] == ["docker", "rm", "-f"]
    assert cleanup_kwargs["timeout"] == preflight.CLEANUP_TIMEOUT_SECONDS
    assert "Could not remove pre-flight container" in caplog.text


@pytest.mark.parametrize(
    ("stdout", "stderr"),
    [
        ("OK\n", ""),
        (b"OK\n", b""),
        ("warning: slow shutdown\nOK.\n", ""),
        ("", b"OK!\n"),
        ("OK", "warning: slow shutdown\n"),
        (b"OK", b"warning: slow shutdown\n"),
    ],
    ids=[
        "str-stdout",
        "bytes-stdout",
        "multiline-stdout",
        "bytes-stderr",
        "unterminated-str-stdout-with-stderr",
        "unterminated-bytes-stdout-with-stderr",
    ],
)
def test_probe_timeout_with_ok_reply_classifies_as_ok_with_slow_exit_note(probe_env, caplog, stdout, stderr):
    calls = []

    def runner_fn(cmd, **kwargs):
        calls.append(cmd)
        if cmd[:2] == ["docker", "run"]:
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"), output=stdout, stderr=stderr)
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    with caplog.at_level(logging.WARNING, logger="sandbox_executor.preflight"):
        res = run_preflight_probe("antigravity-agent", "m", timeout=7, runner_fn=runner_fn)

    assert res.status is PreflightStatus.OK
    assert res.ok
    assert res.exit_code is None
    assert "slow exit" in res.hint.lower()
    assert "7s" in res.hint
    assert "interactive login" not in res.hint.lower()
    assert "slow exit" in caplog.text.lower()
    run_calls = [cmd for cmd in calls if cmd[:2] == ["docker", "run"]]
    rm_calls = [cmd for cmd in calls if cmd[:3] == ["docker", "rm", "-f"]]
    assert len(run_calls) == 1
    assert rm_calls == [["docker", "rm", "-f", run_calls[0][run_calls[0].index("--name") + 1]]]


def test_probe_timeout_with_captured_non_ok_output_reports_timeout_without_interactive_login_hint(probe_env):
    def runner_fn(cmd, **kwargs):
        if cmd[:2] == ["docker", "run"]:
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"), output="starting runner...\n", stderr="")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    res = run_preflight_probe("antigravity-agent", "m", timeout=12, runner_fn=runner_fn, max_attempts=1)

    assert res.status is PreflightStatus.UNKNOWN
    assert "12s" in res.hint
    assert "interactive login" not in res.hint.lower()
    assert "starting runner..." in res.output_excerpt


@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        ("401 Unauthorized", PreflightStatus.EXPIRED_KEY),
        ("429 Too Many Requests", PreflightStatus.QUOTA_EXHAUSTED),
    ],
)
def test_probe_timeout_preserves_known_auth_or_quota_error_without_retrying(probe_env, stderr, expected):
    run_calls = []

    def runner_fn(cmd, **kwargs):
        if cmd[:2] == ["docker", "run"]:
            run_calls.append(cmd)
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"), output="", stderr=stderr)
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    res = run_preflight_probe("antigravity-agent", "m", timeout=5, runner_fn=runner_fn)

    assert res.status is expected
    assert len(run_calls) == 1


def test_probe_retries_transient_unknown_and_succeeds_on_later_attempt(probe_env, monkeypatch, isolated_env_file_dir):
    monkeypatch.setattr(preflight, "DEFAULT_RETRY_DELAY_SECONDS", 1.5)
    run_calls = []
    env_file_paths = []

    def runner_fn(cmd, **kwargs):
        if cmd[:2] != ["docker", "run"]:
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")
        run_calls.append(cmd)
        env_file_paths.append(_env_file_of(cmd))
        assert os.path.exists(env_file_paths[-1])
        attempt = len(run_calls)
        if attempt == 1:
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"), output="starting runner...\n", stderr="")
        if attempt == 2:
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="OK\n", stderr="")

    sleeps = _patch_preflight_sleep(monkeypatch)
    res = run_preflight_probe("antigravity-agent", "m", timeout=5, runner_fn=runner_fn)

    assert res.ok
    assert len(run_calls) == 3
    names = [cmd[cmd.index("--name") + 1] for cmd in run_calls]
    assert len(set(names)) == 3
    assert sleeps == [1.5, 1.5]
    assert not os.path.exists(env_file_paths[0])
    assert os.listdir(isolated_env_file_dir) == []


def test_probe_exhausted_transient_unknown_retries_fail_closed(probe_env, monkeypatch, isolated_env_file_dir):
    monkeypatch.setattr(preflight, "DEFAULT_RETRY_DELAY_SECONDS", 0.5)
    run_calls = []
    env_file_paths = []

    def runner_fn(cmd, **kwargs):
        run_calls.append(cmd)
        env_file_paths.append(_env_file_of(cmd))
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    sleeps = _patch_preflight_sleep(monkeypatch)
    res = run_preflight_probe("antigravity-agent", "m", timeout=5, runner_fn=runner_fn)

    assert res.status is PreflightStatus.UNKNOWN
    assert len(run_calls) == preflight.DEFAULT_MAX_ATTEMPTS == 3
    names = [cmd[cmd.index("--name") + 1] for cmd in run_calls]
    assert len(set(names)) == 3
    assert sleeps == [0.5, 0.5]
    assert not os.path.exists(env_file_paths[0])
    assert os.listdir(isolated_env_file_dir) == []


@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        ("401 Unauthorized: invalid x-api-key", PreflightStatus.EXPIRED_KEY),
        ("Error 429: Too Many Requests", PreflightStatus.QUOTA_EXHAUSTED),
        ("invalid model selection (--model 'x' --effort 'medium')", PreflightStatus.UNKNOWN),
    ],
    ids=["expired-key", "quota-exhausted", "invalid-model"],
)
def test_probe_clear_auth_quota_and_model_errors_fail_immediately_without_retry(
    probe_env, monkeypatch, stderr, expected
):
    monkeypatch.setattr(preflight, "DEFAULT_RETRY_DELAY_SECONDS", 2.0)
    runner_fn, runner_calls = _constant_runner(
        subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr=stderr)
    )
    sleeps = _patch_preflight_sleep(monkeypatch)

    res = run_preflight_probe("antigravity-agent", "m", timeout=5, runner_fn=runner_fn)

    assert res.status is expected
    assert len(runner_calls) == 1
    assert sleeps == []


def test_probe_retries_transient_unknown_then_not_logged_in_and_succeeds(probe_env, monkeypatch, isolated_env_file_dir):
    monkeypatch.setattr(preflight, "DEFAULT_RETRY_DELAY_SECONDS", 1.5)
    run_calls = []
    env_file_paths = []

    def runner_fn(cmd, **kwargs):
        run_calls.append(cmd)
        env_file_paths.append(_env_file_of(cmd))
        assert os.path.exists(env_file_paths[-1])
        attempt = len(run_calls)
        if attempt == 1:
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")
        if attempt == 2:
            return subprocess.CompletedProcess(
                args=cmd, returncode=1, stdout="", stderr="Error: not logged in. Please run agy login"
            )
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="OK\n", stderr="")

    sleeps = _patch_preflight_sleep(monkeypatch)
    res = run_preflight_probe("antigravity-agent", "m", timeout=5, runner_fn=runner_fn)

    assert res.ok
    assert len(run_calls) == 3
    names = [cmd[cmd.index("--name") + 1] for cmd in run_calls]
    assert len(set(names)) == 3
    assert sleeps == [1.5, 1.5]
    assert not os.path.exists(env_file_paths[0])
    assert os.listdir(isolated_env_file_dir) == []


def test_probe_retries_initial_not_logged_in_once_and_succeeds(probe_env, monkeypatch, isolated_env_file_dir):
    monkeypatch.setattr(preflight, "DEFAULT_RETRY_DELAY_SECONDS", 1.25)
    run_calls = []
    env_file_paths = []

    def runner_fn(cmd, **kwargs):
        run_calls.append(cmd)
        env_file_paths.append(_env_file_of(cmd))
        assert os.path.exists(env_file_paths[-1])
        if len(run_calls) == 1:
            return subprocess.CompletedProcess(
                args=cmd, returncode=1, stdout="", stderr="Error: not logged in. Please run agy login"
            )
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="OK\n", stderr="")

    sleeps = _patch_preflight_sleep(monkeypatch)
    res = run_preflight_probe("antigravity-agent", "m", timeout=5, runner_fn=runner_fn)

    assert res.ok
    assert len(run_calls) == 2
    names = [cmd[cmd.index("--name") + 1] for cmd in run_calls]
    assert len(set(names)) == 2
    assert sleeps == [1.25]
    assert not os.path.exists(env_file_paths[0])
    assert os.listdir(isolated_env_file_dir) == []


def test_probe_persistent_not_logged_in_stops_after_single_retry(probe_env, monkeypatch, isolated_env_file_dir):
    monkeypatch.setattr(preflight, "DEFAULT_RETRY_DELAY_SECONDS", 0.75)
    run_calls = []
    env_file_paths = []

    def runner_fn(cmd, **kwargs):
        run_calls.append(cmd)
        env_file_paths.append(_env_file_of(cmd))
        return subprocess.CompletedProcess(
            args=cmd, returncode=1, stdout="", stderr="Error: not logged in. Please run agy login"
        )

    sleeps = _patch_preflight_sleep(monkeypatch)
    res = run_preflight_probe("antigravity-agent", "m", timeout=5, runner_fn=runner_fn)

    assert res.status is PreflightStatus.NOT_LOGGED_IN
    assert len(run_calls) == 2
    names = [cmd[cmd.index("--name") + 1] for cmd in run_calls]
    assert len(set(names)) == 2
    assert sleeps == [0.75]
    assert not os.path.exists(env_file_paths[0])
    assert os.listdir(isolated_env_file_dir) == []


def test_probe_not_logged_in_with_single_max_attempt_does_not_retry(probe_env, monkeypatch):
    monkeypatch.setattr(preflight, "DEFAULT_RETRY_DELAY_SECONDS", 2.0)
    runner_fn, runner_calls = _constant_runner(
        subprocess.CompletedProcess(
            args=[], returncode=1, stdout="", stderr="Error: not logged in. Please run agy login"
        )
    )
    sleeps = _patch_preflight_sleep(monkeypatch)

    res = run_preflight_probe("antigravity-agent", "m", timeout=5, runner_fn=runner_fn, max_attempts=1)

    assert res.status is PreflightStatus.NOT_LOGGED_IN
    assert len(runner_calls) == 1
    assert sleeps == []


def test_probe_spend_limit_fails_immediately_records_cooldown_and_short_circuits(probe_env, monkeypatch):
    monkeypatch.setattr(preflight, "DEFAULT_RETRY_DELAY_SECONDS", 2.0)
    runner_fn, runner_calls = _constant_runner(
        subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="Error: org spend limit reached")
    )
    sleeps = _patch_preflight_sleep(monkeypatch)

    first = run_preflight_probe("antigravity-agent", "m", timeout=5, runner_fn=runner_fn)

    assert first.status is PreflightStatus.QUOTA_EXHAUSTED
    assert len(runner_calls) == 1
    assert sleeps == []
    assert read_active_marker(marker_path("antigravity-agent")) is not None

    second = run_preflight_probe("antigravity-agent", "m", timeout=5, runner_fn=_forbid_runner)
    assert second.status is PreflightStatus.QUOTA_EXHAUSTED
    assert second.hint.startswith(COOLDOWN_HINT_PREFIX)


def test_probe_timeout_with_decisive_quota_output_records_cooldown_and_short_circuits(probe_env):
    def runner_fn(cmd, **kwargs):
        if cmd[:2] == ["docker", "run"]:
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"), output="", stderr="billing hard limit reached")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    first = run_preflight_probe("antigravity-agent", "m", timeout=5, runner_fn=runner_fn)
    assert first.status is PreflightStatus.QUOTA_EXHAUSTED
    assert read_active_marker(marker_path("antigravity-agent")) is not None

    second = run_preflight_probe("antigravity-agent", "m", timeout=5, runner_fn=_forbid_runner)
    assert second.status is PreflightStatus.QUOTA_EXHAUSTED
    assert second.hint.startswith(COOLDOWN_HINT_PREFIX)
