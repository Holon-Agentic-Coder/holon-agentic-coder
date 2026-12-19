from __future__ import annotations

import ast
import logging
import types
from pathlib import Path
from typing import Any

import pytest
import sandbox_executor.flow.review.loop_iteration as loop_iteration
import sandbox_executor.flow.review.resolver as resolver
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.review_pr_open import raised_pr_result
from sandbox_executor.review_target import ReviewTarget

from tests.test_broad_except_cause_logged_b3 import (
    HANDLED_HANDLER_SOURCES,
    PACKAGE_DIR,
    SILENT_HANDLER_SOURCES,
    unlogged_cause_line_numbers,
)
from tests.test_broad_except_cause_logged_b3 import (
    SCOPED_MODULES as EARLIER_B3,
)
from tests.test_broad_except_cause_logged_b4 import (
    SCOPED_MODULES as EARLIER_B4,
)

SCOPED_MODULES = ("flow/review/resolver.py", "flow/review/loop_iteration.py")

CALL_SITES = (
    ("flow/review/resolver.py", "_dispatch_review_resolver", "resolver container dispatch"),
    ("flow/review/resolver.py", "_run_resolver_pass", "resolver run"),
    ("flow/review/loop_iteration.py", "_attempt_pr_create", "pull request creation"),
)

HELPER_NAME = "_log_swallowed_review_failure"
HELPER_LOGGER = "sandbox_executor.flow.review.swallowed_review_failure"
SENTINEL = "SENTINEL-CREDENTIAL-SHOULD-NEVER-BE-LOGGED"
PLAN_BRANCH = "I-1-parent/P-2-agent-model/_"
EXECUTION_BRANCH = "I-1-parent/P-2-agent-model/E-3-run/_"


def _module_source(module: str) -> str:
    return (PACKAGE_DIR / module).read_text(encoding="utf-8")


def _module_tree(module: str) -> ast.Module:
    return ast.parse(_module_source(module))


def _called_name(call: ast.Call) -> str:
    func = call.func
    if isinstance(func, ast.Attribute):
        return func.attr
    return func.id if isinstance(func, ast.Name) else ""


def _function_named(tree: ast.Module, name: str) -> ast.FunctionDef:
    functions = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == name]
    assert len(functions) == 1, f"expected one function named {name}"
    return functions[0]


def _first_statement(handler: ast.ExceptHandler) -> ast.stmt:
    return next(statement for statement in handler.body if not isinstance(statement, ast.Import | ast.ImportFrom))


def _logged_operation(handler: ast.ExceptHandler) -> Any:
    first = _first_statement(handler)
    if not isinstance(first, ast.Expr) or not isinstance(first.value, ast.Call):
        return None
    call = first.value
    if _called_name(call) != HELPER_NAME or len(call.args) != 2 or call.keywords:
        return None
    operation = call.args[0]
    return operation.value if isinstance(operation, ast.Constant) else None


@pytest.mark.parametrize("module", SCOPED_MODULES + EARLIER_B3 + EARLIER_B4)
def test_module_logs_the_cause_of_every_broad_handler(module: str) -> None:
    assert unlogged_cause_line_numbers(_module_source(module)) == [], f"{module}: offenders remain"


def test_no_unlogged_broad_handler_remains_in_the_package() -> None:
    offenders = {
        str(path.relative_to(PACKAGE_DIR)): unlogged_cause_line_numbers(path.read_text(encoding="utf-8"))
        for path in sorted(PACKAGE_DIR.rglob("*.py"))
    }
    assert {module: lines for module, lines in offenders.items() if lines} == {}


@pytest.mark.parametrize("source", SILENT_HANDLER_SOURCES)
def test_reused_detector_flags_a_handler_that_hides_its_cause(source: str) -> None:
    assert unlogged_cause_line_numbers(source) == [3]


@pytest.mark.parametrize("source", HANDLED_HANDLER_SOURCES)
def test_reused_detector_passes_a_raising_logging_or_narrow_handler(source: str) -> None:
    assert unlogged_cause_line_numbers(source) == []


