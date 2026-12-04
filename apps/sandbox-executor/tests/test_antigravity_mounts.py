"""Tests for Antigravity docker session mounts and tmpfs configuration."""

import os
import sys

import pytest
from sandbox_executor.cli import get_agent_session_mounts
from sandbox_executor.cli.antigravity_mounts import (
    ANTIGRAVITY_WRITABLE_TMPFS,
    antigravity_session_mounts,
)
from sandbox_executor.exit_errors import MissingAntigravitySessionError
from sandbox_executor.runners import RUNNER_SPECS
from sandbox_executor.runners import antigravity as antigravity_runner


def test_antigravity_session_mounts_structure():
    mounts = antigravity_session_mounts("/path/to/session")
    assert mounts[0] == "-v"
    assert mounts[1] == "/path/to/session:/home/holon/.gemini/antigravity-cli:ro"
    for spec in ANTIGRAVITY_WRITABLE_TMPFS:
        assert "--tmpfs" in mounts
        assert spec in mounts


def test_antigravity_session_mounts_darwin(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(os.path, "exists", lambda _p: True)
    mounts = get_agent_session_mounts("antigravity")
    assert isinstance(mounts, list)
    assert "-v" in mounts
    assert any("/home/holon/.gemini/antigravity-cli:ro" in m for m in mounts)
    assert "--tmpfs" in mounts
    assert "/home/holon/.gemini/config:uid=1000,gid=1000" in mounts
    assert "/home/holon/.gemini/antigravity-cli/log:uid=1000,gid=1000" in mounts
    assert "/home/holon/.gemini/antigravity-cli/cache:uid=1000,gid=1000" in mounts
    assert "/home/holon/.gemini/antigravity-cli/brain:uid=1000,gid=1000" in mounts
    assert "/home/holon/.gemini/antigravity-cli/conversations:uid=1000,gid=1000" in mounts
    assert not any(m.endswith("antigravity-cli:rw") for m in mounts)


def test_antigravity_linux_mounts(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os.path, "exists", lambda _p: True)
    mounts = get_agent_session_mounts("antigravity")
    assert isinstance(mounts, list)
    assert "-v" in mounts
    assert any("/home/holon/.gemini/antigravity-cli:ro" in m for m in mounts)
    assert "--tmpfs" in mounts
    assert "/home/holon/.gemini/config:uid=1000,gid=1000" in mounts
    assert "/home/holon/.gemini/antigravity-cli/log:uid=1000,gid=1000" in mounts
    assert "/home/holon/.gemini/antigravity-cli/cache:uid=1000,gid=1000" in mounts
    assert "/home/holon/.gemini/antigravity-cli/brain:uid=1000,gid=1000" in mounts
    assert "/home/holon/.gemini/antigravity-cli/conversations:uid=1000,gid=1000" in mounts
    assert not any(m.endswith("antigravity-cli:rw") for m in mounts)


def test_antigravity_linux_dedicated_session_mounts(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os.path, "exists", lambda p: ".holon/sessions/antigravity" in p)
    mounts = get_agent_session_mounts("antigravity-agent")
    assert isinstance(mounts, list)
    assert "-v" in mounts
    assert any("/home/holon/.gemini/antigravity-cli:ro" in m for m in mounts)
    assert "--tmpfs" in mounts
    assert "/home/holon/.gemini/config:uid=1000,gid=1000" in mounts
    assert "/home/holon/.gemini/antigravity-cli/log:uid=1000,gid=1000" in mounts
    assert "/home/holon/.gemini/antigravity-cli/cache:uid=1000,gid=1000" in mounts
    assert "/home/holon/.gemini/antigravity-cli/brain:uid=1000,gid=1000" in mounts
    assert "/home/holon/.gemini/antigravity-cli/conversations:uid=1000,gid=1000" in mounts
    assert not any(m.endswith("antigravity-cli:rw") for m in mounts)


def test_antigravity_linux_dbus_mount(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "getuid", lambda: 1001, raising=False)
    monkeypatch.setattr(
        os.path,
        "exists",
        lambda p: p in ("/run/user/1001/bus", os.path.expanduser("~/.gemini/antigravity-cli")),
    )
    mounts = get_agent_session_mounts("antigravity-agent")
    assert not any("bus" in m for m in mounts)
    assert any("/home/holon/.gemini/antigravity-cli:ro" in m for m in mounts)
    assert "--tmpfs" in mounts
    assert "/home/holon/.gemini/config:uid=1000,gid=1000" in mounts
    assert "/home/holon/.gemini/antigravity-cli/log:uid=1000,gid=1000" in mounts
    assert "/home/holon/.gemini/antigravity-cli/cache:uid=1000,gid=1000" in mounts
    assert "/home/holon/.gemini/antigravity-cli/brain:uid=1000,gid=1000" in mounts
    assert "/home/holon/.gemini/antigravity-cli/conversations:uid=1000,gid=1000" in mounts
    assert not any(m.endswith("antigravity-cli:rw") for m in mounts)


def test_antigravity_darwin_missing_session_without_key_exits(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(os.path, "exists", lambda _p: False)
    monkeypatch.delenv("HOLON_AGENT_KEY", raising=False)
    monkeypatch.delenv("HOLON_ANTIGRAVITY_SESSION_DIR", raising=False)
    with pytest.raises(MissingAntigravitySessionError) as refused:
        get_agent_session_mounts("antigravity")
    assert refused.value.exit_code == 1
    assert "Missing Antigravity sandbox session directory on macOS" in refused.value.message
    assert os.path.expanduser("~/.holon/sessions/antigravity") in refused.value.message


def test_antigravity_darwin_key_set_falls_back_to_host_cli(monkeypatch: pytest.MonkeyPatch):
    host_cli = os.path.expanduser("~/.gemini/antigravity-cli")
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(os.path, "exists", lambda p: p == host_cli)
    monkeypatch.setenv("HOLON_AGENT_KEY", "not-a-real-key")
    mounts = get_agent_session_mounts("antigravity")
    assert f"{host_cli}:/home/holon/.gemini/antigravity-cli:ro" in mounts
    for spec in ANTIGRAVITY_WRITABLE_TMPFS:
        assert spec in mounts


def test_antigravity_session_mounts_are_built_by_the_runner_spec(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os.path, "exists", lambda _p: True)
    assert antigravity_session_mounts is antigravity_runner.antigravity_session_mounts
    assert ANTIGRAVITY_WRITABLE_TMPFS is antigravity_runner.ANTIGRAVITY_WRITABLE_TMPFS
    assert get_agent_session_mounts("antigravity") == RUNNER_SPECS["antigravity"].build_session_mounts(
        os.path.expanduser("~")
    )
