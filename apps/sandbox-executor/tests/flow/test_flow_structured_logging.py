from __future__ import annotations

import ast
import io
import logging
import re
import subprocess
from pathlib import Path

import pytest
from sandbox_executor.flow import context as flow_context_module
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review import consolidated_verification
from sandbox_executor.flow.structured_log import emit_flow_event, log_flow_event

_FLOW_ROOT = Path(__file__).resolve().parents[2] / "src" / "sandbox_executor" / "flow"
_EXCLUDED_CLI_MODULES = frozenset({"review/cli.py"})
_TIMESTAMPED_LOG_RE = re.compile(r"^\[\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\] .+$")


def _builtins_and_print_aliases(tree: ast.AST) -> tuple[set[str], set[str]]:
    builtins_names, print_names = {"builtins"}, {"print"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            builtins_names.update(alias.asname or alias.name for alias in node.names if alias.name == "builtins")
        elif isinstance(node, ast.ImportFrom) and node.module == "builtins":
            print_names.update(alias.asname or alias.name for alias in node.names if alias.name == "print")
    return builtins_names, print_names


def _is_print_call(call: ast.Call, builtins_names: set[str], print_names: set[str]) -> bool:
    callee = call.func
    if isinstance(callee, ast.Attribute):
        return callee.attr == "print" and isinstance(callee.value, ast.Name) and callee.value.id in builtins_names
    return isinstance(callee, ast.Name) and callee.id in print_names


def _print_call_lines_in_source(source: str) -> list[int]:
    tree = ast.parse(source)
    builtins_names, print_names = _builtins_and_print_aliases(tree)
    return sorted(
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _is_print_call(node, builtins_names, print_names)
    )


def _flow_modules() -> list[str]:
    return sorted(
        path.relative_to(_FLOW_ROOT).as_posix() for path in _FLOW_ROOT.rglob("*.py") if "__pycache__" not in path.parts
    )


def test_no_non_cli_print_calls_in_flow_package() -> None:
    offenders = [
        f"{relative_path}:{line}"
        for relative_path in _flow_modules()
        if relative_path not in _EXCLUDED_CLI_MODULES
        for line in _print_call_lines_in_source((_FLOW_ROOT / relative_path).read_text(encoding="utf-8"))
    ]
    assert offenders == [], f"use logging or flow.structured_log instead of print() at: {offenders}"


def test_find_print_calls_detects_direct_and_builtins_print() -> None:
    source = (
        "import builtins\n"
        "import builtins as b\n"
        "from builtins import print as emit\n"
        'print("direct")\n'
        'builtins.print("qualified")\n'
        'b.print("aliased_module")\n'
        'emit("aliased_func")\n'
        'compute_context_fingerprint("ignored")\n'
        'obj.print("method_ignored")\n'
    )
    assert _print_call_lines_in_source(source) == [4, 5, 6, 7]


def test_log_flow_event_emits_redacted_structured_line() -> None:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(message)s"))
    test_logger = logging.getLogger("sandbox_executor.test.structured_log")
    original_level = test_logger.level
    original_propagate = test_logger.propagate
    test_logger.setLevel(logging.INFO)
    test_logger.propagate = False
    test_logger.addHandler(handler)
    try:
        line = log_flow_event(
            test_logger,
            "stage_progress",
            stage="review",
            iteration=2,
            note="100% done\nnext line",
            omitted=None,
            api_key="supersecretvalue",
            raw_token="ghp_1234567890abcdef",
        )
    finally:
        test_logger.removeHandler(handler)
        test_logger.setLevel(original_level)
        test_logger.propagate = original_propagate

    emitted = stream.getvalue().splitlines()
    assert emitted == [line]
    assert "\n" not in line
    assert "event=stage_progress" in line
    assert "stage=review" in line
    assert "iteration=2" in line
    assert 'note="100% done\\nnext line"' in line
    assert "omitted=" not in line
    assert "supersecretvalue" not in line
    assert "ghp_1234567890abcdef" not in line
    assert "api_key=*******" in line
    assert "raw_token=*******" in line


def test_emit_flow_event_delegates_to_flow_context_log(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    context = FlowContext(target_worktree=str(tmp_path), token_reduce=False)
    with caplog.at_level(logging.INFO, logger=flow_context_module.logger.name):
        line = emit_flow_event(
            context,
            "stage_started",
            stage="execute",
            attempt=1,
            token="ghp_abcdef1234567890",
        )

    assert line == "event=stage_started stage=execute attempt=1 token=*******"
    assert len(context.logs) == 1
    assert _TIMESTAMPED_LOG_RE.match(context.logs[0])
    assert context.logs[0].endswith(f"] {line}")
    assert caplog.messages == context.logs


def test_consolidated_verification_logs_instead_of_printing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(consolidated_verification.subprocess, "run", fake_run)
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(message)s"))
    target_logger = consolidated_verification.logger
    original_level = target_logger.level
    original_propagate = target_logger.propagate
    target_logger.setLevel(logging.INFO)
    target_logger.propagate = False
    target_logger.addHandler(handler)
    try:
        result = consolidated_verification._run_in_tree(
            ("uv", "run", "task", "lint", "--token=ghp_1234567890abcdef"),
            cwd=str(tmp_path),
            env={},
        )
    finally:
        target_logger.removeHandler(handler)
        target_logger.setLevel(original_level)
        target_logger.propagate = original_propagate

    captured = capsys.readouterr()
    messages = stream.getvalue().splitlines()
    assert result.returncode == 0
    assert captured.out == ""
    assert captured.err == ""
    assert len(messages) == 1
    assert messages[0].startswith("Running: uv run task lint")
    assert "ghp_1234567890abcdef" not in messages[0]


def test_fixture_flow_log_parity_between_context_logs_and_logger_stream(tmp_path: Path) -> None:
    context = FlowContext(target_worktree=str(tmp_path), token_reduce=False)
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(message)s"))
    target_logger = flow_context_module.logger
    original_level = target_logger.level
    target_logger.setLevel(logging.INFO)
    target_logger.addHandler(handler)
    try:
        context.log("Starting fixture flow with token=ghp_secret12345678")
        emit_flow_event(context, "stage_entered", stage="plan", branch="I-1797789698-hac-flow-structured-logging")
        context.log("Plan generated cleanly")
        emit_flow_event(context, "stage_completed", stage="plan", status="passed", elapsed_s=1.25)
    finally:
        target_logger.removeHandler(handler)
        target_logger.setLevel(original_level)

    stream_lines = [line for line in stream.getvalue().splitlines() if line]
    assert stream_lines == context.logs
    assert len(stream_lines) == 4
    assert all("ghp_secret12345678" not in line for line in stream_lines)
    assert "event=stage_entered stage=plan branch=I-1797789698-hac-flow-structured-logging" in stream_lines[1]
    assert "event=stage_completed stage=plan status=passed elapsed_s=1.25" in stream_lines[3]
