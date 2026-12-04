from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from sandbox_executor import calibration_format
from sandbox_executor.calibration_format import (
    LINT_DOCS_PRETTIER,
    _resolve_prettier_cmd,
    _run_prettier,
    repository_prettier_failure,
)

_REPORT_REL = "calibration/report.md"
_PATH_PRETTIER = "/usr/local/bin/prettier"
_NPX = "/usr/bin/npx"


def _write_stub(path: Path, *, executable: bool = True, mtime: int | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(path, 0o755 if executable else 0o644)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _cached_prettier(home: Path, cache_hash: str) -> Path:
    return home / ".npm" / "_npx" / cache_hash / "node_modules" / ".bin" / "prettier"


def _stub_which(monkeypatch: pytest.MonkeyPatch, binaries: dict[str, str]) -> None:
    monkeypatch.setattr(calibration_format.shutil, "which", binaries.get)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    return fake_home


@pytest.fixture
def worktree(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    return repo


def test_repo_local_prettier_wins_over_every_other_source(home, worktree, monkeypatch):
    local_bin = _write_stub(worktree / "node_modules" / ".bin" / "prettier")
    _write_stub(_cached_prettier(home, "abc"))
    _stub_which(monkeypatch, {"prettier": _PATH_PRETTIER, "npx": _NPX})

    assert _resolve_prettier_cmd(str(worktree)) == (str(local_bin),)


def test_non_executable_repo_local_prettier_is_skipped(home, worktree, monkeypatch):
    _write_stub(worktree / "node_modules" / ".bin" / "prettier", executable=False)
    _stub_which(monkeypatch, {"prettier": _PATH_PRETTIER, "npx": _NPX})

    assert _resolve_prettier_cmd(str(worktree)) == (_PATH_PRETTIER,)


def test_path_prettier_wins_over_cached_npx_and_npx(home, worktree, monkeypatch):
    _write_stub(_cached_prettier(home, "abc"))
    _stub_which(monkeypatch, {"prettier": _PATH_PRETTIER, "npx": _NPX})

    assert _resolve_prettier_cmd(str(worktree)) == (_PATH_PRETTIER,)


def test_newest_executable_cached_npx_prettier_is_selected(home, worktree, monkeypatch):
    _write_stub(_cached_prettier(home, "older"), mtime=1_700_000_100)
    newest = _write_stub(_cached_prettier(home, "newer"), mtime=1_700_000_200)
    _write_stub(_cached_prettier(home, "newest-not-executable"), executable=False, mtime=1_700_000_300)
    _stub_which(monkeypatch, {"npx": _NPX})

    assert _resolve_prettier_cmd(str(worktree)) == (str(newest),)


def test_missing_npx_cache_falls_back_to_npx(home, worktree, monkeypatch):
    _stub_which(monkeypatch, {"npx": _NPX})

    assert _resolve_prettier_cmd(str(worktree)) == LINT_DOCS_PRETTIER


def test_missing_prettier_and_npx_fails_closed_without_running_prettier(home, worktree, monkeypatch):
    def unexpected_run(*_args: object) -> subprocess.CompletedProcess[str]:
        raise AssertionError("prettier must not run when no command resolves")

    _stub_which(monkeypatch, {})
    monkeypatch.setattr(calibration_format, "_run_prettier", unexpected_run)

    assert _resolve_prettier_cmd(str(worktree)) is None
    assert repository_prettier_failure(_REPORT_REL, str(worktree)) == "npx is not on PATH"


def _record_subprocess_runs(monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[str], dict]]:
    calls: list[tuple[list[str], dict]] = []

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(calibration_format.subprocess, "run", fake_run)
    return calls


def test_run_prettier_executes_resolved_cached_binary(home, worktree, monkeypatch):
    cached = _write_stub(_cached_prettier(home, "abc"))
    _stub_which(monkeypatch, {"npx": _NPX})
    calls = _record_subprocess_runs(monkeypatch)

    _run_prettier("--write", _REPORT_REL, str(worktree))

    assert calls[0][0] == [str(cached), "--write", _REPORT_REL]
    assert calls[0][1]["cwd"] == str(worktree)


def test_run_prettier_executes_repo_local_binary(home, worktree, monkeypatch):
    local_bin = _write_stub(worktree / "node_modules" / ".bin" / "prettier")
    _stub_which(monkeypatch, {})
    calls = _record_subprocess_runs(monkeypatch)

    _run_prettier("--write", _REPORT_REL, str(worktree))

    assert calls[0][0] == [str(local_bin), "--write", _REPORT_REL]
    assert calls[0][1]["cwd"] == str(worktree)


def test_run_prettier_falls_back_to_lint_docs_argv_when_nothing_resolves(home, worktree, monkeypatch):
    _stub_which(monkeypatch, {})
    calls = _record_subprocess_runs(monkeypatch)

    _run_prettier("--write", _REPORT_REL, str(worktree))

    assert calls[0][0] == [*LINT_DOCS_PRETTIER, "--write", _REPORT_REL]
    assert calls[0][1]["cwd"] == str(worktree)
