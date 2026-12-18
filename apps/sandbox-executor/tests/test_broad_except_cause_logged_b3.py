from __future__ import annotations

import ast
import logging
import os
import subprocess
import sys
import types
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
import sandbox_executor.git as executor_git
from sandbox_executor.entrypoint import planner_run
from sandbox_executor.entrypoint.executor import outcome as executor_outcome
from sandbox_executor.entrypoint.executor import pre_push
from sandbox_executor.entrypoint.executor.swallowed_failure import log_swallowed_failure
from sandbox_executor.entrypoint.planner_helpers import PlanContext
from sandbox_executor.entrypoint.test_failure_classify import RerunResult
from sandbox_executor.entrypoint.test_failure_loop import FixRequest, LoopPorts, TestFailureLoop
from sandbox_executor.entrypoint.test_failure_record import STAGE_3, TestFailureEvidence
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.ledger import LedgerRewriteError

PACKAGE_DIR = Path(__file__).resolve().parents[1] / "src" / "sandbox_executor"

SCOPED_MODULES = (
    "entrypoint/executor/outcome.py",
    "entrypoint/executor/pre_push.py",
    "entrypoint/planner_run.py",
    "entrypoint/test_failure_loop.py",
)

CALL_SITES = (
    ("entrypoint/executor/outcome.py", "_guard_empty_diff", "execution diff verification"),
    ("entrypoint/executor/pre_push.py", "_reconcile_conflicted_merge", "ledger reconciliation merge"),
    ("entrypoint/planner_run.py", "run_authoring_stage", "agent run"),
    ("entrypoint/test_failure_loop.py", "_fix_once", "fix turn"),
)

BROAD_TYPE_NAMES = frozenset({"Exception", "BaseException"})
VISIBLE_CALL_MARKERS = ("log", "warn", "print", "report", "error", "write", "debug", "info", "exception")
HELPER_NAME = "log_swallowed_failure"
HELPER_LOGGER = "sandbox_executor.entrypoint.executor.swallowed_failure"

SENTINEL = "SENTINEL-CREDENTIAL-SHOULD-NEVER-BE-LOGGED"
LEDGER_CONFLICT_PATH = "holon-knowledge/ledger/plans.jsonl"
PLAN_BRANCH = "I-1-x/P-1-A/_"
PLAN_TIP = "a" * 40
FAKE_RUNNER_VERSION = "fake-runner 1.0"
FAILING_TEST_ID = "tests/test_a.py::test_alpha"

EXECUTOR_PACKAGE = "sandbox_executor.entrypoint.executor"
COLD_PLANNER_HANDLER_PROBE = f"""
import sys

from sandbox_executor.entrypoint import planner_run

assert {str(PACKAGE_DIR / "entrypoint" / "planner_run.py")!r} == planner_run.__file__, planner_run.__file__
assert {EXECUTOR_PACKAGE!r} not in sys.modules
try:
    raise RuntimeError({SENTINEL!r})
except Exception as e:
    from sandbox_executor.entrypoint.executor.swallowed_failure import log_swallowed_failure

    log_swallowed_failure("agent run", e)
assert {EXECUTOR_PACKAGE!r} in sys.modules
"""

SILENT_HANDLER_SOURCES = (
    "try:\n    pass\nexcept Exception:\n    pass\n",
    "try:\n    pass\nexcept:\n    pass\n",
    "try:\n    pass\nexcept BaseException as exc:\n    store(exc)\n",
    "try:\n    pass\nexcept (ValueError, Exception):\n    fallback = None\n",
    "try:\n    pass\nexcept builtins.Exception:\n    pass\n",
    "try:\n    pass\nexcept Exception:\n    try:\n        pass\n    except OSError:\n        warn('x')\n",
)

HANDLED_HANDLER_SOURCES = (
    "try:\n    pass\nexcept Exception:\n    raise\n",
    "try:\n    pass\nexcept Exception:\n    logger.exception('step failed')\n",
    "try:\n    pass\nexcept Exception as exc:\n    log_swallowed_failure('step', exc)\n",
    "try:\n    pass\nexcept BaseException as exc:\n    LOGGER.Warning('step failed (%s)', type(exc).__name__)\n",
    "try:\n    pass\nexcept ValueError:\n    pass\n",
)


def _handler_own_nodes(handler: ast.ExceptHandler) -> list[ast.AST]:
    nodes: list[ast.AST] = []

    def descend(node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ExceptHandler):
                continue
            nodes.append(child)
            descend(child)

    for statement in handler.body:
        nodes.append(statement)
        descend(statement)
    return nodes


