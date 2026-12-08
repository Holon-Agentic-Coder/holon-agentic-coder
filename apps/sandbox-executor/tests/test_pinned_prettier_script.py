from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from sandbox_executor.calibration_format import detect_pinned_prettier_version

from scripts import pinned_prettier

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "pinned_prettier.py"
# why: -S hides the virtualenv's installed package, so the run matches a plain python3 with no project installed.
_PLAIN_INTERPRETER = [sys.executable, "-S"]
_DRIFTED_VERSION = "3.9.0"


def _repository_pin() -> str:
    pinned = detect_pinned_prettier_version(str(REPO_ROOT))
    assert pinned is not None, f"no pinned prettier version detected in {REPO_ROOT}"
    return pinned


class StubPrettierInstall:
    def __init__(self, root: Path, *, version: str, exit_code: int = 0) -> None:
        self.invocation_record = root / "invocation.txt"
        package_dir = root / "lib" / "node_modules" / "prettier"
        entry_point = package_dir / "bin" / "prettier.cjs"
        entry_point.parent.mkdir(parents=True)
        entry_point.write_text(
            f'#!/bin/sh\nprintf \'%s\\n\' "$PWD" "$@" > "{self.invocation_record}"\nexit {exit_code}\n',
            encoding="utf-8",
        )
        os.chmod(entry_point, 0o755)
        (package_dir / "package.json").write_text(
            json.dumps({"name": "prettier", "version": version}), encoding="utf-8"
        )
        self.bin_dir = root / "bin"
        self.bin_dir.mkdir()
        (self.bin_dir / "prettier").symlink_to(entry_point)

    def recorded_invocation(self) -> list[str]:
        return self.invocation_record.read_text(encoding="utf-8").splitlines()

    def was_started(self) -> bool:
        return self.invocation_record.exists()


@pytest.fixture
def caller_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "caller"
    directory.mkdir()
    return directory


def _run_script(
    tmp_path: Path, caller_dir: Path, path_dir: Path, *args: str, pythonpath: Path | None = None
) -> subprocess.CompletedProcess[str]:
    empty_home = tmp_path / "empty-home"
    empty_home.mkdir(exist_ok=True)
    env = {"HOME": str(empty_home), "PATH": str(path_dir)}
    if pythonpath is not None:
        env["PYTHONPATH"] = str(pythonpath)
    return subprocess.run(
        [*_PLAIN_INTERPRETER, str(SCRIPT), *args],
        cwd=caller_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _empty_path_dir(tmp_path: Path) -> Path:
    path_dir = tmp_path / "empty-bin"
    path_dir.mkdir()
    return path_dir


def test_runs_the_installed_pinned_prettier_in_the_callers_directory(tmp_path: Path, caller_dir: Path) -> None:
    install = StubPrettierInstall(tmp_path / "global", version=_repository_pin())

    result = _run_script(tmp_path, caller_dir, install.bin_dir, "--check", "docs/a.md", "b c.md")

    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert install.recorded_invocation() == [str(caller_dir.resolve()), "--check", "docs/a.md", "b c.md"]


@pytest.mark.parametrize("exit_code", [1, 2])
def test_returns_the_exit_code_of_the_pinned_prettier(tmp_path: Path, caller_dir: Path, exit_code: int) -> None:
    install = StubPrettierInstall(tmp_path / "global", version=_repository_pin(), exit_code=exit_code)

    result = _run_script(tmp_path, caller_dir, install.bin_dir, "--check", "a.md")

    assert result.returncode == exit_code
    assert install.was_started()


def _assert_reports_missing_pinned_install(result: subprocess.CompletedProcess[str]) -> None:
    pinned = _repository_pin()
    assert result.returncode != 0
    assert result.stdout == ""
    report_lines = result.stderr.splitlines()
    assert len(report_lines) == 1, result.stderr
    assert f"prettier@{pinned}" in report_lines[0]
    assert f"npm install -g --no-audit --no-fund prettier@{pinned}" in report_lines[0]
    assert "npx" not in report_lines[0]


def test_reports_the_install_command_when_no_prettier_is_installed(tmp_path: Path, caller_dir: Path) -> None:
    result = _run_script(tmp_path, caller_dir, _empty_path_dir(tmp_path), "--check", "a.md")

    _assert_reports_missing_pinned_install(result)


def test_never_starts_an_installed_prettier_of_another_version(tmp_path: Path, caller_dir: Path) -> None:
    drifted = StubPrettierInstall(tmp_path / "global", version=_DRIFTED_VERSION)

    result = _run_script(tmp_path, caller_dir, drifted.bin_dir, "--check", "a.md")

    _assert_reports_missing_pinned_install(result)
    assert not drifted.was_started()


def test_checkout_source_wins_over_an_older_package_copy_on_pythonpath(tmp_path: Path, caller_dir: Path) -> None:
    older_copy = tmp_path / "older-copy" / "sandbox_executor" / "calibration_format.py"
    older_copy.parent.mkdir(parents=True)
    older_copy.write_text("def detect_pinned_prettier_version(target_worktree):\n    return None\n", encoding="utf-8")
    install = StubPrettierInstall(tmp_path / "global", version=_repository_pin())

    result = _run_script(tmp_path, caller_dir, install.bin_dir, "--check", "a.md", pythonpath=older_copy.parent.parent)

    assert result.returncode == 0, result.stderr
    assert install.recorded_invocation() == [str(caller_dir.resolve()), "--check", "a.md"]


def _forbid_starting_a_process(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected_run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise AssertionError("no process may start without an installed pinned prettier")

    monkeypatch.setattr(pinned_prettier.subprocess, "run", unexpected_run)


def test_undetected_pin_starts_no_process_and_reports_one_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(pinned_prettier, "detect_pinned_prettier_version", lambda _repo_root: None)
    _forbid_starting_a_process(monkeypatch)

    assert pinned_prettier.main(["--check", "a.md"]) != 0

    captured = capsys.readouterr()
    assert captured.out == ""
    assert len(captured.err.splitlines()) == 1
    assert "No pinned Prettier version was detected" in captured.err
    assert "npx" not in captured.err


def test_unresolved_install_starts_no_process_and_names_the_install_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(pinned_prettier, "detect_pinned_prettier_version", lambda _repo_root: "3.10.2")
    monkeypatch.setattr(pinned_prettier, "resolve_installed_prettier", lambda _repo_root: None)
    _forbid_starting_a_process(monkeypatch)

    assert pinned_prettier.main(["--check", "a.md"]) != 0

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.splitlines() == [
        "No installed prettier@3.10.2 was found; install it with: npm install -g --no-audit --no-fund prettier@3.10.2"
    ]


def test_resolved_install_receives_the_arguments_without_cwd_or_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[tuple[list[str], dict[str, object]]] = []

    def record_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        started.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 3)

    monkeypatch.setattr(pinned_prettier, "detect_pinned_prettier_version", lambda _repo_root: "3.10.2")
    monkeypatch.setattr(pinned_prettier, "resolve_installed_prettier", lambda _repo_root: Path("/opt/bin/prettier"))
    monkeypatch.setattr(pinned_prettier.subprocess, "run", record_run)

    assert pinned_prettier.main(["--write", "**/*.md"]) == 3
    assert started == [(["/opt/bin/prettier", "--write", "**/*.md"], {"check": False})]
