from __future__ import annotations

import ast
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.child_progress import PROGRESS_KEY
from sandbox_executor.flow.stages import calibrate as calibrate_stage
from sandbox_executor.flow.stages import children as children_stage

from tests.test_broad_except_cause_logged_b3 import (
    HANDLED_HANDLER_SOURCES,
    PACKAGE_DIR,
    SILENT_HANDLER_SOURCES,
    unlogged_cause_line_numbers,
)
from tests.test_broad_except_cause_logged_b3 import (
    SCOPED_MODULES as EARLIER_SWEEP_MODULES,
)

SCOPED_MODULES = ("flow/stages/calibrate.py", "flow/stages/children.py")

CALL_SITES = (
    ("flow/stages/calibrate.py", "_calibrate_execution_branch", "stage 5 calibration"),
    ("flow/stages/children.py", "run_children", "sub-intent loop"),
    ("flow/stages/children.py", "run_children", "progress checkpoint save"),
)

CLASS_ONLY_FORMAT = "%s failed (%s)"
CALIBRATE_LOGGER = "sandbox_executor.flow.stages.calibrate"
CHILDREN_LOGGER = "sandbox_executor.flow.stages.children"
SENTINEL = "SENTINEL-CREDENTIAL-SHOULD-NEVER-BE-LOGGED"
PLAN_BRANCH = "I-1-parent/P-2-agent-model/_"
EXECUTION_BRANCH = "I-1-parent/P-2-agent-model/E-3-run/_"
REDACTED_STAGE_FAILURE = "Calibrate stage failed after 1 attempt(s): redacted; nothing was committed or pushed."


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


def _is_class_only_warning(call: ast.Call) -> bool:
    return (
        _called_name(call) == "warning"
        and len(call.args) == 3
        and not call.keywords
        and isinstance(call.args[0], ast.Constant)
        and call.args[0].value == CLASS_ONLY_FORMAT
        and isinstance(call.args[1], ast.Constant)
    )


def _logged_operation(handler: ast.ExceptHandler) -> Any:
    first = _first_statement(handler)
    if not isinstance(first, ast.Expr) or not isinstance(first.value, ast.Call):
        return None
    call = first.value
    if not _is_class_only_warning(call):
        return None
    operation = call.args[1]
    return operation.value if isinstance(operation, ast.Constant) else None


def _class_only_warning_count(module: str) -> int:
    return sum(
        1 for node in ast.walk(_module_tree(module)) if isinstance(node, ast.Call) and _is_class_only_warning(node)
    )


@pytest.mark.parametrize("module", SCOPED_MODULES + EARLIER_SWEEP_MODULES)
def test_module_logs_the_cause_of_every_broad_handler(module: str) -> None:
    assert unlogged_cause_line_numbers(_module_source(module)) == [], f"{module}: offenders remain"


def test_the_sweep_set_is_the_two_stage_modules_plus_the_earlier_four() -> None:
    assert len(SCOPED_MODULES) == 2
    assert len(EARLIER_SWEEP_MODULES) == 4
    assert tuple(dict.fromkeys(module for module, _, _ in CALL_SITES)) == SCOPED_MODULES
    assert [_class_only_warning_count(module) for module in SCOPED_MODULES] == [1, 2]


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
    class_name_argument = call.args[2]
    assert isinstance(class_name_argument, ast.Attribute) and class_name_argument.attr == "__name__"
    type_call = class_name_argument.value
    assert isinstance(type_call, ast.Call) and _called_name(type_call) == "type"
    exception_argument = type_call.args[0]
    assert isinstance(exception_argument, ast.Name)
    assert handler.name is not None
    assert exception_argument.id == handler.name


def _capture_warnings(caplog: pytest.LogCaptureFixture, logger_name: str) -> None:
    caplog.set_level(logging.WARNING, logger=logger_name)


def _records_of(caplog: pytest.LogCaptureFixture, logger_name: str) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.name == logger_name]


def _assert_class_only_record(record: logging.LogRecord, operation: str, exc_name: str) -> None:
    assert record.levelno == logging.WARNING
    assert record.getMessage() == f"{operation} failed ({exc_name})"
    assert record.args == (operation, exc_name)
    assert record.exc_info is None
    assert record.stack_info is None


