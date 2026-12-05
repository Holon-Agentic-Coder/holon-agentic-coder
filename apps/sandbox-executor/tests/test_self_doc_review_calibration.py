from __future__ import annotations

from pathlib import Path

import pytest

from tests.self_doc_scanner import (
    count_lines,
    find_disallowed_comments,
    find_docstrings_and_string_statements,
)

SOURCE_ROOT = Path(__file__).resolve().parents[1] / "src" / "sandbox_executor"

GOVERNED_MODULES: tuple[str, ...] = (
    "calibration/generate.py",
    "calibration/report.py",
    "flow/review/ensemble.py",
    "flow/review/proxy_env.py",
    "flow/review/records.py",
    "flow/review/rejected_attempt_record.py",
    "flow/review/rejected_patch_host.py",
    "flow/review/resolver.py",
    "flow/review/sync_points.py",
    "flow/review/verdict.py",
    "flow/review/workspace.py",
)

MUTATED_MODULE = "flow/review/records.py"


@pytest.mark.parametrize("relative_path", GOVERNED_MODULES)
def test_governed_module_exists(relative_path: str) -> None:
    assert (SOURCE_ROOT / relative_path).is_file(), f"Missing governed module: {relative_path}"


@pytest.mark.parametrize("relative_path", GOVERNED_MODULES)
def test_governed_module_has_no_docstrings_or_string_statements(relative_path: str) -> None:
    source = (SOURCE_ROOT / relative_path).read_text(encoding="utf-8")
    findings = find_docstrings_and_string_statements(source)
    assert findings == [], f"{relative_path} contains docstrings or string statements: {findings}"


@pytest.mark.parametrize("relative_path", GOVERNED_MODULES)
def test_governed_module_has_no_disallowed_comments(relative_path: str) -> None:
    source = (SOURCE_ROOT / relative_path).read_text(encoding="utf-8")
    findings = find_disallowed_comments(source, allow_why=True)
    assert findings == [], f"{relative_path} contains non-allowlisted comments: {findings}"


def test_inserted_docstring_fails_module_check() -> None:
    source = (SOURCE_ROOT / MUTATED_MODULE).read_text(encoding="utf-8")
    mutated = '"""Inserted module docstring."""\n' + source
    assert find_docstrings_and_string_statements(mutated) == [(1, "docstring:<module>")]


def test_inserted_prose_comment_fails_module_check() -> None:
    source = (SOURCE_ROOT / MUTATED_MODULE).read_text(encoding="utf-8")
    mutated = source + "# Explain what this module does.\n"
    assert find_disallowed_comments(mutated, allow_why=True) == [
        (count_lines(mutated), "# Explain what this module does.")
    ]


def test_inserted_why_comment_passes_module_check() -> None:
    source = (SOURCE_ROOT / MUTATED_MODULE).read_text(encoding="utf-8")
    mutated = source + "# why: the ledger writer redacts every string again\n"
    assert find_disallowed_comments(mutated, allow_why=True) == []
