from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from sandbox_executor import calibration_format
from sandbox_executor.prettier_config_guard import (
    NO_CONFIG_FLAG,
    NO_EDITORCONFIG_FLAG,
    config_isolation_flags,
    group_files_by_isolation_flags,
    has_own_editorconfig,
    has_own_prettier_config,
)

from tests.process_helpers import checked_git

FULLY_ISOLATED = (NO_CONFIG_FLAG, NO_EDITORCONFIG_FLAG)
STRICT_PARENT_CONFIG = {"proseWrap": "always", "printWidth": 20}
LONG_LINE_MARKDOWN = "This is a fairly long line of markdown text that exceeds twenty columns.\n"
INSTALLED_PRETTIER = shutil.which("prettier")
requires_prettier = pytest.mark.skipif(INSTALLED_PRETTIER is None, reason="no prettier binary is installed")


@pytest.fixture
def target(tmp_path: Path) -> Path:
    parent = tmp_path / "parent"
    repo = parent / "target"
    repo.mkdir(parents=True)
    (parent / ".prettierrc.json").write_text(json.dumps(STRICT_PARENT_CONFIG), encoding="utf-8")
    return repo


@pytest.fixture
def git_target(target: Path) -> Path:
    checked_git(target, "init", "-q")
    return target


@pytest.fixture
def installed_prettier(monkeypatch: pytest.MonkeyPatch) -> str:
    assert INSTALLED_PRETTIER is not None
    monkeypatch.setattr(calibration_format, "_resolve_prettier_cmd", lambda _target_worktree: (INSTALLED_PRETTIER,))
    return INSTALLED_PRETTIER


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def test_target_below_a_strict_parent_config_without_own_config_is_fully_isolated(git_target):
    assert config_isolation_flags(git_target, "README.md") == FULLY_ISOLATED


@pytest.mark.parametrize(
    ("file_name", "content"),
    [
        (".prettierrc", "proseWrap: always\n"),
        ("prettier.config.mjs", "export default {};\n"),
        ("package.json", json.dumps({"name": "target", "prettier": {"proseWrap": "always"}})),
        ("package.yaml", "name: target\nprettier:\n  proseWrap: always\n"),
    ],
    ids=["prettierrc", "prettier-config", "package-json-key", "package-yaml-key"],
)
def test_own_root_config_is_honoured(git_target, file_name, content):
    _write(git_target / file_name, content)

    assert has_own_prettier_config(git_target, "README.md")
    assert config_isolation_flags(git_target, "README.md") == (NO_EDITORCONFIG_FLAG,)


@pytest.mark.parametrize(
    ("file_name", "content"),
    [
        ("package.json", json.dumps({"name": "target", "devDependencies": {"prettier": "3.10.2"}})),
        ("package.json", "{not json"),
        ("package.json", json.dumps(["prettier"])),
        ("package.yaml", "name: target\nscripts:\n  prettier: prettier --check .\n"),
    ],
    ids=["dependency-only", "unparsable", "not-a-mapping", "nested-yaml-key"],
)
def test_manifest_without_a_top_level_prettier_key_is_not_a_config(git_target, file_name, content):
    _write(git_target / file_name, content)

    assert config_isolation_flags(git_target, "README.md") == FULLY_ISOLATED


def test_subdirectory_config_applies_only_below_it(git_target):
    _write(git_target / "docs" / ".prettierrc.yaml", "proseWrap: always\n")

    assert config_isolation_flags(git_target, "docs/a.md") == (NO_EDITORCONFIG_FLAG,)
    assert config_isolation_flags(git_target, "docs/nested/b.md") == (NO_EDITORCONFIG_FLAG,)
    assert config_isolation_flags(git_target, "README.md") == FULLY_ISOLATED


def test_own_editorconfig_clears_only_the_editorconfig_flag(git_target):
    _write(git_target / ".editorconfig", "root = true\n")

    assert has_own_editorconfig(git_target, "README.md")
    assert config_isolation_flags(git_target, "README.md") == (NO_CONFIG_FLAG,)


def test_absolute_path_inside_the_root_is_judged_by_its_own_config(git_target):
    _write(git_target / ".prettierrc", "{}\n")

    assert config_isolation_flags(git_target, git_target / "docs" / "a.md") == (NO_EDITORCONFIG_FLAG,)


@pytest.mark.parametrize("outside", ["../README.md", "/elsewhere/README.md"], ids=["relative", "absolute"])
def test_file_outside_the_root_is_fully_isolated(target, outside):
    _write(target.parent / ".editorconfig", "root = true\n")

    assert config_isolation_flags(target, outside) == FULLY_ISOLATED


def test_grouping_keeps_input_order_within_and_across_groups(git_target):
    _write(git_target / "docs" / ".prettierrc", "{}\n")

    groups = group_files_by_isolation_flags(git_target, ["README.md", "docs/a.md", "CHANGES.md", "docs/b.md"])

    assert list(groups.items()) == [
        (FULLY_ISOLATED, ["README.md", "CHANGES.md"]),
        ((NO_EDITORCONFIG_FLAG,), ["docs/a.md", "docs/b.md"]),
    ]


@requires_prettier
@pytest.mark.usefixtures("installed_prettier")
def test_real_prettier_leaves_a_passing_file_below_a_strict_parent_unchanged(git_target):
    notes = _write(git_target / "notes.md", LONG_LINE_MARKDOWN)

    assert calibration_format.repository_prettier_failure("notes.md", str(git_target)) is None
    assert notes.read_text(encoding="utf-8") == LONG_LINE_MARKDOWN


@requires_prettier
@pytest.mark.usefixtures("installed_prettier")
def test_real_prettier_still_repairs_a_really_unformatted_file(git_target):
    notes = _write(git_target / "notes.md", "*   item\n")

    assert calibration_format.repository_prettier_failure("notes.md", str(git_target)) is None
    assert notes.read_text(encoding="utf-8") == "- item\n"


@requires_prettier
@pytest.mark.usefixtures("installed_prettier")
def test_real_prettier_formats_by_the_own_root_config(git_target):
    _write(git_target / ".prettierrc.json", json.dumps({"proseWrap": "always", "printWidth": 40}))
    notes = _write(git_target / "notes.md", LONG_LINE_MARKDOWN)

    assert calibration_format.repository_prettier_failure("notes.md", str(git_target)) is None
    assert all(len(line) <= 40 for line in notes.read_text(encoding="utf-8").splitlines())
    assert notes.read_text(encoding="utf-8") != LONG_LINE_MARKDOWN


@requires_prettier
@pytest.mark.usefixtures("installed_prettier")
def test_real_prettier_ignores_a_parent_editorconfig_outside_a_git_root(tmp_path):
    repo = tmp_path / "parent" / "target"
    _write(tmp_path / "parent" / ".editorconfig", "[*]\nmax_line_length = 20\n")
    _write(repo / ".prettierrc", json.dumps({"proseWrap": "always"}))
    notes = _write(repo / "notes.md", LONG_LINE_MARKDOWN)

    assert calibration_format.repository_prettier_failure("notes.md", str(repo)) is None
    assert notes.read_text(encoding="utf-8") == LONG_LINE_MARKDOWN


@requires_prettier
@pytest.mark.usefixtures("installed_prettier")
def test_real_prettier_keeps_skipping_an_ignored_file_passed_explicitly(git_target):
    _write(git_target / ".prettierignore", "ignored.md\n")
    ignored = _write(git_target / "ignored.md", "*   item\n")

    assert calibration_format.repository_prettier_failure("ignored.md", str(git_target)) is None
    assert ignored.read_text(encoding="utf-8") == "*   item\n"
