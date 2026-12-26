from __future__ import annotations

import ast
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

from tests.broad_except_sweep import (
    PACKAGE_DIR,
    SENTINEL,
    assert_class_only_record,
    called_name,
    first_statement_after_imports,
    function_named,
    result_with_only_warning,
)
from tests.test_broad_except_cause_logged_b3 import (
    HANDLED_HANDLER_SOURCES,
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
    ("flow/review/resolver.py", "_dispatch_review_resolver", "_logged_resolver_dispatch_failure"),
    ("flow/review/resolver.py", "_run_resolver_pass", "_logged_resolver_run_failure"),
    ("flow/review/loop_iteration.py", "_attempt_pr_create", "_logged_pr_creation_failure"),
)

HELPER_LOGGER = "sandbox_executor.flow.review.swallowed_review_failure"
PLAN_BRANCH = "I-1-parent/P-2-agent-model/_"
EXECUTION_BRANCH = "I-1-parent/P-2-agent-model/E-3-run/_"
TARGET = ReviewTarget(raw="feature", head_branch="feature", head_sha="a" * 40)
NO_FINDINGS = resolver.ResolverInput(findings=())


def _first_call(handler: ast.ExceptHandler) -> ast.Call | None:
    first = first_statement_after_imports(handler)
    if not isinstance(first, ast.Expr | ast.Return) or not isinstance(first.value, ast.Call):
        return None
    return first.value


def _called_helper(handler: ast.ExceptHandler) -> str:
    call = _first_call(handler)
    return called_name(call) if call is not None and not call.keywords else ""


@pytest.mark.parametrize("module", SCOPED_MODULES + EARLIER_B3 + EARLIER_B4)
def test_module_logs_the_cause_of_every_broad_handler(module: str) -> None:
    source = (PACKAGE_DIR / module).read_text(encoding="utf-8")
    assert unlogged_cause_line_numbers(source) == [], f"{module}: offenders remain"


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


@pytest.mark.parametrize(("module", "function_name", "helper_name"), CALL_SITES)
def test_handler_logs_its_operation_and_bound_exception_first(
    module: str, function_name: str, helper_name: str
) -> None:
    function = function_named(module, function_name)
    handlers = [
        handler
        for handler in ast.walk(function)
        if isinstance(handler, ast.ExceptHandler) and _called_helper(handler) == helper_name
    ]
    assert len(handlers) == 1
    handler = handlers[0]
    assert isinstance(handler.type, ast.Name) and handler.type.id == "Exception"
    call = _first_call(handler)
    assert call is not None
    exception_argument = call.args[-1]
    assert isinstance(exception_argument, ast.Name)
    assert handler.name is not None
    assert exception_argument.id == handler.name


def _context(tmp_path: Path) -> FlowContext:
    return FlowContext(
        target_worktree=str(tmp_path),
        plan_branch=PLAN_BRANCH,
        execution_branch=EXECUTION_BRANCH,
        dry_run=True,
        token_reduce=False,
    )


def _raising_dispatch(*args: Any, **kwargs: Any) -> Any:
    raise RuntimeError(SENTINEL)


def _empty_payload(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return {}


def _failing_resolver_fn(**kwargs: Any) -> Any:
    raise RuntimeError(SENTINEL)


def _failing_pr_create(*args: Any, **kwargs: Any) -> Any:
    raise RuntimeError(SENTINEL)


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
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(resolver, "_build_resolver_container_payload", _empty_payload)
    monkeypatch.setattr(resolver, "_dispatch_role", _raising_dispatch)

    outcome, record = result_with_only_warning(
        caplog, HELPER_LOGGER, lambda: resolver._dispatch_review_resolver(_context(tmp_path), TARGET, 1, NO_FINDINGS)
    )

    assert outcome.pushed is False
    assert outcome.lint_passed is False
    assert outcome.tests_passed is False
    assert outcome.error == f"Resolver container dispatch failed: {redact_agent_secrets(SENTINEL)}"
    assert_class_only_record(
        record, "resolver container dispatch failed (RuntimeError)", ("resolver container dispatch", "RuntimeError")
    )


def test_resolver_run_failure_logs_the_class_and_keeps_the_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    outcome, record = result_with_only_warning(
        caplog,
        HELPER_LOGGER,
        lambda: resolver._run_resolver_pass(_context(tmp_path), TARGET, 1, NO_FINDINGS, _failing_resolver_fn),
    )

    assert outcome.pushed is False
    assert outcome.error == f"Resolver failed: {redact_agent_secrets(SENTINEL)}"
    assert_class_only_record(record, "resolver run failed (RuntimeError)", ("resolver run", "RuntimeError"))


def test_pull_request_creation_failure_logs_the_class_and_keeps_the_error_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(loop_iteration, "create_or_update_pr", _failing_pr_create)

    result, record = result_with_only_warning(
        caplog, HELPER_LOGGER, lambda: loop_iteration._attempt_pr_create(_pr_runtime(tmp_path))
    )

    assert result == raised_pr_result(RuntimeError(SENTINEL))
    assert result["success"] is False
    assert result["action"] == "error"
    assert_class_only_record(
        record, "pull request creation failed (RuntimeError)", ("pull request creation", "RuntimeError")
    )
