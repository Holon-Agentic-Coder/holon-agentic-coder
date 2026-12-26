from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint import base_snapshot, resolver_test_failure
from sandbox_executor.entrypoint.test_failure_classify import RERUN_COMMAND, BaseSnapshot

from tests.process_helpers import checked_git

_CONFTEST_WITH_GIT_IDENTITY = """\
import subprocess
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def repository_identity_fixture() -> str:
    root = Path(__file__).resolve().parent.parent
    result = subprocess.run(
        ["git", "rev-parse", "--git-common-dir"],
        cwd=str(root),
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()
"""

_FAILING_TEST = """\
from pathlib import Path


def test_pre_existing_failure() -> None:
    root = Path(__file__).resolve().parent.parent
    assert False, f"broken in {root}/src/sample.py"
"""


def _init_temp_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "src").mkdir(parents=True)
    (repo / "pyproject.toml").write_text('[project]\nname = "sample"\nversion = "0.1.0"\n', encoding="utf-8")
    (repo / "tests" / "conftest.py").write_text(_CONFTEST_WITH_GIT_IDENTITY, encoding="utf-8")
    (repo / "tests" / "test_sample.py").write_text(_FAILING_TEST, encoding="utf-8")
    (repo / "src" / "unrelated.py").write_text("VALUE = 1\n", encoding="utf-8")
    checked_git(repo, "init", "-q", "-b", "main")
    checked_git(repo, "add", "--", "pyproject.toml", "tests/conftest.py", "tests/test_sample.py", "src/unrelated.py")
    checked_git(repo, "commit", "-q", "-m", "base")
    checked_git(repo, "checkout", "-q", "-b", "feature")
    (repo / "src" / "unrelated.py").write_text("VALUE = 2\n", encoding="utf-8")
    checked_git(repo, "add", "--", "src/unrelated.py")
    checked_git(repo, "commit", "-q", "-m", "unrelated change")
    return repo


def test_real_base_snapshot_stages_explicit_paths_without_no_verify_and_produces_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_temp_repo(tmp_path)
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", sys.prefix)
    monkeypatch.delenv("GIT_DIR", raising=False)
    monkeypatch.delenv("GIT_WORK_TREE", raising=False)
    monkeypatch.setattr(
        resolver_test_failure, "resolver_failure_loop", resolver_test_failure._default_resolver_failure_loop
    )
    monkeypatch.setattr(
        resolver_test_failure, "resolver_serial_rerun", resolver_test_failure._default_resolver_serial_rerun
    )

    git_commands: list[list[str]] = []
    real_run = subprocess.run

    def spying_run(command: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(command, list) and command and command[0] == "git":
            git_commands.append(list(command))
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(base_snapshot.subprocess, "run", spying_run)

    test_id = "tests/test_sample.py::test_pre_existing_failure"
    initial = subprocess.run(
        ["uv", "run", "--no-sync", "python", "-m", "pytest", "-rfE", test_id],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=False,
    )
    assert initial.returncode == 1

    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(repo))
    base_result = BaseSnapshot(str(repo), "main", records=True)((test_id,))
    assert base_result.ran
    assert not base_result.passed
    assert base_result.exit_code == 1
    assert base_result.failing_ids == (test_id,)
    assert base_result.records is not None
    assert base_result.records.failures == 1
    assert base_result.records.errors == 0
    assert base_result.cwd
    assert base_result.cwd != str(repo)
    assert git_commands
    for cmd in git_commands:
        assert "-A" not in cmd
        assert "--all" not in cmd
        assert "." not in cmd
        assert "--no-verify" not in cmd

    verdict = resolver_test_failure.resolver_test_verdict(str(repo), initial)
    assert verdict.cleared, verdict.note
    assert test_id in verdict.note


def test_a_base_snapshot_that_asks_for_no_record_runs_the_quiet_command_and_adds_no_record_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_temp_repo(tmp_path)
    monkeypatch.delenv("GIT_DIR", raising=False)
    monkeypatch.delenv("GIT_WORK_TREE", raising=False)
    test_id = "tests/test_sample.py::test_pre_existing_failure"
    commands: list[tuple[list[str], str]] = []

    def session(argv: list[str], cwd: str, timeout: float, env: Any) -> subprocess.CompletedProcess[str]:
        commands.append((argv, cwd))
        return subprocess.CompletedProcess(
            argv, 1, stdout=f"FAILED {test_id} - assert False\n1 failed in 0.1s", stderr=""
        )

    quiet = BaseSnapshot(str(repo), "main", session)((test_id,))
    recorded = BaseSnapshot(str(repo), "main", session, records=True)((test_id,))

    (quiet_argv, quiet_cwd), (record_argv, _record_cwd) = commands
    assert quiet_argv == [*RERUN_COMMAND, test_id]
    assert quiet.records is None and quiet.failing_ids == (test_id,) and quiet.cwd == quiet_cwd != str(repo)
    assert any(arg.startswith("--junitxml=") for arg in record_argv)
    assert recorded.records is not None and not recorded.records.readable
