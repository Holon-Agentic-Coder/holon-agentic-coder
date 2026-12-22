from __future__ import annotations

import ast
import logging
from collections.abc import Callable
from pathlib import Path

import pytest

PACKAGE_DIR = Path(__file__).resolve().parents[1] / "src" / "sandbox_executor"
SENTINEL = "SENTINEL-CREDENTIAL-SHOULD-NEVER-BE-LOGGED"


def called_name(call: ast.Call) -> str:
    func = call.func
    if isinstance(func, ast.Attribute):
        return func.attr
    return func.id if isinstance(func, ast.Name) else ""


def function_named(module: str, name: str) -> ast.FunctionDef:
    tree = ast.parse((PACKAGE_DIR / module).read_text(encoding="utf-8"))
    functions = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == name]
    assert len(functions) == 1, f"expected one function named {name}"
    return functions[0]


def first_statement_after_imports(handler: ast.ExceptHandler) -> ast.stmt:
    statements = [node for node in handler.body if not isinstance(node, ast.Import | ast.ImportFrom)]
    assert statements, f"the handler on line {handler.lineno} only imports"
    return statements[0]


def assert_class_only_record(record: logging.LogRecord, message: str, args: tuple[str, ...]) -> None:
    assert record.levelno == logging.WARNING
    assert record.getMessage() == message
    assert record.args == args
    assert record.exc_info is None
    assert record.stack_info is None


def result_with_only_warning[T](
    caplog: pytest.LogCaptureFixture, logger_name: str, run: Callable[[], T]
) -> tuple[T, logging.LogRecord]:
    caplog.set_level(logging.WARNING)
    caplog.set_level(logging.WARNING, logger=logger_name)
    result = run()
    records = [record for record in caplog.records if record.name.startswith("sandbox_executor.")]
    assert [record.name for record in records] == [logger_name]
    assert SENTINEL not in caplog.text
    return result, records[0]