def _is_broad_handler_type(expr: ast.expr | None) -> bool:
    if expr is None:
        return True
    if isinstance(expr, ast.Name):
        return expr.id in BROAD_TYPE_NAMES
    if isinstance(expr, ast.Attribute):
        return isinstance(expr.value, ast.Name) and expr.value.id == "builtins" and expr.attr in BROAD_TYPE_NAMES
    if isinstance(expr, ast.Tuple):
        return any(_is_broad_handler_type(elt) for elt in expr.elts)
    return False


def _called_name(call: ast.Call) -> str:
    func = call.func
    if isinstance(func, ast.Attribute):
        return func.attr
    return func.id if isinstance(func, ast.Name) else ""


def _call_marks_failure_visible(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    called = _called_name(node).lower()
    return any(marker in called for marker in VISIBLE_CALL_MARKERS)


def _handler_body_reports_failure(handler: ast.ExceptHandler) -> bool:
    nodes = _handler_own_nodes(handler)
    return any(isinstance(node, ast.Raise) for node in nodes) or any(
        _call_marks_failure_visible(node) for node in nodes
    )


def _broad_handlers(tree: ast.AST) -> list[ast.ExceptHandler]:
    return [
        node for node in ast.walk(tree) if isinstance(node, ast.ExceptHandler) and _is_broad_handler_type(node.type)
    ]


def unlogged_cause_line_numbers(source: str) -> list[int]:
    return [
        handler.lineno for handler in _broad_handlers(ast.parse(source)) if not _handler_body_reports_failure(handler)
    ]


def _helper_calls(tree: ast.AST) -> list[ast.Call]:
    return [node for node in ast.walk(tree) if isinstance(node, ast.Call) and _called_name(node) == HELPER_NAME]


def _only_function_named(tree: ast.AST, name: str) -> ast.FunctionDef:
    functions = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == name]
    assert len(functions) == 1, f"expected one function named {name}"
    return functions[0]


def _first_statement_after_imports(handler: ast.ExceptHandler) -> ast.stmt:
    return next(statement for statement in handler.body if not isinstance(statement, ast.Import | ast.ImportFrom))


def _module_tree(module: str) -> ast.Module:
    return ast.parse((PACKAGE_DIR / module).read_text(encoding="utf-8"))


@pytest.mark.parametrize("module", SCOPED_MODULES)
def test_scoped_module_logs_the_cause_of_every_broad_handler(module: str) -> None:
    offenders = unlogged_cause_line_numbers((PACKAGE_DIR / module).read_text(encoding="utf-8"))
    assert offenders == [], f"{module}: {offenders}"


def test_scoped_module_list_is_the_full_sweep_set() -> None:
    assert len(SCOPED_MODULES) == 4
    assert all((PACKAGE_DIR / module).is_file() for module in SCOPED_MODULES)
    assert tuple(module for module, _, _ in CALL_SITES) == SCOPED_MODULES


@pytest.mark.parametrize("source", SILENT_HANDLER_SOURCES)
def test_detector_flags_a_handler_that_hides_its_cause(source: str) -> None:
    assert unlogged_cause_line_numbers(source) == [3]


@pytest.mark.parametrize("source", HANDLED_HANDLER_SOURCES)
def test_detector_passes_a_raising_logging_or_narrow_handler(source: str) -> None:
    assert unlogged_cause_line_numbers(source) == []


@pytest.mark.parametrize(("module", "function_name", "operation"), CALL_SITES)
def test_handler_logs_its_operation_and_bound_exception_first(module: str, function_name: str, operation: str) -> None:
    tree = _module_tree(module)
    assert len(_helper_calls(tree)) == 1
    logging_handlers = [
        handler for handler in _broad_handlers(_only_function_named(tree, function_name)) if _helper_calls(handler)
    ]
    assert len(logging_handlers) == 1
    handler = logging_handlers[0]
    first_statement = _first_statement_after_imports(handler)
    assert isinstance(first_statement, ast.Expr)
    call = first_statement.value
    assert isinstance(call, ast.Call)
    assert _called_name(call) == HELPER_NAME
    assert call.keywords == []
    operation_argument, exception_argument = call.args
    assert isinstance(operation_argument, ast.Constant)
    assert operation_argument.value == operation
    assert isinstance(exception_argument, ast.Name)
    assert handler.name is not None
    assert exception_argument.id == handler.name


def _capture_helper_warnings(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger=HELPER_LOGGER)


def _helper_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.name == HELPER_LOGGER]


def _assert_class_only_warning(caplog: pytest.LogCaptureFixture, operation: str, exc_name: str) -> None:
    records = _helper_records(caplog)
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.WARNING
    assert record.getMessage() == f"{operation} failed ({exc_name})"
    assert record.args == (operation, exc_name)
    assert record.exc_info is None
    assert record.stack_info is None
    assert SENTINEL not in caplog.text


class _ProviderOutputLeakedError(Exception):
    pass


