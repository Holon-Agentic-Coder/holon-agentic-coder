from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor import execution_notes_format
from sandbox_executor.calibration_format import resolve_prettier_command
from sandbox_executor.execution_notes_format import format_execution_notes

NOTES_REL = "executions/E-1-demo.md"
MISALIGNED_NOTES = (
    "# Execution Record: E-1-demo\n\n## Actual Metrics\n\n| metric | value |\n|---|---|\n| success_actual | 1.0 |\n"
)
# why: the registry wait this replaces is about 70 s, while PRETTIER_TIMEOUT_SECONDS allows 120 s
OFFLINE_FORMAT_BUDGET_SECONDS = 30


def test_npm_runs_offline_in_every_test() -> None:
    assert os.environ["NPM_CONFIG_OFFLINE"] == "true"


def _unpinned_repository(root: Path) -> Path:
    repo = root / "unpinned"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    (repo / "executions").mkdir()
    (repo / NOTES_REL).write_text(MISALIGNED_NOTES, encoding="utf-8")
    return repo


def _is_prettier_call(argv: list[str]) -> bool:
    return any("prettier" in token for token in argv)


def _record_prettier_environments(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    real_run = subprocess.run
    environments: list[dict[str, str]] = []

    def recording_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if _is_prettier_call(argv):
            seen_environment = kwargs.get("env")
            environments.append(dict(seen_environment) if isinstance(seen_environment, dict) else dict(os.environ))
        return real_run(argv, **kwargs)

    recorder = SimpleNamespace(
        run=recording_run,
        CompletedProcess=subprocess.CompletedProcess,
        TimeoutExpired=subprocess.TimeoutExpired,
    )
    monkeypatch.setattr(execution_notes_format, "subprocess", recorder)
    return environments


def test_execution_notes_prettier_runs_offline_and_fast(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _unpinned_repository(tmp_path)
    if resolve_prettier_command(str(repo)) is None:
        pytest.skip("no Prettier command resolves on this host")
    environments = _record_prettier_environments(monkeypatch)

    started = time.monotonic()
    format_execution_notes(NOTES_REL, str(repo))
    elapsed = time.monotonic() - started

    assert environments
    assert all(environment.get("NPM_CONFIG_OFFLINE") == "true" for environment in environments)
    assert elapsed < OFFLINE_FORMAT_BUDGET_SECONDS