@pytest.mark.parametrize(("module", "function_name", "operation"), CALL_SITES)
def test_handler_logs_its_operation_and_bound_exception_first(module: str, function_name: str, operation: str) -> None:
    tree = _module_tree(module)
    function = _function_named(tree, function_name)
    handlers = [
        handler
        for handler in ast.walk(function)
        if isinstance(handler, ast.ExceptHandler) and _logged_operation(handler) == operation
    ]
    assert len(handlers) == 1
    handler = handlers[0]
    assert isinstance(handler.type, ast.Name) and handler.type.id == "Exception"
    call = _first_statement(handler).value
    assert isinstance(call, ast.Call)
    exception_argument = call.args[1]
    assert isinstance(exception_argument, ast.Name)
    assert handler.name is not None
    assert exception_argument.id == handler.name


def _capture_helper_warnings(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger=HELPER_LOGGER)


def _helper_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.name == HELPER_LOGGER]


def _assert_class_only_record(record: logging.LogRecord, operation: str) -> None:
    assert record.levelno == logging.WARNING
    assert record.getMessage() == f"{operation} failed (RuntimeError)"
    assert record.args == (operation, "RuntimeError")
    assert record.exc_info is None
    assert record.stack_info is None


def _context(tmp_path: Path) -> FlowContext:
    return FlowContext(
        target_worktree=str(tmp_path),
        plan_branch=PLAN_BRANCH,
        execution_branch=EXECUTION_BRANCH,
        dry_run=True,
        token_reduce=False,
    )


def _target() -> ReviewTarget:
    return ReviewTarget(raw="feature", head_branch="feature", head_sha="a" * 40)


def _raising_dispatch(*args: Any, **kwargs: Any) -> Any:
    raise RuntimeError(SENTINEL)


def _empty_payload(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return {}


def _failing_resolver_fn(**kwargs: Any) -> Any:
    raise RuntimeError(SENTINEL)


def _failing_pr_create(*args: Any, **kwargs: Any) -> Any:
    raise RuntimeError(SENTINEL)


def _resolver_input() -> resolver.ResolverInput:
    return resolver.ResolverInput(findings=())


def _pr_runtime(tmp_path: Path) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        repo_dir=str(tmp_path),
        review_target="feature",
        target_branch="main",
        pr_text=("title", "body"),
        proxy_env={},
        github=None,
        context=types.SimpleNamespace(closing_issue=None, target_worktree=None),
    )


def test_container_dispatch_failure_logs_the_class_and_keeps_the_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _capture_helper_warnings(caplog)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(resolver, "_build_resolver_container_payload", _empty_payload)
    monkeypatch.setattr(resolver, "_dispatch_role", _raising_dispatch)

    outcome = resolver._dispatch_review_resolver(_context(tmp_path), _target(), 1, _resolver_input())

    assert outcome.pushed is False
    assert outcome.lint_passed is False
    assert outcome.tests_passed is False
    assert outcome.error == f"Resolver container dispatch failed: {redact_agent_secrets(SENTINEL)}"
    records = _helper_records(caplog)
    assert len(records) == 1
    _assert_class_only_record(records[0], "resolver container dispatch")
    assert SENTINEL not in caplog.text


def test_resolver_run_failure_logs_the_class_and_keeps_the_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _capture_helper_warnings(caplog)

    outcome = resolver._run_resolver_pass(_context(tmp_path), _target(), 1, _resolver_input(), _failing_resolver_fn)

    assert outcome.pushed is False
    assert outcome.error == f"Resolver failed: {redact_agent_secrets(SENTINEL)}"
    records = _helper_records(caplog)
    assert len(records) == 1
    _assert_class_only_record(records[0], "resolver run")
    assert SENTINEL not in caplog.text


def test_pull_request_creation_failure_logs_the_class_and_keeps_the_error_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _capture_helper_warnings(caplog)
    monkeypatch.setattr(loop_iteration, "create_or_update_pr", _failing_pr_create)

    result = loop_iteration._attempt_pr_create(_pr_runtime(tmp_path))

    assert result == raised_pr_result(RuntimeError(SENTINEL))
    assert result["success"] is False
    assert result["action"] == "error"
    records = _helper_records(caplog)
    assert len(records) == 1
    _assert_class_only_record(records[0], "pull request creation")
    assert SENTINEL not in caplog.text