def test_helper_logs_the_class_name_and_never_the_message(caplog: pytest.LogCaptureFixture) -> None:
    _capture_helper_warnings(caplog)
    returned = log_swallowed_failure("probe operation", RuntimeError(SENTINEL))
    assert returned is None
    _assert_class_only_warning(caplog, "probe operation", "RuntimeError")


def test_helper_logs_a_subclass_under_its_own_name(caplog: pytest.LogCaptureFixture) -> None:
    _capture_helper_warnings(caplog)
    try:
        raise _ProviderOutputLeakedError(SENTINEL, {"token": SENTINEL})
    except _ProviderOutputLeakedError as exc:
        log_swallowed_failure("probe operation", exc)
    _assert_class_only_warning(caplog, "probe operation", "_ProviderOutputLeakedError")


def _successful_execution_run(repo_dir: Path) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        exec_status="success",
        plan_tip=PLAN_TIP,
        plan_branch=PLAN_BRANCH,
        repo_dir=str(repo_dir),
        failure_reason="",
        summary="",
        agent_output_text="",
        agent_output_bytes=0,
    )


def _raising_effective_diff(*args: Any, **kwargs: Any) -> bool:
    raise RuntimeError(f"git diff exploded with {SENTINEL}")


def test_diff_verification_failure_logs_the_class_and_keeps_the_unverified_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _capture_helper_warnings(caplog)
    monkeypatch.setattr(executor_git, "has_effective_diff", _raising_effective_diff)
    monkeypatch.setattr(executor_outcome, "_entrypoint_git_runner", lambda repo_dir: lambda args: "")
    run = _successful_execution_run(tmp_path)

    executor_outcome.WorkChecker(run)._guard_empty_diff()

    assert run.exec_status == executor_git.EMPTY_DIFF_STATUS
    assert run.failure_reason == "diff_unverified"
    assert run.summary.startswith(f"Could not verify the execution diff against {PLAN_BRANCH}")
    _assert_class_only_warning(caplog, "execution diff verification", "RuntimeError")


class _LedgerConflictedRepo:
    def __init__(self) -> None:
        self.git_commands: list[list[str]] = []

    def diff(self, *args: str) -> types.SimpleNamespace:
        return types.SimpleNamespace(stdout=f"{LEDGER_CONFLICT_PATH}\n")

    def run(self, args: list[str], check: bool = True) -> types.SimpleNamespace:
        self.git_commands.append(args)
        return types.SimpleNamespace(stdout="", stderr="", returncode=0)


def _reconcile(repo: Any, repo_dir: Path) -> tuple[bool, str]:
    return pre_push._reconcile_conflicted_merge(repo, str(repo_dir), "origin/main")


def test_ledger_reconciliation_failure_logs_the_class_and_keeps_the_refusal_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _capture_helper_warnings(caplog)

    def raising_commit(*args: Any) -> tuple[bool, str]:
        raise RuntimeError(f"reconcile exploded with {SENTINEL}")

    monkeypatch.setattr(pre_push, "_commit_reconciled_ledgers", raising_commit)
    repo = _LedgerConflictedRepo()

    reconciled, message = _reconcile(repo, tmp_path)

    assert reconciled is False
    assert message.startswith("Exception during ledger reconciliation merge: ")
    assert ["merge", "--abort"] in repo.git_commands
    _assert_class_only_warning(caplog, "ledger reconciliation merge", "RuntimeError")


def test_ledger_rewrite_error_still_propagates_without_a_swallowed_failure_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _capture_helper_warnings(caplog)

    def rewriting_commit(*args: Any) -> tuple[bool, str]:
        raise LedgerRewriteError("rewritten")

    monkeypatch.setattr(pre_push, "_commit_reconciled_ledgers", rewriting_commit)
    repo = _LedgerConflictedRepo()

    with pytest.raises(LedgerRewriteError):
        _reconcile(repo, tmp_path)

    assert ["merge", "--abort"] in repo.git_commands
    assert _helper_records(caplog) == []


class _RecordingPlannerRunner:
    def __init__(self) -> None:
        self.credential_cleanups = 0

    def build_cmd(self, *command_inputs: str) -> list[str]:
        return ["fake-agent"]

    def cleanup_ephemeral_credentials(self) -> None:
        self.credential_cleanups += 1

    def get_version(self) -> str:
        return FAKE_RUNNER_VERSION


def _plan_context(repo_dir: Path) -> PlanContext:
    plan_md_rel = "plans/I-1-x/P-1-A.md"
    return PlanContext(
        repo_dir=str(repo_dir),
        intent_branch="I-1-x/_",
        intent_branch_prefix="I-1-x",
        plan_id="P-1-A",
        plan_branch=PLAN_BRANCH,
        plan_seq=1,
        agent_name="fake-agent",
        model_name="fake-model",
        safe_model="fake-model",
        entropy_budget=15.0,
        plan_md_rel=plan_md_rel,
        plan_md_path=str(repo_dir / plan_md_rel),
    )


def _planner_hooks(runner: _RecordingPlannerRunner, temp_dir: Path, temp_files: list[Path]) -> planner_run.PlannerHooks:
    def unique_temp_file(prefix: str, suffix: str) -> str:
        temp_files.append(temp_dir / f"{prefix}probe{suffix}")
        return str(temp_files[-1])

    def unused_hook(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("this planner hook is not part of the agent run failure path")

    return planner_run.PlannerHooks(
        run_cmd=unused_hook,
        run_turn=unused_hook,
        get_runner=lambda agent_name: runner,
        unique_temp_file=unique_temp_file,
        get_file_structure=lambda repo_dir: "src/",
        build_replan_paragraph=lambda replan_feedback, entropy_budget: "",
        check_plan_ev=unused_hook,
    )


def _raising_authoring_turn(*args: Any, **kwargs: Any) -> Any:
    raise RuntimeError(SENTINEL)


def test_agent_run_failure_logs_the_class_and_keeps_the_agent_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _capture_helper_warnings(caplog)
    monkeypatch.setattr(planner_run, "supervise_authoring_turn", _raising_authoring_turn)
    runner = _RecordingPlannerRunner()
    temp_files: list[Path] = []

    outcome, agent_error, _, version = planner_run.run_authoring_stage(
        _plan_context(tmp_path),
        "plan template",
        {"slug": "x"},
        planner_run.ReplanNotice(replan_feedback="", merge_notice=""),
        _planner_hooks(runner, tmp_path, temp_files),
    )

    assert outcome is None
    assert agent_error == f"Exception running agent: {SENTINEL}"
    assert version == FAKE_RUNNER_VERSION
    assert runner.credential_cleanups == 1
    assert len(temp_files) == 2
    assert not any(temp_file.exists() for temp_file in temp_files)
    _assert_class_only_warning(caplog, "agent run", "RuntimeError")


def test_planner_handler_import_succeeds_before_the_executor_package_is_loaded() -> None:
    workspace_source_first = {**os.environ, "PYTHONPATH": str(PACKAGE_DIR.parent)}

    probe = subprocess.run(
        [sys.executable, "-c", COLD_PLANNER_HANDLER_PROBE],
        capture_output=True,
        text=True,
        env=workspace_source_first,
    )

    assert probe.returncode == 0, probe.stderr
    assert "agent run failed (RuntimeError)" in probe.stderr.splitlines()
    assert SENTINEL not in probe.stderr


def _introduced_failure() -> tuple[TestMeasurement, str]:
    output = f"E       assert 1 == 2\nFAILED {FAILING_TEST_ID} - assert 1 == 2\n1 failed, 2 passed in 0.1s"
    return TestMeasurement(2 / 3, 2, 1, 0, 1, None, output), output


def _selection_is_not_rerun() -> tuple[TestMeasurement, str]:
    raise AssertionError("a raising fix turn must not re-run the selection")


def _still_failing_rerun(ids: tuple[str, ...], env: Mapping[str, str]) -> RerunResult:
    return RerunResult(passed=False, failing_ids=(FAILING_TEST_ID,), exit_code=1)


def _raising_fix_turn(request: FixRequest) -> bool:
    raise RuntimeError(SENTINEL)


def _fix_loop_with_raising_fix_turn() -> TestFailureLoop:
    recorded: list[TestFailureEvidence] = []

    def record_in_memory(evidence: TestFailureEvidence) -> dict[str, Any]:
        recorded.append(evidence)
        return {"action_id": f"ACT-{len(recorded)}"}

    return TestFailureLoop(
        LoopPorts(
            run_selection=_selection_is_not_rerun,
            rerun_ids=_still_failing_rerun,
            base_rerun=lambda ids: RerunResult(passed=True),
            record=record_in_memory,
            stage=STAGE_3,
            head_sha=lambda: "abc123",
            fix_turn=_raising_fix_turn,
            ladder=("haiku-x", "sonnet-x"),
            start_tier="haiku-x",
            remaining_seconds=lambda: 1000.0,
        )
    )


def test_fix_turn_failure_logs_the_class_and_keeps_the_blocked_reason(caplog: pytest.LogCaptureFixture) -> None:
    _capture_helper_warnings(caplog)

    outcome = _fix_loop_with_raising_fix_turn().run(*_introduced_failure())

    assert outcome.status == "blocked"
    assert outcome.blocked_reason == f"fix turn failed: {SENTINEL}"
    _assert_class_only_warning(caplog, "fix turn", "RuntimeError")
