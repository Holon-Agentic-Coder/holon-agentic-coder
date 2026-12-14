import subprocess
from pathlib import Path

import pytest

from scripts import check_self_explaining

CLEAN_MODULE = "VALUE = 1\n"
DIRTY_MODULE = '"""Docstring."""\n# prose comment\nVALUE = 1\n'


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def tracked_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "tree"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "module.py").write_text(CLEAN_MODULE, encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "clean tree")
    return repo


def commit_all(repo: Path, message: str) -> None:
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", message)


@pytest.mark.parametrize("directory", ["docs", "plans", "executions", "holon-knowledge"])
def test_all_mode_skips_excluded_directories(tracked_repo: Path, directory: str):
    excluded = tracked_repo / directory / "module.py"
    excluded.parent.mkdir(parents=True, exist_ok=True)
    excluded.write_text(DIRTY_MODULE, encoding="utf-8")
    commit_all(tracked_repo, f"add {directory} note")
    assert check_self_explaining.main(["--root", str(tracked_repo), "--all"]) == 0


def test_all_mode_ignores_untracked_files(tracked_repo: Path):
    (tracked_repo / "untracked.py").write_text(DIRTY_MODULE, encoding="utf-8")
    assert check_self_explaining.main(["--root", str(tracked_repo), "--all"]) == 0


def test_all_mode_skips_submodule_gitlinks(tracked_repo: Path):
    nested = tracked_repo / "nested"
    nested.mkdir()
    git(nested, "init", "-q", "-b", "main")
    (nested / "module.py").write_text(DIRTY_MODULE, encoding="utf-8")
    git(nested, "add", ".")
    git(nested, "commit", "-q", "-m", "nested content")
    commit_all(tracked_repo, "record nested gitlink")
    assert "160000" in git_stdout(tracked_repo, "ls-files", "--stage", "nested")
    assert check_self_explaining.main(["--root", str(tracked_repo), "--all"]) == 0


def test_all_mode_scans_tracked_python_shell_makefile_dockerfile_yaml_and_toml(tracked_repo: Path, capsys):
    for name, text in {
        "run.sh": "#!/usr/bin/env bash\n# explains\n",
        "Makefile": "# explains\nall:\n\t@echo done\n",
        "Dockerfile": "# explains\nFROM python:3.13\n",
        "workflow.yml": "# explains\nname: ci\n",
        "settings.toml": "# explains\nkey = 1\n",
        "module.py": "# explains\nVALUE = 1\n",
    }.items():
        (tracked_repo / name).write_text(text, encoding="utf-8")
    commit_all(tracked_repo, "add dirty files in every language")
    assert check_self_explaining.main(["--root", str(tracked_repo), "--all"]) == 1
    err = capsys.readouterr().err
    assert "run.sh:2: comment (" in err
    assert "Makefile:1: comment (" in err
    assert "Dockerfile:1: comment (" in err
    assert "workflow.yml:1: comment (" in err
    assert "settings.toml:1: comment (" in err
    assert "module.py:1: comment (" in err
    assert err.rstrip().endswith("6 docstring(s) or comment(s) found.")


def test_all_mode_posts_step_summary_counts(tracked_repo: Path, tmp_path: Path, monkeypatch):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert check_self_explaining.main(["--root", str(tracked_repo), "--all"]) == 0
    assert "Status: passed" in summary.read_text(encoding="utf-8")
    (tracked_repo / "dirty.py").write_text(DIRTY_MODULE, encoding="utf-8")
    commit_all(tracked_repo, "add dirty module")
    assert check_self_explaining.main(["--root", str(tracked_repo), "--all"]) == 1
    text = summary.read_text(encoding="utf-8")
    assert "Status: failed" in text
    assert "| Tracked files scanned | 2 |" in text
    assert "| Docstrings found | 1 |" in text
    assert "| Comments found | 1 |" in text
    assert "Removed" not in text


def git_stdout(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout
