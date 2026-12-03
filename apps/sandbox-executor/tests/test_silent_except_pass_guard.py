from __future__ import annotations

import ast
import logging
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import config_env_report
from sandbox_executor.entrypoint import agent_output_block
from sandbox_executor.flow import partial_salvage
from sandbox_executor.launcher import coherence

from scripts import check_ci_runtime_budget

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCOPED_MODULES = (
    "apps/sandbox-executor/src/sandbox_executor/config_env_report.py",
    "apps/sandbox-executor/src/sandbox_executor/entrypoint/agent_output_block.py",
    "apps/sandbox-executor/src/sandbox_executor/flow/partial_salvage.py",
    "apps/sandbox-executor/src/sandbox_executor/launcher/coherence.py",
    "scripts/check_ci_runtime_budget.py",
)


def _is_silent_noop_handler(handler: ast.ExceptHandler) -> bool:
    if len(handler.body) != 1:
        return False
    only_stmt = handler.body[0]
    if isinstance(only_stmt, ast.Pass):
        return True
    return (
        isinstance(only_stmt, ast.Expr) and isinstance(only_stmt.value, ast.Constant) and only_stmt.value.value is ...
    )


@pytest.mark.parametrize("relative_path", _SCOPED_MODULES)
def test_scoped_modules_have_no_silent_except_pass(relative_path: str) -> None:
    source_path = _REPO_ROOT / relative_path
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=relative_path)
    offending_lines = [
        node.lineno for node in ast.walk(tree) if isinstance(node, ast.ExceptHandler) and _is_silent_noop_handler(node)
    ]
    assert offending_lines == []


def test_plain_value_delegates_non_numeric_string_and_rejects_non_finite_floats(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_calls: list[tuple[str, str]] = []

    def fake_redaction_safe(key: str, value: str) -> bool:
        seen_calls.append((key, value))
        return value != "flagged-value"

    monkeypatch.setattr(config_env_report, "_plain_value_redaction_safe", fake_redaction_safe)

    assert config_env_report._plain_value("HOLON_MODEL", "gemini-4-neon") is True
    assert config_env_report._plain_value("HOLON_MODEL", "flagged-value") is False
    assert seen_calls == [("HOLON_MODEL", "gemini-4-neon"), ("HOLON_MODEL", "flagged-value")]
    assert config_env_report._plain_value("HOLON_MODEL", "nan") is False
    assert config_env_report._plain_value("HOLON_MODEL", "inf") is False


def test_get_agent_log_byte_budget_warns_and_falls_back_on_invalid_env(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("HOLON_AGENT_LOG_BYTES", "not-an-integer")

    budget = agent_output_block.get_agent_log_byte_budget()
    captured = capsys.readouterr()

    assert budget == agent_output_block._DEFAULT_AGENT_LOG_BYTE_BUDGET
    assert "HOLON_AGENT_LOG_BYTES" in captured.err
    assert str(agent_output_block._DEFAULT_AGENT_LOG_BYTE_BUDGET) in captured.err
    assert "not-an-integer" not in captured.err


@pytest.mark.parametrize(
    "recorded_summary",
    [
        {"execution_id": "E-1-A"},
        {"execution_id": "E-1-A", "created_at": "not-a-timestamp"},
    ],
)
def test_unrecorded_salvage_commit_logs_debug_on_malformed_timestamp(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    recorded_summary: dict[str, Any],
) -> None:
    exec_id = "E-1-A"
    branch = "I-1/P-1/E-1-A/_"
    commit_sha = "a" * 40

    def fake_run_git(args: list[str], cwd: str | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
        if args[0] == "log":
            stdout = f"{commit_sha}\x002026-12-03T18:00:00+00:00\x00execute: {exec_id} partial work (interrupted)\n"
            return subprocess.CompletedProcess(args, 0, stdout=stdout, stderr="")
        if args[0] == "diff-tree":
            return subprocess.CompletedProcess(args, 0, stdout="src/a.py\nsrc/b.py\n", stderr="")
        raise AssertionError(f"Unexpected git command: {args}")

    monkeypatch.setattr(partial_salvage, "run_git", fake_run_git)
    monkeypatch.setattr(partial_salvage, "_read_ledger_rows", lambda *_args, **_kwargs: [recorded_summary])
    monkeypatch.setattr(partial_salvage, "_latest_execution_summary", lambda *_args, **_kwargs: recorded_summary)

    with caplog.at_level(logging.DEBUG, logger=partial_salvage.__name__):
        result = partial_salvage._unrecorded_salvage_commit("/tmp/repo", branch, exec_id)

    assert result == (commit_sha, ["src/a.py", "src/b.py"])
    assert any(
        record.levelno == logging.DEBUG and exec_id in record.message and branch in record.message
        for record in caplog.records
    )


@pytest.mark.parametrize("error_cls", [OSError, TimeoutError])
def test_proxy_port_reachable_logs_debug_and_returns_false_on_probe_error(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error_cls: type[OSError],
) -> None:
    monkeypatch.delenv("HOLON_PROXY_URL", raising=False)
    monkeypatch.setenv("HOLON_PROXY_PORT", "18080")

    def fail_connect(*_args: Any, **_kwargs: Any) -> Any:
        raise error_cls("probe refused")

    monkeypatch.setattr(coherence.socket, "create_connection", fail_connect)

    with caplog.at_level(logging.DEBUG, logger=coherence.__name__):
        reachable = coherence._proxy_port_reachable()

    assert reachable is False
    assert any(
        record.levelno == logging.DEBUG and error_cls.__name__ in record.message and "probe refused" in record.message
        for record in caplog.records
    )


def test_check_ci_runtime_budget_warns_on_record_write_oserror(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    original_write_text = Path.write_text

    def fail_record_write(self: Path, data: str, *args: Any, **kwargs: Any) -> int:
        if self == Path("ci-timing/record.json"):
            raise OSError("disk full")
        return original_write_text(self, data, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", fail_record_write)

    exit_code = check_ci_runtime_budget.main(
        ["--start-epoch", str(time.time() - 1.0), "--max-seconds", "300"],
    )
    captured = capsys.readouterr()

    assert exit_code == 0
    assert "ci-timing/record.json" in captured.err
    assert "disk full" in captured.err
