from __future__ import annotations

from pathlib import Path

import pytest

from scripts.self_explaining_comments import find_comments_and_docstrings

SCRIPTS_DIR = Path(__file__).resolve().parents[3] / "scripts"

GOVERNED_SCRIPTS: tuple[str, ...] = (
    "ci_bookkeeping_api.py",
    "ci_merge_push_gate.py",
    "ci_bookkeeping_chain.py",
    "ci_bookkeeping_gate.py",
    "ci_main_push_gate.py",
    "macos_relevance.py",
    "ci_merge_push_imports.py",
    "macos_relevance_git.py",
    "macos_relevance_rules.py",
    "macos_relevance_judgement.py",
    "ci_durations_api.py",
    "ci_durations.py",
    "ci_durations_html.py",
    "ci_main_push_superseded.py",
    "macos_relevance_patterns.py",
    "check_ci_runtime_budget.py",
)

SHEBANG_SCRIPTS: tuple[str, ...] = (
    "ci_bookkeeping_gate.py",
    "macos_relevance.py",
    "ci_durations.py",
    "check_ci_runtime_budget.py",
)

MUTATED_SCRIPT = "ci_main_push_superseded.py"


def findings_of(filename: str, source: str) -> list[tuple[int, str]]:
    findings = find_comments_and_docstrings(f"scripts/{filename}", source)
    return [(finding.first_line, finding.kind) for finding in findings]


@pytest.mark.parametrize("filename", GOVERNED_SCRIPTS)
def test_governed_script_exists(filename: str) -> None:
    assert (SCRIPTS_DIR / filename).is_file(), f"Missing governed script: {filename}"


@pytest.mark.parametrize("filename", GOVERNED_SCRIPTS)
def test_governed_script_has_no_docstrings_or_prose_comments(filename: str) -> None:
    findings = findings_of(filename, (SCRIPTS_DIR / filename).read_text(encoding="utf-8"))
    assert findings == [], f"{filename} contains docstrings or non-allowlisted comments: {findings}"


@pytest.mark.parametrize("filename", SHEBANG_SCRIPTS)
def test_governed_cli_script_keeps_shebang(filename: str) -> None:
    assert (SCRIPTS_DIR / filename).read_text(encoding="utf-8").splitlines()[0] == "#!/usr/bin/env python3"


def test_inserted_module_docstring_is_reported() -> None:
    mutated = '"""Inserted module docstring."""\n' + (SCRIPTS_DIR / MUTATED_SCRIPT).read_text(encoding="utf-8")
    assert findings_of(MUTATED_SCRIPT, mutated) == [(1, "module docstring")]


def test_inserted_prose_comment_is_reported() -> None:
    source = (SCRIPTS_DIR / MUTATED_SCRIPT).read_text(encoding="utf-8")
    mutated = source + "# Explain what this script does.\n"
    assert findings_of(MUTATED_SCRIPT, mutated) == [(len(mutated.splitlines()), "comment")]


def test_inserted_why_comment_is_allowed() -> None:
    mutated = (SCRIPTS_DIR / MUTATED_SCRIPT).read_text(encoding="utf-8") + "# why: the runner uses its own python3\n"
    assert findings_of(MUTATED_SCRIPT, mutated) == []
