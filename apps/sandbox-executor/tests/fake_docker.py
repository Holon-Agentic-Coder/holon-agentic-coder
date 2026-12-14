from types import SimpleNamespace

import pytest
from sandbox_executor.launcher import proxy_paths, run_tracking, sidecar

DOCKER_MODULES = (proxy_paths, sidecar)


def fake_tracked_runs(monkeypatch: pytest.MonkeyPatch, run) -> None:
    monkeypatch.setattr(run_tracking, "run_tracked", lambda cmd, env=None: run(cmd, env=env).returncode)


def fake_docker_runs(monkeypatch: pytest.MonkeyPatch, run) -> None:
    fake_subprocess = SimpleNamespace(run=run)
    for module in DOCKER_MODULES:
        monkeypatch.setattr(module, "subprocess", fake_subprocess)
    fake_tracked_runs(monkeypatch, run)
