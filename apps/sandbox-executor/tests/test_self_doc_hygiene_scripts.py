from __future__ import annotations

import ast
import importlib
from pathlib import Path

import pytest

from tests.self_doc_scanner import (
    find_disallowed_comments,
    find_docstrings_and_string_statements,
)

SCRIPTS_DIR = Path(__file__).resolve().parents[3] / "scripts"
BUDGET_CONFIG_SCRIPT = SCRIPTS_DIR / "module_budget_config.py"

GOVERNED_SCRIPTS: tuple[str, ...] = (
    "migrate_plan_layout.py",
    "prune_kb_single_flow_failures.py",
    "pre_commit_check.py",
    "check_module_budgets.py",
    "module_budget_config.py",
    "normalise_ledgers.py",
    "module_budget_freeze.py",
)

SHEBANG_SCRIPTS: tuple[str, ...] = (
    "migrate_plan_layout.py",
    "prune_kb_single_flow_failures.py",
    "pre_commit_check.py",
    "check_module_budgets.py",
    "normalise_ledgers.py",
)

CLI_DESCRIPTIONS: dict[str, str] = {
    "migrate_plan_layout": (
        "One-off, repeatable migration of ``plans/`` to the ``plans/{intent}/`` layout "
        "(intent ``I-1794976491-shortref``)."
    ),
    "normalise_ledgers": (
        "Sort the canonical ledgers by ``created_at`` and spell every ``created_at`` in the canonical UTC ``Z`` form."
    ),
    "prune_kb_single_flow_failures": (
        "One-off, repeatable clean-up of single-flow review chatter in ``holon-knowledge/kb/failure_modes/``."
    ),
}


def _reads_module_doc(source: str) -> bool:
    return any(
        (isinstance(node, ast.Name) and node.id == "__doc__")
        or (isinstance(node, ast.Attribute) and node.attr == "__doc__")
        for node in ast.walk(ast.parse(source))
    )


@pytest.mark.parametrize("filename", GOVERNED_SCRIPTS)
def test_governed_script_exists(filename: str) -> None:
    assert (SCRIPTS_DIR / filename).is_file(), f"Missing governed script: {filename}"


@pytest.mark.parametrize("filename", GOVERNED_SCRIPTS)
def test_governed_script_has_no_docstrings_or_string_statements(filename: str) -> None:
    findings = find_docstrings_and_string_statements((SCRIPTS_DIR / filename).read_text(encoding="utf-8"))
    assert findings == [], f"{filename} contains docstrings or string statements: {findings}"


@pytest.mark.parametrize("filename", GOVERNED_SCRIPTS)
def test_governed_script_has_no_disallowed_comments(filename: str) -> None:
    findings = find_disallowed_comments((SCRIPTS_DIR / filename).read_text(encoding="utf-8"), allow_why=True)
    assert findings == [], f"{filename} contains non-allowlisted comments: {findings}"


@pytest.mark.parametrize("filename", SHEBANG_SCRIPTS)
def test_governed_script_keeps_shebang(filename: str) -> None:
    assert (SCRIPTS_DIR / filename).read_text(encoding="utf-8").splitlines()[0] == "#!/usr/bin/env python3"


@pytest.mark.parametrize("module", CLI_DESCRIPTIONS)
def test_cli_description_no_longer_reads_module_doc(module: str) -> None:
    assert not _reads_module_doc((SCRIPTS_DIR / f"{module}.py").read_text(encoding="utf-8"))


@pytest.mark.parametrize(("module", "description"), CLI_DESCRIPTIONS.items())
def test_cli_help_shows_unchanged_description(
    module: str, description: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("COLUMNS", "1000")
    main = importlib.import_module(f"scripts.{module}").main
    with pytest.raises(SystemExit) as exit_info:
        main(["--help"])
    assert exit_info.value.code == 0
    assert description in capsys.readouterr().out.splitlines()


def test_inserted_docstring_fails_script_check() -> None:
    mutated = '"""Inserted module docstring."""\n' + BUDGET_CONFIG_SCRIPT.read_text(encoding="utf-8")
    assert find_docstrings_and_string_statements(mutated) == [(1, "docstring:<module>")]


def test_inserted_prose_comment_fails_script_check() -> None:
    mutated = BUDGET_CONFIG_SCRIPT.read_text(encoding="utf-8") + "# Explain what this script does.\n"
    assert find_disallowed_comments(mutated, allow_why=True) == [
        (len(mutated.splitlines()), "# Explain what this script does.")
    ]


def test_inserted_why_comment_passes_script_check() -> None:
    mutated = BUDGET_CONFIG_SCRIPT.read_text(encoding="utf-8") + "# why: runner uses system python3\n"
    assert find_disallowed_comments(mutated, allow_why=True) == []
