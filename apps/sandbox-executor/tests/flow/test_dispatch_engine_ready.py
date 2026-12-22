from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.flow import dispatch_retry
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.dispatch import _dispatch_role
from sandbox_executor.flow.dispatch_retry import _after_engine_ready, _docker_engine_ready, _wait_for_engine

from tests.flow.sleep_patch import scoped_sleep_patch
from tests.flow.test_dispatch_transient_retry import _make_past_repo, _ScriptedDispatcher

_RETRY_MODULE = "sandbox_executor.flow.dispatch_retry"
_NOT_READY_LINE = "transient infrastructure: the container engine is not ready; waiting for it before the next try."
_GIVE_UP_LINE = (
    "transient infrastructure: the container engine is still not ready after 300s; trying the container anyway."
)


class _ScriptedEngine:
    def __init__(self, answers: list[bool], events: list[str] | None = None) -> None:
        self.answers = list(answers)
        self.calls = 0
        self.events = events

    def __call__(self) -> bool:
        self.calls += 1
        if self.events is not None:
            self.events.append("probe")
        return self.answers.pop(0) if self.answers else False


class _CountingDispatch:
    def __init__(self, exit_code: int = 0) -> None:
        self.exit_code = exit_code
        self.calls = 0

    def __call__(self) -> int:
        self.calls += 1
        return self.exit_code


class _ScopedSubprocess:
    def __init__(self, run: Any) -> None:
        self.run = run

    def __getattr__(self, name: str) -> Any:
        return getattr(subprocess, name)


class _FakeRun:
    def __init__(self, returncode: int = 0, stdout: str = "", raises: BaseException | None = None) -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.raises = raises
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> Any:
        self.calls.append((argv, kwargs))
        if self.raises is not None:
            raise self.raises
        return SimpleNamespace(returncode=self.returncode, stdout=self.stdout, stderr="")


def _probe_with(monkeypatch: pytest.MonkeyPatch, fake_run: _FakeRun) -> bool:
    monkeypatch.setattr(dispatch_retry, "subprocess", _ScopedSubprocess(fake_run))
    return _docker_engine_ready()


def _slept_seconds(sleep: Any) -> list[float]:
    return [call.args[0] for call in sleep.call_args_list]


def test_first_try_never_probes_the_engine() -> None:
    engine = _ScriptedEngine([False])
    dispatch = _CountingDispatch(125)
    logs: list[str] = []
    with scoped_sleep_patch(_RETRY_MODULE) as sleep:
        exit_code = _after_engine_ready(dispatch, logs.append, engine)()
    assert exit_code == 125
    assert engine.calls == 0
    assert dispatch.calls == 1
    sleep.assert_not_called()
    assert logs == []


def test_retry_waits_until_the_engine_answers() -> None:
    engine = _ScriptedEngine([False, False, True])
    dispatch = _CountingDispatch()
    logs: list[str] = []
    attempt = _after_engine_ready(dispatch, logs.append, engine)
    with scoped_sleep_patch(_RETRY_MODULE) as sleep:
        attempt()
        exit_code = attempt()
    assert exit_code == 0
    assert dispatch.calls == 2
    assert engine.calls == 3
    assert _slept_seconds(sleep) == [5, 5]
    assert logs == [_NOT_READY_LINE, "transient infrastructure: the container engine is ready again after 10s."]


def test_ready_engine_adds_no_sleep_and_no_line() -> None:
    engine = _ScriptedEngine([True])
    logs: list[str] = []
    attempt = _after_engine_ready(_CountingDispatch(), logs.append, engine)
    with scoped_sleep_patch(_RETRY_MODULE) as sleep:
        attempt()
        attempt()
    assert engine.calls == 1
    sleep.assert_not_called()
    assert logs == []


def test_engine_that_never_answers_is_tried_anyway_after_the_limit() -> None:
    engine = _ScriptedEngine([])
    dispatch = _CountingDispatch(125)
    logs: list[str] = []
    attempt = _after_engine_ready(dispatch, logs.append, engine)
    with scoped_sleep_patch(_RETRY_MODULE) as sleep:
        attempt()
        exit_code = attempt()
    assert exit_code == 125
    assert dispatch.calls == 2
    assert _slept_seconds(sleep) == [5] * 60
    assert logs == [_NOT_READY_LINE, _GIVE_UP_LINE]


