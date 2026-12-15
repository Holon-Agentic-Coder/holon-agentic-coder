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


def test_all_mode_scans_tracked_javascript_files(tracked_repo: Path, capsys):
    (tracked_repo / "app.js").write_text("// explains\nconst VALUE = 1;\n", encoding="utf-8")
    commit_all(tracked_repo, "add dirty javascript file")
    assert check_self_explaining.main(["--root", str(tracked_repo), "--all"]) == 1
    assert "app.js:1: comment (" in capsys.readouterr().err


def test_all_mode_scans_html_script_blocks_with_file_line_numbers(tracked_repo: Path, capsys):
    (tracked_repo / "page.html").write_text(
        "<!DOCTYPE html>\n<html>\n<body>\n<script>\n// explains\nlet x = 1;\n</script>\n</body>\n</html>\n",
        encoding="utf-8",
    )
    commit_all(tracked_repo, "add html with inline script comment")
    assert check_self_explaining.main(["--root", str(tracked_repo), "--all"]) == 1
    assert "page.html:5: comment (" in capsys.readouterr().err


def test_all_mode_ignores_html_markup_outside_script_blocks(tracked_repo: Path):
    (tracked_repo / "page.html").write_text(
        "<!-- html comment -->\n<h1>prose</h1>\n",
        encoding="utf-8",
    )
    commit_all(tracked_repo, "add html prose outside scripts")
    assert check_self_explaining.main(["--root", str(tracked_repo), "--all"]) == 0


def test_all_mode_ignores_script_blocks_without_inline_body(tracked_repo: Path):
    (tracked_repo / "page.html").write_text(
        '<script src="app.js"></script>\n',
        encoding="utf-8",
    )
    commit_all(tracked_repo, "add external script reference")
    assert check_self_explaining.main(["--root", str(tracked_repo), "--all"]) == 0


def test_all_mode_scans_script_block_with_data_src_attribute(tracked_repo: Path, capsys):
    (tracked_repo / "page.html").write_text(
        '<script data-src="app.js">\n// explains\n</script>\n',
        encoding="utf-8",
    )
    commit_all(tracked_repo, "add html script block carrying a data-src attribute")
    assert check_self_explaining.main(["--root", str(tracked_repo), "--all"]) == 1
    assert "page.html:2: comment (" in capsys.readouterr().err


def test_all_mode_closes_script_blocks_on_malformed_end_tags(tracked_repo: Path, capsys):
    (tracked_repo / "page.html").write_text(
        "<script>\n// explains\n</script\t\n junk>\n",
        encoding="utf-8",
    )
    commit_all(tracked_repo, "add html script closed by a junk end tag")
    assert check_self_explaining.main(["--root", str(tracked_repo), "--all"]) == 1
    assert "page.html:2: comment (" in capsys.readouterr().err


def test_all_mode_keeps_scanning_after_misnamed_script_end_tag(tracked_repo: Path, capsys):
    (tracked_repo / "page.html").write_text(
        "<script>\nconst x = 1;\n</scriptfoo>\n// explains\n</script>\n",
        encoding="utf-8",
    )
    commit_all(tracked_repo, "add html script closed by a misnamed end tag")
    assert check_self_explaining.main(["--root", str(tracked_repo), "--all"]) == 1
    assert "page.html:4: comment (" in capsys.readouterr().err


def test_all_mode_allows_why_and_eslint_directives_in_javascript_and_html(tracked_repo: Path):
    (tracked_repo / "app.js").write_text(
        "// why: keeps this in one place\n// eslint-disable-next-line no-eval\nconst VALUE = 1;\n",
        encoding="utf-8",
    )
    (tracked_repo / "page.html").write_text(
        "<script>\n// why: keeps this in one place\n// eslint-disable-next-line no-eval\n</script>\n",
        encoding="utf-8",
    )
    commit_all(tracked_repo, "add allowed javascript directives")
    assert check_self_explaining.main(["--root", str(tracked_repo), "--all"]) == 0


def test_all_mode_ignores_string_literals_that_look_like_comments(tracked_repo: Path):
    (tracked_repo / "app.js").write_text(
        'const url = "https://example.com//x";\nconst quote = "// looks like one";\nconst tpl = `// backtick`;\n',
        encoding="utf-8",
    )
    (tracked_repo / "page.html").write_text(
        '<script>\nconst url = "https://example.com//x";\nconst tpl = `// backtick`;\n</script>\n',
        encoding="utf-8",
    )
    commit_all(tracked_repo, "add string literal comment lookalikes")
    assert check_self_explaining.main(["--root", str(tracked_repo), "--all"]) == 0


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
