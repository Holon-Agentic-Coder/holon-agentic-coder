"""The Stage 4 token-reduction proxy environment: the switch, the resolved value and both log lines."""

from __future__ import annotations

from pathlib import Path

import pytest
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.review.proxy_env import review_proxy_env
from sandbox_executor.launcher import sidecar


def _ctx(tmp_path: Path, token_reduce: bool) -> FlowContext:
    return FlowContext(repo_dir=str(tmp_path), token_reduce=token_reduce)


def test_token_reduction_off_is_empty_without_resolving(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    context = _ctx(tmp_path, token_reduce=False)
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def fake_resolver(*args: object, **kwargs: object) -> dict[str, str]:
        calls.append((args, kwargs))
        return {}

    monkeypatch.setattr(sidecar, "get_host_proxy_envs", fake_resolver)
    assert review_proxy_env(context) == {}
    assert calls == []
    assert context.logs == []


def test_a_resolved_environment_is_returned_and_logged_as_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _ctx(tmp_path, token_reduce=True)
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def fake_resolver(*args: object, **kwargs: object) -> dict[str, str]:
        calls.append((args, kwargs))
        return {"HTTPS_PROXY": "http://p"}

    monkeypatch.setattr(sidecar, "get_host_proxy_envs", fake_resolver)
    assert review_proxy_env(context) == {"HTTPS_PROXY": "http://p"}
    assert calls == [((), {})]
    assert [log.split("] ", 1)[1] for log in context.logs] == ["Token reduction proxy active for review loop."]


def test_an_empty_environment_logs_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    context = _ctx(tmp_path, token_reduce=True)
    monkeypatch.setattr(sidecar, "get_host_proxy_envs", lambda: {})
    assert review_proxy_env(context) == {}
    assert context.logs == []


def test_a_failing_resolver_warns_and_is_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    context = _ctx(tmp_path, token_reduce=True)

    def failing_resolver() -> dict[str, str]:
        raise RuntimeError("no socket")

    monkeypatch.setattr(sidecar, "get_host_proxy_envs", failing_resolver)
    assert review_proxy_env(context) == {}
    assert len(context.logs) == 1
    assert "Warning: Failed to configure token reduction proxy in review loop: no socket." in context.logs[0]
