import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from sandbox_executor.entrypoint import executor
from sandbox_executor.entrypoint.empty_diff_excerpt import (
    EMPTY_DIFF_EXCERPT_CHARS,
    format_empty_diff_excerpt,
)
from sandbox_executor.entrypoint.executor import seams
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.stages.empty_diff_outcome import empty_diff_failure
from sandbox_executor.git import EMPTY_DIFF_FAILURE_REASON, EMPTY_DIFF_STATUS
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.turns import TurnResult


def _turn_via_run_cmd(cmd, **kwargs):
    res = seams.run_cmd(cmd, cwd=kwargs.get("cwd"), check=False)
    stdout = res.stdout if isinstance(getattr(res, "stdout", None), str) else ""
    stderr = res.stderr if isinstance(getattr(res, "stderr", None), str) else ""
    returncode = res.returncode if isinstance(getattr(res, "returncode", None), int) else 0
    return TurnResult(returncode=returncode, stdout=stdout, stderr=stderr)


@pytest.fixture(autouse=True)
def _agent_turns_use_run_cmd(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(seams, "run_turn", _turn_via_run_cmd)


@pytest.fixture(autouse=True)
def _workspace_is_mounted(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(seams, "workspace_mounted", lambda *_args, **_kwargs: True)


def _cuts_branch(args) -> bool:
    return list(args[:3]) == ["git", "checkout", "-b"]


def _fake_token(prefix: str, body: str = "9f3Aq7ZxR2tKp8Wm") -> str:
    return prefix + "NOTREAL_not-a-live-key_" + body


class _FakeRunner:
    def validate(self) -> None:
        return None

    def get_version(self) -> str:
        return "1.0.0"

    def build_cmd(self, *_args, **_kwargs) -> list[str]:
        return ["agy", "--model", "gemini-3.5-flash", "prompt"]


@pytest.fixture
def run_main_and_capture_stderr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    def _run(diff_stdout: str, agent_stdout: str = "OK", tip_stdout: str = "tip-sha\n"):
        fake_runner = _FakeRunner()

        def fake_run_cmd(args, cwd=None, **kwargs):
            if _cuts_branch(args):
                ledger_dir = os.path.join(cwd, "holon-knowledge/ledger")
                os.makedirs(ledger_dir, exist_ok=True)
                with open(os.path.join(ledger_dir, "plans.jsonl"), "w") as f:
                    f.write(json.dumps({"plan_id": "P-123", "intent_branch": "I-456/_", "entropy": 2.0}) + "\n")
            if args[:3] == ["git", "rev-parse", "HEAD"]:
                return subprocess.CompletedProcess(args, 0 if tip_stdout else 1, stdout=tip_stdout, stderr="")
            if "diff" in args and "--name-only" in args:
                return subprocess.CompletedProcess(args, 0, stdout=diff_stdout, stderr="")
            if "ls-files" in args and "--others" in args:
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
            if args == ["agy", "--model", "gemini-3.5-flash", "prompt"]:
                return subprocess.CompletedProcess(args, 0, stdout=agent_stdout, stderr="")
            return subprocess.CompletedProcess(args, 0, stdout="OK", stderr="")

        with monkeypatch.context() as patcher:
            patcher.setattr(seams, "run_cmd", fake_run_cmd)
            patcher.setattr(seams, "get_runner", lambda *_args, **_kwargs: fake_runner)
            patcher.setattr(seams, "validate_mounted_workspace", lambda *_args: tip_stdout.strip())
            patcher.setenv("HOLON_TARGET_WORKTREE", str(tmp_path))
            patcher.setattr(sys, "argv", ["executor.py", "I-456/P-123/_", "antigravity-agent", "gemini-3.5-flash"])
            capsys.readouterr()
            executor.main()
            stderr = capsys.readouterr().err
            rows = read_merged_rows(os.path.join(str(tmp_path), "holon-knowledge/ledger/executions.jsonl"))
        summaries = [r for r in rows if r.get("entry_type") == "summary"]
        return summaries, stderr

    return _run


def test_main_empty_diff_stderr_excerpt_non_empty_output(run_main_and_capture_stderr):
    agent_out = "Starting task\nWaiting for background task...\nTimeout reached without diff."
    summaries, stderr = run_main_and_capture_stderr("plans/P-123.md\0", agent_stdout=agent_out)
    assert len(summaries) == 1
    assert summaries[0]["status"] == "failed"
    assert summaries[0]["failure_reason"] == "empty_diff"
    assert "agent_output_bytes" in summaries[0]
    assert "agent_output_text" not in summaries[0]
    for val in summaries[0].values():
        assert "Timeout reached without diff" not in str(val)
    assert "Error: " in stderr
    assert "Agent output tail (last " in stderr
    assert "Timeout reached without diff." in stderr


def test_main_empty_diff_stderr_excerpt_empty_output(run_main_and_capture_stderr):
    summaries, stderr = run_main_and_capture_stderr("plans/P-123.md\0", agent_stdout="")
    assert len(summaries) == 1
    assert summaries[0]["status"] == "failed"
    assert summaries[0]["failure_reason"] == "empty_diff"
    assert "Error: " in stderr
    assert "Agent output tail" not in stderr


def test_main_diff_unverified_no_stderr_excerpt(run_main_and_capture_stderr):
    summaries, stderr = run_main_and_capture_stderr("src/app.py\0", tip_stdout="", agent_stdout="Some agent output\n")
    assert len(summaries) == 1
    assert summaries[0]["status"] == "failed"
    assert summaries[0]["failure_reason"] == "diff_unverified"
    assert "Error: " in stderr
    assert "Agent output tail" not in stderr


def test_main_success_no_stderr_excerpt(run_main_and_capture_stderr):
    summaries, stderr = run_main_and_capture_stderr("src/app.py\0", agent_stdout="Agent completed task successfully\n")
    assert len(summaries) == 1
    assert summaries[0]["status"] == "success"
    assert "failure_reason" not in summaries[0]
    assert "Error: " not in stderr
    assert "Agent output tail" not in stderr
    assert "agent_output_bytes" in summaries[0]


def test_format_empty_diff_excerpt_empty_and_whitespace():
    assert format_empty_diff_excerpt("", 0) is None
    assert format_empty_diff_excerpt("   \n\t  \n", 12) is None


def test_format_empty_diff_excerpt_bounds_to_500_chars_and_redacts():
    assert EMPTY_DIFF_EXCERPT_CHARS == 500
    token = _fake_token("ghp_")
    head = "HEAD_" * 100
    tail = "TAIL_" * 100 + f" token={token} END"
    full = head + tail
    total_bytes = len(full.encode("utf-8"))

    res = format_empty_diff_excerpt(full, total_bytes)
    assert res is not None
    header, body = res.split("\n", 1)
    assert f"chars of redacted output, {total_bytes} bytes total):" in header
    assert len(body) <= 500
    assert "END" in body
    assert "HEAD_" not in body
    assert token not in body
    assert token not in res


def test_format_empty_diff_excerpt_redacts_token_straddling_cut():
    token = _fake_token("ghp_", "9f3Aq7ZxR2tKp8WmQ4vLs6Bn")
    suffix = token[8:]
    full = "x" * 1000 + " " + token + " " + "y" * (EMPTY_DIFF_EXCERPT_CHARS - len(suffix) - 1)
    res = format_empty_diff_excerpt(full, len(full.encode("utf-8")))
    assert res is not None
    assert suffix not in res
    assert token[-12:] not in res


def test_format_empty_diff_excerpt_redacts_key_value_straddling_cut():
    secret = "hunter2-Zq8vLm3RxT7pWk4N"
    full = "x" * 1000 + "\npassword=" + secret + " " + "y" * (EMPTY_DIFF_EXCERPT_CHARS - 10)
    res = format_empty_diff_excerpt(full, len(full.encode("utf-8")))
    assert res is not None
    assert secret[-8:] not in res


def _empty_diff_failure_error(tmp_path: Path, summary: str) -> str:
    context = FlowContext(
        repo_dir=str(tmp_path),
        plan_branch="I-1-x/P-2-antigravity-agent-gemini-4-hydrogen/_",
        intent_data={"slug": "x"},
        agent="antigravity-agent",
        model="gemini-4-hydrogen",
    )
    row = {"status": "failure", "summary": summary, "agent": "antigravity-agent", "model": "gemini-4-hydrogen"}
    base_payload = {"execution_id": "E-3", "status": "failure", "exit_code": 1}
    result = empty_diff_failure(context, "2026-12-04T05:00:00Z", "exec-branch", row, base_payload)
    assert result.payload["status"] == EMPTY_DIFF_STATUS
    assert result.payload["failure_reason"] == EMPTY_DIFF_FAILURE_REASON
    return str(result.error)


def test_stage3_failure_names_the_unknown_model_instead_of_an_empty_diff(tmp_path: Path) -> None:
    error = _empty_diff_failure_error(tmp_path, "Plan execution failed with exit code 1 (unknown model)")
    assert error.startswith(
        "Execute stage failed: the runner did not recognise model 'gemini-4-hydrogen' (antigravity-agent); "
    )
    assert "Execute stage failed: Execution produced no changes" not in error


def test_stage3_failure_without_an_unknown_model_keeps_the_empty_diff_lead(tmp_path: Path) -> None:
    error = _empty_diff_failure_error(tmp_path, "Plan execution failed with exit code 1")
    assert error.startswith("Execute stage failed: Execution produced no changes")
