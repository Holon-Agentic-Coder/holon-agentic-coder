import os
import shutil
from pathlib import Path

import pytest
from sandbox_executor.flow.partial_salvage import salvage_leftovers

from tests.repo_templates import copy_template, shared_template
from tests.test_partial_salvage import EXEC_BRANCH, LEDGER, PLAN_PREFIX, _build_work, context, git


@pytest.fixture
def work(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    copy_template(shared_template(tmp_path_factory, "partial-salvage", _build_work)[0], tmp_path)
    return tmp_path / "work"


def test_salvage_commit_stages_only_non_ledger_paths(work: Path) -> None:
    ledger_before = (work / LEDGER).read_bytes()
    (work / LEDGER).write_bytes(ledger_before + b'{"dirty": true}\n')
    (work / "tests" / "conftest.py").write_text("# interrupted\n", encoding="utf-8")
    result = salvage_leftovers(context(work), PLAN_PREFIX)
    assert result.files == ["tests/conftest.py"]
    assert git(work, "show", "--name-only", "--format=", result.sha) == "tests/conftest.py"
    committed_ledger = git(work, "show", f"{result.sha}:{LEDGER}").encode() + b"\n"
    assert committed_ledger == ledger_before


def test_clean_tree_produces_no_salvage_commit(work: Path) -> None:
    head = git(work, "rev-parse", "HEAD")
    result = salvage_leftovers(context(work), PLAN_PREFIX)
    assert (result.branch, result.sha, result.files) == (None, None, [])
    assert git(work, "rev-parse", "HEAD") == head
    assert git(work, "ls-remote", "origin", EXEC_BRANCH) == ""


def test_ledger_only_dirty_tree_produces_no_salvage_commit(work: Path) -> None:
    head = git(work, "rev-parse", "HEAD")
    (work / LEDGER).write_text('{"dirty": true}\n', encoding="utf-8")
    result = salvage_leftovers(context(work), PLAN_PREFIX)
    assert result.sha is None
    assert git(work, "rev-parse", "HEAD") == head
    assert git(work, "ls-remote", "origin", EXEC_BRANCH) == ""


def test_guard_stub_never_sees_bulk_staging(work: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_git = shutil.which("git")
    assert real_git
    stub_dir = tmp_path / "guard_bin"
    stub_dir.mkdir()
    add_log = stub_dir / "add_calls"
    stub = stub_dir / "git"
    stub.write_text(
        f"#!/bin/sh\n"
        f'if [ "$1" = "add" ]; then\n'
        f'  echo "$@" >> "{add_log}"\n'
        '  for arg in "$@"; do\n'
        '    case "$arg" in\n'
        "      --all | -A | -.) echo 'refusing: stage explicit paths only' >&2; exit 1 ;;\n"
        "    esac\n"
        "  done\n"
        "fi\n"
        f'exec "{real_git}" "$@"\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stub_dir}{os.pathsep}{os.environ['PATH']}")
    (work / "tests" / "conftest.py").write_text("# interrupted\n", encoding="utf-8")
    result = salvage_leftovers(context(work), PLAN_PREFIX)
    assert result.files == ["tests/conftest.py"]
    calls = [call.split() for call in add_log.read_text(encoding="utf-8").splitlines()]
    assert calls
    assert all(not {"--all", "-A", "."} & set(call) for call in calls)
    staging = [call for call in calls if ":(literal)tests/conftest.py" in call]
    assert len(staging) == 1
    assert f":(exclude,literal){LEDGER}" in staging[0]