def test_wait_returns_at_once_when_the_engine_answers() -> None:
    logs: list[str] = []
    with scoped_sleep_patch(_RETRY_MODULE) as sleep:
        _wait_for_engine(_ScriptedEngine([True]), logs.append)
    sleep.assert_not_called()
    assert logs == []


def test_default_probe_is_the_module_attribute_resolved_at_call_time(monkeypatch: pytest.MonkeyPatch) -> None:
    logs: list[str] = []
    attempt = _after_engine_ready(_CountingDispatch(), logs.append)
    engine = _ScriptedEngine([True])
    monkeypatch.setattr(dispatch_retry, "_docker_engine_ready", engine)
    with scoped_sleep_patch(_RETRY_MODULE):
        attempt()
        attempt()
    assert engine.calls == 1


def test_probe_runs_docker_info_with_a_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_run = _FakeRun(stdout="27.3.1\n")
    assert _probe_with(monkeypatch, fake_run) is True
    argv, kwargs = fake_run.calls[0]
    assert argv == ["docker", "info", "--format", "{{.ServerVersion}}"]
    assert kwargs["timeout"] == 30
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["check"] is False
    assert kwargs["capture_output"] is True


@pytest.mark.parametrize(
    "fake_run",
    [
        _FakeRun(returncode=1, stdout="27.3.1\n"),
        _FakeRun(stdout="  \n"),
        _FakeRun(raises=FileNotFoundError("docker")),
        _FakeRun(raises=subprocess.TimeoutExpired(["docker", "info"], 30)),
    ],
    ids=["non-zero-exit", "blank-output", "missing-binary", "timeout"],
)
def test_probe_fails_closed(monkeypatch: pytest.MonkeyPatch, fake_run: _FakeRun) -> None:
    assert _probe_with(monkeypatch, fake_run) is False


def test_real_dispatcher_retries_only_after_the_engine_answered(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo = _make_past_repo(tmp_path / "repo")
    result_file = tmp_path / "review.json"
    events: list[str] = []

    def record_dispatch() -> None:
        events.append("dispatch")

    def record_dispatch_and_write_result() -> None:
        record_dispatch()
        result_file.write_text("{}\n", encoding="utf-8")

    dispatcher = _ScriptedDispatcher([(125, record_dispatch), (0, record_dispatch_and_write_result)])
    engine = _ScriptedEngine([False, True], events)
    monkeypatch.setattr("sandbox_executor.launcher.role_dispatch.dispatch_role_agent", dispatcher)
    monkeypatch.setattr(dispatch_retry, "_docker_engine_ready", engine)
    context = FlowContext(repo_dir=str(repo), token_reduce=False)
    with scoped_sleep_patch(_RETRY_MODULE) as sleep:
        exit_code = _dispatch_role(context, "reviewer", ["--review"], result_file=str(result_file))
    assert exit_code == 0
    assert events == ["dispatch", "probe", "probe", "dispatch"]
    assert _slept_seconds(sleep) == [5.0, 5]


def test_injected_dispatcher_never_probes_the_engine(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    repo = _make_past_repo(tmp_path / "repo")
    result_file = tmp_path / "review.json"
    dispatcher = _ScriptedDispatcher([(125, None), (0, lambda: result_file.write_text("{}\n", encoding="utf-8"))])

    def forbidden_probe() -> bool:
        pytest.fail("an injected dispatcher must never probe the engine")

    monkeypatch.setattr(dispatch_retry, "_docker_engine_ready", forbidden_probe)
    context = FlowContext(repo_dir=str(repo), token_reduce=False, dispatcher=dispatcher)
    with scoped_sleep_patch(_RETRY_MODULE) as sleep:
        exit_code = _dispatch_role(context, "reviewer", ["--review"], result_file=str(result_file))
    assert exit_code == 0
    assert len(dispatcher.calls) == 2
    assert _slept_seconds(sleep) == [5.0]