def _context(tmp_path: Path) -> FlowContext:
    return FlowContext(
        target_worktree=str(tmp_path),
        execution_branch=EXECUTION_BRANCH,
        plan_branch=PLAN_BRANCH,
        dry_run=True,
        token_reduce=False,
    )


def _raising_stage5(*args: Any, **kwargs: Any) -> Any:
    raise RuntimeError(SENTINEL)


def _retry_once(target: Callable[..., Any], **kwargs: Any) -> Callable[..., Any]:
    return target


def _recording_fail_calibration(causes: list[Any]) -> Callable[..., StageResult]:
    def record(context: FlowContext, start_time: str, calibrated_created: bool, exc: Exception) -> StageResult:
        causes.append((context, start_time, calibrated_created, exc))
        return StageResult(
            stage=FlowStage.CALIBRATE, status=StageStatus.FAILED, start_time=start_time, error=REDACTED_STAGE_FAILURE
        )

    return record


def test_stage_5_calibration_failure_logs_the_class_and_keeps_the_fail_calibration_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _capture_warnings(caplog, CALIBRATE_LOGGER)
    causes: list[Any] = []
    monkeypatch.setattr(calibrate_stage, "call_with_retries", _retry_once)
    monkeypatch.setattr(calibrate_stage, "run_stage5", _raising_stage5)
    monkeypatch.setattr(calibrate_stage, "_fail_calibration", _recording_fail_calibration(causes))

    result = calibrate_stage._calibrate_execution_branch(_context(tmp_path))

    assert result.status == StageStatus.FAILED
    assert result.error == REDACTED_STAGE_FAILURE
    assert len(causes) == 1 and isinstance(causes[0][3], RuntimeError)
    records = _records_of(caplog, CALIBRATE_LOGGER)
    assert len(records) == 1
    _assert_class_only_record(records[0], "stage 5 calibration", "RuntimeError")
    assert SENTINEL not in caplog.text


def _raising_drive_children(*args: Any, **kwargs: Any) -> Any:
    raise RuntimeError(SENTINEL)


def _failing_save_progress(*args: Any, **kwargs: Any) -> None:
    raise OSError(SENTINEL)


def _reconcile_nothing(*args: Any, **kwargs: Any) -> list[str]:
    return []


def _child_payload() -> dict[str, Any]:
    return {"plan_branch": PLAN_BRANCH, PROGRESS_KEY: [{"index": 1, "slug": "first"}]}


def _run_children(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> StageResult:
    monkeypatch.setattr(children_stage, "reconcile_with_origin", _reconcile_nothing)
    monkeypatch.setattr(children_stage, "_drive_children", _raising_drive_children)
    return children_stage.run_children(_context(tmp_path), "2026-12-18T00:00:00Z", _child_payload())


def test_sub_intent_loop_failure_logs_the_class_and_keeps_the_redacted_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _capture_warnings(caplog, CHILDREN_LOGGER)

    result = _run_children(monkeypatch, tmp_path)

    assert result.status == StageStatus.FAILED
    assert result.payload == _child_payload()
    assert result.error == f"Execute stage failed: the sub-intent loop raised RuntimeError: {SENTINEL}"
    records = _records_of(caplog, CHILDREN_LOGGER)
    assert len(records) == 1
    _assert_class_only_record(records[0], "sub-intent loop", "RuntimeError")
    assert SENTINEL not in caplog.text


def test_a_failing_checkpoint_save_logs_both_classes_and_keeps_both_reasons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _capture_warnings(caplog, CHILDREN_LOGGER)
    monkeypatch.setattr(children_stage, "_save_progress", _failing_save_progress)

    result = _run_children(monkeypatch, tmp_path)

    assert result.status == StageStatus.FAILED
    assert result.error == (
        f"Execute stage failed: the sub-intent loop raised RuntimeError: {SENTINEL}"
        f" (the progress checkpoint could not be saved either: OSError: {SENTINEL})"
    )
    records = _records_of(caplog, CHILDREN_LOGGER)
    assert [record.getMessage() for record in records] == [
        "sub-intent loop failed (RuntimeError)",
        "progress checkpoint save failed (OSError)",
    ]
    _assert_class_only_record(records[0], "sub-intent loop", "RuntimeError")
    _assert_class_only_record(records[1], "progress checkpoint save", "OSError")
    assert SENTINEL not in caplog.text
