from __future__ import annotations

import ast
import logging
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import config_env_report, turns
from sandbox_executor.entrypoint import agent_output_block
from sandbox_executor.flow import partial_salvage
from sandbox_executor.launcher import coherence

from scripts import check_ci_runtime_budget, pre_commit_check

_REPO_ROOT = Path(__file__).resolve().parents[3]
_GUARDED_ROOTS = (
    _REPO_ROOT / "apps/sandbox-executor/src",
    _REPO_ROOT / "scripts",
)


def _guarded_python_files() -> list[Path]:
    return sorted(
        path for root in _GUARDED_ROOTS for path in root.rglob("*.py") if "__pycache__" not in path.parts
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


def test_src_and_scripts_have_no_silent_except_pass() -> None:
    files = _guarded_python_files()
    relative_paths = {path.relative_to(_REPO_ROOT).as_posix() for path in files}
    assert "apps/sandbox-executor/src/sandbox_executor/turns.py" in relative_paths
    assert "scripts/pre_commit_check.py" in relative_paths

    offending: list[tuple[str, int]] = []
    for source_path in files:
        relative_path = source_path.relative_to(_REPO_ROOT).as_posix()
        tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=relative_path)
        offending.extend(
            (relative_path, node.lineno)
            for node in ast.walk(tree)
            if isinstance(node, ast.ExceptHandler) and _is_silent_noop_handler(node)
        )
    assert offending == []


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


def test_process_name_logs_debug_and_returns_none_when_proc_exists(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def fail_ps(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("ps should not be invoked when proc_root exists")

    monkeypatch.setattr(turns.subprocess, "run", fail_ps)

    with caplog.at_level(logging.DEBUG, logger=turns.__name__):
        name = turns.process_name(12345, proc_root=str(tmp_path))

    assert name is None
    assert any(
        record.levelno == logging.DEBUG and "12345" in record.message and "FileNotFoundError" in record.message
        for record in caplog.records
    )


def test_process_name_logs_debug_and_falls_back_to_ps_when_proc_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    missing_proc = tmp_path / "no-proc"

    def fake_ps(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout="/usr/local/bin/very-long-process-name\n", stderr="")

    monkeypatch.setattr(turns.subprocess, "run", fake_ps)

    with caplog.at_level(logging.DEBUG, logger=turns.__name__):
        name = turns.process_name(12345, proc_root=str(missing_proc))

    assert name == "very-long-proce"
    assert any(
        record.levelno == logging.DEBUG and "12345" in record.message and "FileNotFoundError" in record.message
        for record in caplog.records
    )


@pytest.mark.parametrize(
    "error",
    [
        FileNotFoundError("git missing"),
        subprocess.SubprocessError("git failed"),
    ],
)
def test_get_git_files_warns_to_stderr_and_returns_empty_on_subprocess_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
) -> None:
    def fail_git(*_args: Any, **_kwargs: Any) -> Any:
        raise error

    monkeypatch.setattr(pre_commit_check.subprocess, "run", fail_git)

    files = pre_commit_check.get_git_files("staged")
    captured = capsys.readouterr()

    assert files == []
    assert "staged" in captured.err
    assert type(error).__name__ in captured.err
    assert str(error) in captured.err
