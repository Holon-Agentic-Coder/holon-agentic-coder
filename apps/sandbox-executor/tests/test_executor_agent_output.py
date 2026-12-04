from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor.entrypoint import executor
from sandbox_executor.ledger import read_merged_rows, read_merged_text

from tests.executor_fixtures import (
    _agent_turns_use_run_cmd,  # noqa: F401  (autouse fixture)
    _cuts_branch,
    _fake_token,
    _validate_stub,
    _workspace_is_mounted,  # noqa: F401  (autouse fixture)
)
from tests.leak_assertions import make_gh_probe


class _FakeRunner:
    def get_version(self) -> str:
        return "1.1.22"

    def validate(self) -> None:
        return None

    def build_cmd(self, *_args: object, **_kwargs: object) -> list[str]:
        return ["agy", "run"]


def _completed_process(returncode: int = 0, stdout: str = "", stderr: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def _agent_capture_side_effect(agent_stdout: str, agent_stderr: str = "", *, returncode: int = 1) -> object:
    def fake_run_cmd(args: list[str], cwd: str | None = None, **_kwargs: object) -> SimpleNamespace:
        if _cuts_branch(args) and cwd is not None:
            ledger_dir = os.path.join(cwd, "holon-knowledge/ledger")
            os.makedirs(ledger_dir, exist_ok=True)
            with open(os.path.join(ledger_dir, "plans.jsonl"), "w", encoding="utf-8") as f:
                f.write(
                    json.dumps(
                        {
                            "plan_id": "P-123",
                            "intent_branch": "I-456/_",
                            "entropy": 2.0,
                            "entropy_budget": 5.0,
                        }
                    )
                    + "\n"
                )
        if "agy" in args:
            return _completed_process(returncode, agent_stdout, agent_stderr)
        return _completed_process(0)

    return fake_run_cmd


def _run_executor(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    run_cmd: object,
    env: dict[str, str] | None = None,
) -> None:
    runner = _FakeRunner()
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.run_cmd", run_cmd)
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.get_runner", lambda *_args, **_kwargs: runner)
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.validate_mounted_workspace", _validate_stub)
    monkeypatch.setattr(
        "sandbox_executor.entrypoint.executor.seams.get_workspace_dir", lambda *_args, **_kwargs: str(tmp_path)
    )
    monkeypatch.setenv("HOLON_TARGET_WORKTREE", str(tmp_path))
    for key, value in (env or {}).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(sys, "argv", ["executor.py", "I-456/P-123/_", "antigravity-agent", "gemini-3.8-flash"])
    executor.main()


def test_agent_output_captured_on_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    diagnostic_line = "printmode.go:521] Print mode: timed out after 1488 polls"
    _run_executor(
        monkeypatch,
        tmp_path,
        _agent_capture_side_effect("Starting agent execution...\n", f"CRITICAL: {diagnostic_line}\n"),
    )

    assert not (tmp_path / "executions").exists()
    entry = read_merged_rows(str(tmp_path / "holon-knowledge/ledger/executions.jsonl"))[0]
    assert entry["status"] == "failure"
    assert entry["summary"] == "Plan execution failed with exit code 1"


def test_agent_output_truncation_marker_and_byte_budget(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    head_marker = "EARLY_OUTPUT_HEAD_MARKER_" * 20
    tail_marker = "LATE_OUTPUT_TAIL_DIAGNOSTIC_MARKER"
    large_output = head_marker + ("\n" + "x" * 100) * 30 + "\n" + tail_marker + "\n"
    _run_executor(
        monkeypatch,
        tmp_path,
        _agent_capture_side_effect(large_output),
        env={"HOLON_AGENT_LOG_BYTES": "1024"},
    )

    assert not (tmp_path / "executions").exists()
    entry = read_merged_rows(str(tmp_path / "holon-knowledge/ledger/executions.jsonl"))[0]
    assert entry["agent_output_truncated"] is True
    assert entry["agent_output_bytes"] <= 1024
    assert entry["agent_output_bytes"] > 0


def test_agent_output_secret_redaction(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    secret_gh = "ghp_secretTokenVal12345"
    secret_gh_tok = "gho_otherTokenVal67890"
    secret_key = "ak_superSecretAgentKey"
    agent_stdout = f"Agent started with token {secret_gh} and GH_TOKEN={secret_gh_tok}\n"
    agent_stderr = f"Agent failed authentication: key={secret_key}\n"

    _run_executor(
        monkeypatch,
        tmp_path,
        _agent_capture_side_effect(agent_stdout, agent_stderr),
        env={"GITHUB_TOKEN": secret_gh, "GH_TOKEN": secret_gh_tok, "HOLON_AGENT_KEY": secret_key},
    )

    assert not (tmp_path / "executions").exists()
    ledger_content = read_merged_text(str(tmp_path / "holon-knowledge/ledger/executions.jsonl"))
    for secret in (secret_gh, secret_gh_tok, secret_key):
        assert secret not in ledger_content, f"Secret {secret} leaked into executions.jsonl!"


def test_agent_output_truncation_never_severs_secret(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    budget = 1024
    tail_budget = budget - executor._TRUNCATION_MARKER_RESERVE
    straddle_value = make_gh_probe()
    straddle = 5
    prefix = "noise line\n" * 400
    suffix = "y" * (tail_budget + straddle - len(straddle_value) - 1)
    agent_stdout = f"{prefix}GH_TOKEN={straddle_value}\n{suffix}"
    assert len(agent_stdout) - tail_budget == len(prefix) + len("GH_TOKEN=") + straddle, (
        "Test geometry must put the truncation boundary inside the value."
    )

    _run_executor(
        monkeypatch,
        tmp_path,
        _agent_capture_side_effect(agent_stdout),
        env={
            "HOLON_AGENT_LOG_BYTES": str(budget),
            "GITHUB_TOKEN": straddle_value,
            "GH_TOKEN": straddle_value,
            "HOLON_AGENT_KEY": straddle_value,
        },
    )

    assert not (tmp_path / "executions").exists()
    ledger_content = read_merged_text(str(tmp_path / "holon-knowledge/ledger/executions.jsonl"))
    assert straddle_value not in ledger_content
    for start in range(len(straddle_value) - 7):
        window = straddle_value[start : start + 8]
        assert window not in ledger_content, f"Secret fragment {window!r} leaked into the ledger row."


def test_agent_output_budget_above_redaction_cap_is_clamped(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    from sandbox_executor.entrypoint.executor import _MAX_REDACT_INPUT_LEN, _TRUNCATION_MARKER_RESERVE

    secret = _fake_token("sk_live_")
    unit = f"api_key={secret}"
    tail_budget = _MAX_REDACT_INPUT_LEN - _TRUNCATION_MARKER_RESERVE
    agent_stdout = ("noise line 000000\n" * 20000) + unit + "y" * (tail_budget - (len(unit) - 5))
    assert len(agent_stdout) > 200_000, "the stream must exceed the configured budget"

    configured = 200_000
    _run_executor(
        monkeypatch,
        tmp_path,
        _agent_capture_side_effect(agent_stdout),
        env={
            "HOLON_AGENT_LOG_BYTES": str(configured),
            "GITHUB_TOKEN": "",
            "GH_TOKEN": "",
            "HOLON_AGENT_KEY": "",
        },
    )

    warning = capsys.readouterr().err
    assert str(configured) in warning, "the clamp must name the configured value"
    assert str(_MAX_REDACT_INPUT_LEN) in warning, "the clamp must name the limit it applied"

    assert not (tmp_path / "executions").exists()
    entry = read_merged_rows(str(tmp_path / "holon-knowledge/ledger/executions.jsonl"))[0]
    assert entry["agent_output_truncated"] is True
    assert entry["agent_output_bytes"] <= _MAX_REDACT_INPUT_LEN
    for start in range(len(secret) - 7):
        window = secret[start : start + 8]
        assert window not in json.dumps(entry), f"Secret fragment {window!r} leaked at a 200 KB budget."


def test_agent_output_ledger_byte_count_matches_the_budget_field(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    budget = 1024
    agent_stdout = "noise line 000000\n" * 20000
    _run_executor(
        monkeypatch,
        tmp_path,
        _agent_capture_side_effect(agent_stdout),
        env={"HOLON_AGENT_LOG_BYTES": str(budget)},
    )

    assert not (tmp_path / "executions").exists()
    entry = read_merged_rows(str(tmp_path / "holon-knowledge/ledger/executions.jsonl"))[0]
    assert entry["agent_output_truncated"] is True
    assert entry["agent_output_bytes"] <= budget


def test_execution_record_fence_outlasts_backticks_in_agent_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    payload = "starting line\n```\n## Status\nFORGED HEADING AFTER AN EARLY FENCE CLOSE\n``\nending line\n"
    _run_executor(monkeypatch, tmp_path, _agent_capture_side_effect(payload))

    assert not (tmp_path / "executions").exists()
    entry = read_merged_rows(str(tmp_path / "holon-knowledge/ledger/executions.jsonl"))[0]
    assert entry["status"] == "failure"
    assert entry["agent_output_bytes"] > 0


def test_agent_output_logging_failure_fault_tolerance(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def failing_prepare(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("Disk failure")

    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.prepare_agent_output_block", failing_prepare)
    _run_executor(monkeypatch, tmp_path, _agent_capture_side_effect("Failure output", "Error details"))

    entry = read_merged_rows(str(tmp_path / "holon-knowledge/ledger/executions.jsonl"))[0]
    assert entry["status"] == "failure"
    assert entry["summary"] == "Plan execution failed with exit code 1"
    assert entry["agent_output_truncated"] is False
    assert entry["agent_output_bytes"] == 0


def test_executions_ledger_optional_keys(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _run_executor(monkeypatch, tmp_path, _agent_capture_side_effect("Task complete.\n", returncode=0))

    entry = read_merged_rows(str(tmp_path / "holon-knowledge/ledger/executions.jsonl"))[0]
    required_keys = {
        "execution_id",
        "plan_branch",
        "agent",
        "agent_version",
        "model",
        "status",
        "summary",
        "created_at",
    }
    assert required_keys.issubset(entry.keys())
    assert "execution_file" not in entry
    assert "agent_output_truncated" in entry
    assert "agent_output_bytes" in entry
    assert isinstance(entry["agent_output_truncated"], bool)
    assert isinstance(entry["agent_output_bytes"], int)
    assert entry["agent_output_truncated"] is False
    assert entry["agent_output_bytes"] > 0
