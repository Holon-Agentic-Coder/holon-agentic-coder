from __future__ import annotations

import ast
import importlib
from pathlib import Path

import pytest
import sandbox_executor.cli.commands as cli_commands
import sandbox_executor.cli.commands.discovery as cli_discovery
import sandbox_executor.entrypoint.executor as executor_pkg
import sandbox_executor.runners as runners_pkg
import sandbox_executor.runners.registry as runners_registry
import sandbox_executor.runners.spec as runners_spec

PACKAGE_DIR = Path(__file__).resolve().parent.parent / "src" / "sandbox_executor"

# why: bounded transitional exceptions for existing forwarding/spec surfaces; no new __init__.py may be added here
TRANSITIONAL_EXCEPTIONS = frozenset({"flow/__init__.py"})


def _is_all_assignment(node: ast.stmt) -> bool:
    if isinstance(node, ast.Assign):
        return len(node.targets) == 1 and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "__all__"
    if isinstance(node, ast.AnnAssign):
        return isinstance(node.target, ast.Name) and node.target.id == "__all__"
    return False


def _is_allowed_init_statement(node: ast.stmt) -> bool:
    return isinstance(node, (ast.Import, ast.ImportFrom)) or _is_all_assignment(node)


def _forbidden_statements(source: str) -> list[str]:
    tree = ast.parse(source)
    return [f"line {node.lineno}: {type(node).__name__}" for node in tree.body if not _is_allowed_init_statement(node)]


def test_init_modules_contain_only_reexports_and_all() -> None:
    violations: dict[str, list[str]] = {}
    for init_path in sorted(PACKAGE_DIR.rglob("__init__.py")):
        rel = init_path.relative_to(PACKAGE_DIR).as_posix()
        if rel in TRANSITIONAL_EXCEPTIONS:
            continue
        found = _forbidden_statements(init_path.read_text(encoding="utf-8"))
        if found:
            violations[rel] = found

    assert violations == {}


def test_transitional_exceptions_exist() -> None:
    missing = [rel for rel in sorted(TRANSITIONAL_EXCEPTIONS) if not (PACKAGE_DIR / rel).is_file()]
    assert missing == []


@pytest.mark.parametrize(
    ("source", "expected_node"),
    [
        ("def helper() -> None:\n    pass\n", "FunctionDef"),
        ("async def helper() -> None:\n    pass\n", "AsyncFunctionDef"),
        ("class Thing:\n    pass\n", "ClassDef"),
        ("VALUE = 1\n", "Assign"),
        ("VALUE: int = 1\n", "AnnAssign"),
        ("if True:\n    pass\n", "If"),
    ],
)
def test_forbidden_statements_rejects_init_logic(source: str, expected_node: str) -> None:
    found = _forbidden_statements(source)
    assert found == [f"line 1: {expected_node}"]


def test_forbidden_statements_accepts_reexports_and_all() -> None:
    source = (
        "from __future__ import annotations\n"
        "import os as os\n"
        "from pathlib import Path as Path\n"
        '__all__ = ["Path", "os"]\n'
        '__all__: list[str] = ["Path", "os"]\n'
    )
    assert _forbidden_statements(source) == []


def test_cli_commands_reexport_identity() -> None:
    assert cli_commands.discover is cli_discovery.discover
    assert len(cli_commands.discover()) > 0


def test_executor_main_reexport_identity() -> None:
    executor_main = importlib.import_module("sandbox_executor.entrypoint.executor.main")
    assert executor_pkg.main is executor_main.main
    assert executor_pkg.OVER_BUDGET_EXIT_CODE == executor_main.OVER_BUDGET_EXIT_CODE
    assert executor_pkg.EXECUTOR_GIT_EMAIL == executor_main.EXECUTOR_GIT_EMAIL
    assert executor_pkg.EXECUTOR_GIT_NAME == executor_main.EXECUTOR_GIT_NAME
    assert executor_pkg.EXECUTIONS_LEDGER_REL == executor_main.EXECUTIONS_LEDGER_REL


def test_executor_seams_reexport_identity() -> None:
    seams = importlib.import_module("sandbox_executor.entrypoint.executor.seams")
    commands = importlib.import_module("sandbox_executor.entrypoint.executor.commands")
    assert executor_pkg.OVER_BUDGET_EXIT_CODE is seams.OVER_BUDGET_EXIT_CODE
    assert executor_pkg.run_cmd is seams.run_cmd is commands.run_cmd
    assert executor_pkg._get_local_safe_directories is seams._get_local_safe_directories
    assert commands._get_local_safe_directories is seams._get_local_safe_directories


def test_runners_reexport_identity() -> None:
    assert runners_pkg.RUNNER_SPECS is runners_registry.RUNNER_SPECS
    assert runners_pkg.runner_spec_for is runners_registry.runner_spec_for
    assert runners_pkg.VALID_EFFORT_LEVELS is runners_spec.VALID_EFFORT_LEVELS
    assert runners_pkg.ModelCapability is runners_spec.ModelCapability
    assert runners_pkg.RunnerSpec is runners_spec.RunnerSpec
    assert runners_pkg.SessionMountSpec is runners_spec.SessionMountSpec
    assert set(runners_pkg.__all__) == {
        "RUNNER_SPECS",
        "VALID_EFFORT_LEVELS",
        "ModelCapability",
        "RunnerSpec",
        "SessionMountSpec",
        "runner_spec_for",
    }
