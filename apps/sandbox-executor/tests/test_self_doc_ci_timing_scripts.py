from __future__ import annotations

from pathlib import Path

import pytest

from tests.self_doc_scanner import (
    count_lines,
    find_disallowed_comments,
    find_docstrings_and_string_statements,
)

SCRIPTS_DIR = Path(__file__).resolve().parents[3] / "scripts"

GOVERNED_SCRIPTS: tuple[str, ...] = (
    "ci_timing_noise.py",
    "ci_timing_gate.py",
    "ci_durations_collect.py",
    "ci_durations_stats.py",
    "ci_durations_svg.py",
)

TIMING_SCRIPT_LINE_CEILINGS: dict[str, int] = {
    "ci_timing_noise.py": 350,
    "ci_timing_gate.py": 400,
}


@pytest.mark.parametrize("filename", GOVERNED_SCRIPTS)
def test_governed_script_exists(filename: str) -> None:
    assert (SCRIPTS_DIR / filename).is_file(), f"Missing governed script: {filename}"


@pytest.mark.parametrize("filename", GOVERNED_SCRIPTS)
def test_governed_script_has_no_docstrings_or_string_statements(filename: str) -> None:
    source = (SCRIPTS_DIR / filename).read_text(encoding="utf-8")
    findings = find_docstrings_and_string_statements(source)
    assert findings == [], f"{filename} contains docstrings or string statements: {findings}"


@pytest.mark.parametrize("filename", GOVERNED_SCRIPTS)
def test_governed_script_has_no_disallowed_comments(filename: str) -> None:
    source = (SCRIPTS_DIR / filename).read_text(encoding="utf-8")
    findings = find_disallowed_comments(source, allow_why=True)
    assert findings == [], f"{filename} contains non-allowlisted comments: {findings}"


def test_ci_timing_gate_keeps_shebang() -> None:
    source = (SCRIPTS_DIR / "ci_timing_gate.py").read_text(encoding="utf-8")
    assert source.splitlines()[0] == "#!/usr/bin/env python3"


@pytest.mark.parametrize(("filename", "ceiling"), TIMING_SCRIPT_LINE_CEILINGS.items())
def test_timing_scripts_stay_under_line_ceilings(filename: str, ceiling: int) -> None:
    source = (SCRIPTS_DIR / filename).read_text(encoding="utf-8")
    actual = count_lines(source)
    assert actual < ceiling, f"{filename} has {actual} lines; expected < {ceiling}"


def test_inserted_docstring_fails_script_check() -> None:
    source = (SCRIPTS_DIR / "ci_timing_noise.py").read_text(encoding="utf-8")
    mutated = '"""Inserted module docstring."""\n' + source
    assert find_docstrings_and_string_statements(mutated) == [(1, "docstring:<module>")]


def test_inserted_prose_comment_fails_script_check() -> None:
    source = (SCRIPTS_DIR / "ci_timing_noise.py").read_text(encoding="utf-8")
    mutated = source + "# Explain what this script does.\n"
    assert find_disallowed_comments(mutated, allow_why=True) == [
        (count_lines(mutated), "# Explain what this script does.")
    ]


def test_inserted_why_comment_passes_script_check() -> None:
    source = (SCRIPTS_DIR / "ci_timing_noise.py").read_text(encoding="utf-8")
    mutated = source + "# why: runner uses system python3\n"
    assert find_disallowed_comments(mutated, allow_why=True) == []
