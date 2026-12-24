from __future__ import annotations

import pytest
from sandbox_executor.orchestration.flow_scope_match import (
    HOLDS_EVERY_FILE,
    entries_overlap,
    scope_holds,
    scope_overlap,
)


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("src/pkg/", "src/pkg/"),
        ("src/*.py", "src/*.py"),
        ("src/pkg/", "src/pkg/a.py"),
        ("src/pkg", "src/pkg/a.py"),
        ("src/pkg", "src/pkg/"),
        ("./src/pkg/a.py", "src/pkg/a.py"),
        ("src/*.py", "src/a.py"),
        ("src/**/*.py", "src/pkg/deep/a.py"),
        ("src/*.py", "src/*a.py"),
        ("src/pkg/*.py", "src/**"),
        ("src/pkg/*.py", "src/"),
        ("src/*.py", "src/pkg/"),
        ("src/pkg/*.py", "src/pkg"),
        ("pkg.d/*.py", "pkg.d"),
        ("**/*.md", "docs/readme.md"),
        ("**/*.md", "docs/"),
        ("**/*.md", "src/*.py"),
        (HOLDS_EVERY_FILE, "anything/at/all.txt"),
    ],
)
def test_entries_that_overlap(left: str, right: str) -> None:
    assert entries_overlap(left, right)
    assert entries_overlap(right, left)


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("src/a.py", "src/b.py"),
        ("src/pkg", "src/pkgx.py"),
        ("src/pkg/", "src/pkgx/a.py"),
        ("src/*.py", "docs/a.py"),
        ("src/*.py", "src/readme.md"),
        ("src/pkg/*.py", "docs/"),
        ("src/pkg/*.py", "src/other/*.py"),
        ("**/x.py", "docs/readme.md"),
        ("*.md", "src/a.py"),
        ("", "src/a.py"),
    ],
)
def test_entries_that_do_not_overlap(left: str, right: str) -> None:
    assert not entries_overlap(left, right)
    assert not entries_overlap(right, left)


def test_scope_overlap_names_the_covered_files() -> None:
    assert scope_overlap(["src/pkg/a.py", "docs/x.md"], ["src/pkg/", "tests/t.py"]) == ["src/pkg/a.py"]


def test_scope_overlap_of_directory_and_glob_entries_names_the_entries() -> None:
    assert scope_overlap(["src/pkg/*.py"], ["src/", "docs/"]) == ["src/", "src/pkg/*.py"]


def test_scope_overlap_of_disjoint_scopes_is_empty() -> None:
    assert scope_overlap(["src/a.py"], ["src/b.py", "docs/"]) == []


def test_scope_holds_a_file_covered_by_a_held_directory_or_glob() -> None:
    assert scope_holds(frozenset({"src/pkg/"}), ("src/pkg/a.py",))
    assert scope_holds(frozenset({"docs/*.md"}), ("README.md", "docs/a.md"))
    assert not scope_holds(frozenset({"src/pkg/", "docs/*.md"}), ("src/other.py", "docs/a.txt"))
    assert not scope_holds(frozenset(), ("src/a.py",))
