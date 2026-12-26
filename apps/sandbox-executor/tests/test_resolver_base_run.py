from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sandbox_executor.entrypoint import resolver_test_failure
from sandbox_executor.entrypoint.base_snapshot import BaseSnapshot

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
    checked_git(repo, "add", ".")
    checked_git(repo, "commit", "-q", "-m", "base")
    checked_git(repo, "checkout", "-q", "-b", "feature")
    (repo / "src" / "unrelated.py").write_text("VALUE = 2\n", encoding="utf-8")
    checked_git(repo, "commit", "-q", "-am", "unrelated change")
    return repo


def test_real_base_snapshot_initialises_isolated_git_repo_and_clears_resolver_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_temp_repo(tmp_path)
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", sys.prefix)
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(repo))
    monkeypatch.setattr(
        resolver_test_failure,
        "resolver_failure_loop",
        resolver_test_failure._default_resolver_failure_loop,
    )
    monkeypatch.setattr(
        resolver_test_failure,
        "resolver_serial_rerun",
        resolver_test_failure._default_resolver_serial_rerun,
    )

    test_id = "tests/test_sample.py::test_pre_existing_failure"
    base_result = BaseSnapshot(str(repo), "main")((test_id,))
    assert base_result.ran
    assert not base_result.passed
    assert base_result.failing_ids == (test_id,)
    assert base_result.root
    assert base_result.root != str(repo)
    assert "ERROR at setup of" not in base_result.output

    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE")}
    initial = subprocess.run(
        ["uv", "run", "--no-sync", "python", "-m", "pytest", "-q", "-rfE", "--tb=short", test_id],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert initial.returncode != 0

    verdict = resolver_test_failure.resolver_test_verdict(str(repo), initial)
    assert verdict.cleared, verdict.note
    assert test_id in verdict.note
