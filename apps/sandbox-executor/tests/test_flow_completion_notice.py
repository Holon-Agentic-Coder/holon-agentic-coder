from __future__ import annotations

import http.client
import logging
import os
import urllib.request
from pathlib import Path

import pytest
from sandbox_executor.flow_completion_notice import (
    DEFAULT_NTFY_SERVER,
    ENV_NTFY_SERVER,
    ENV_NTFY_TOPIC,
    ENV_NTFY_TOPIC_FILE,
    completion_message,
    resolve_ntfy_topic,
    send_completion_notice,
)
from sandbox_executor.launcher import container_env

_TOPIC = "holon-topic-7f3a"
_SERVER = "https://ntfy.example.test"


class RecordingPost:
    def __init__(self, error: Exception | None = None) -> None:
        self.calls: list[tuple[str, bytes]] = []
        self.error = error

    def __call__(self, url: str, body: bytes) -> None:
        self.calls.append((url, body))
        if self.error is not None:
            raise self.error


def _topic_file(tmp_path: Path, text: str, mode: int = 0o600) -> Path:
    path = tmp_path / "ntfy-topic"
    path.write_text(text, encoding="utf-8")
    os.chmod(path, mode)
    return path


def test_topic_from_environment_wins_over_file(tmp_path: Path) -> None:
    path = _topic_file(tmp_path, "file-topic\n")
    environ = {ENV_NTFY_TOPIC: f"  {_TOPIC} ", ENV_NTFY_TOPIC_FILE: str(path)}
    assert resolve_ntfy_topic(environ) == _TOPIC


def test_topic_from_owner_only_file_uses_first_line(tmp_path: Path) -> None:
    path = _topic_file(tmp_path, f"  {_TOPIC}  \nsecond-line\n")
    assert resolve_ntfy_topic({ENV_NTFY_TOPIC: " ", ENV_NTFY_TOPIC_FILE: str(path)}) == _TOPIC


def test_group_readable_topic_file_is_ignored(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = _topic_file(tmp_path, f"{_TOPIC}\n", mode=0o640)
    with caplog.at_level(logging.INFO):
        assert resolve_ntfy_topic({ENV_NTFY_TOPIC_FILE: str(path)}) is None
    assert ENV_NTFY_TOPIC_FILE in caplog.text
    assert _TOPIC not in caplog.text
    assert str(path) not in caplog.text


@pytest.mark.parametrize(
    ("text", "mode"),
    [
        (None, 0o600),
        ("", 0o600),
        ("\n", 0o600),
        pytest.param(
            f"{_TOPIC}\n",
            0o000,
            marks=pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode 000 file"),
        ),
    ],
)
def test_missing_empty_or_unreadable_file_is_no_topic(tmp_path: Path, text: str | None, mode: int) -> None:
    path = tmp_path / "missing" if text is None else _topic_file(tmp_path, text, mode)
    assert resolve_ntfy_topic({ENV_NTFY_TOPIC_FILE: str(path)}) is None


def test_message_carries_only_slug_and_pull_request_number() -> None:
    assert completion_message("hac-flow-calibrated-notify", 1452) == "hac-flow-calibrated-notify calibrated, PR #1452"


def test_no_topic_sends_nothing_and_returns_false(caplog: pytest.LogCaptureFixture) -> None:
    post = RecordingPost()
    with caplog.at_level(logging.DEBUG, logger="sandbox_executor.flow_completion_notice"):
        assert send_completion_notice("slug", 7, environ={ENV_NTFY_SERVER: _SERVER}, post=post) is False
    assert post.calls == []
    assert "no ntfy topic is configured" in caplog.text


def test_post_target_joins_server_and_topic_without_double_slash() -> None:
    post = RecordingPost()
    environ = {ENV_NTFY_TOPIC: _TOPIC, ENV_NTFY_SERVER: f"{_SERVER}/"}
    assert send_completion_notice("slug", 7, environ=environ, post=post) is True
    assert post.calls == [(f"{_SERVER}/{_TOPIC}", b"slug calibrated, PR #7")]


def test_default_server_is_ntfy_sh() -> None:
    post = RecordingPost()
    assert send_completion_notice("slug", 7, environ={ENV_NTFY_TOPIC: _TOPIC}, post=post) is True
    assert post.calls[0][0] == f"{DEFAULT_NTFY_SERVER}/{_TOPIC}"
    assert post.calls[0][0].startswith("https://ntfy.sh/")


def test_transport_failure_returns_false_and_logs_without_topic_or_url(caplog: pytest.LogCaptureFixture) -> None:
    post = RecordingPost(error=OSError(f"connection refused for {_SERVER}/{_TOPIC}"))
    environ = {ENV_NTFY_TOPIC: _TOPIC, ENV_NTFY_SERVER: _SERVER}
    with caplog.at_level(logging.INFO):
        assert send_completion_notice("slug", 7, environ=environ, post=post) is False
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "OSError" in caplog.text
    assert _TOPIC not in caplog.text
    assert _SERVER not in caplog.text


def test_value_error_is_not_raised() -> None:
    post = RecordingPost(error=ValueError("bad url"))
    assert send_completion_notice("slug", 7, environ={ENV_NTFY_TOPIC: _TOPIC}, post=post) is False


def test_malformed_http_reply_returns_false(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    def raise_bad_status(*_args: object, **_kwargs: object) -> None:
        raise http.client.BadStatusLine("garbage")

    monkeypatch.setattr(urllib.request, "urlopen", raise_bad_status)
    with caplog.at_level(logging.WARNING):
        assert send_completion_notice("slug", 7, environ={ENV_NTFY_TOPIC: _TOPIC, ENV_NTFY_SERVER: _SERVER}) is False
    assert "NoticeTransportError" in caplog.text
    assert _TOPIC not in caplog.text


def test_role_container_environment_withholds_the_ntfy_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _topic_file(tmp_path, f"{_TOPIC}\n")
    monkeypatch.setenv(ENV_NTFY_TOPIC, _TOPIC)
    monkeypatch.setenv(ENV_NTFY_TOPIC_FILE, str(path))
    monkeypatch.setenv(ENV_NTFY_SERVER, _SERVER)
    monkeypatch.setenv("HOLON_AGENT_LOG_BYTES", "4096")
    monkeypatch.setattr(container_env.mounts, "resolve_github_token", lambda: (None, "none"))

    forwarded = container_env.forwarded_env("executor", "antigravity-agent", pin_workspace=False)

    assert not {ENV_NTFY_TOPIC, ENV_NTFY_TOPIC_FILE, ENV_NTFY_SERVER} & forwarded.keys()
    assert forwarded["HOLON_AGENT_LOG_BYTES"] == "4096"
    assert not any(_TOPIC in value or _SERVER in value for value in forwarded.values())
