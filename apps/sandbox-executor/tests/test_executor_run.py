from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import UTC
from pathlib import Path
from types import SimpleNamespace

import pytest
import sandbox_executor.entrypoint.executor.run as run_module
from sandbox_executor.budgets import BudgetBreach
from sandbox_executor.entrypoint import executor
from sandbox_executor.entrypoint.execution_args import ExecutionArgs
from sandbox_executor.entrypoint.executor import seams
from sandbox_executor.entrypoint.executor.agent_output import AgentOutputRecorder
from sandbox_executor.entrypoint.executor.outcome import OutcomeRecorder, WorkChecker
from sandbox_executor.entrypoint.executor.pre_push import PrePushPublisher
from sandbox_executor.entrypoint.executor.run import ExecutionRun
from sandbox_executor.entrypoint.executor.sub_intents import SubIntentRecorder
from sandbox_executor.ledger import read_merged_rows, read_merged_text
from sandbox_executor.ledger.order import parse_created_at
from sandbox_executor.turns import TurnResult

from tests.executor_fixtures import (
    VALID_NOTES,
    _agent_turns_use_run_cmd,  # noqa: F401  (autouse fixture)
    _cuts_branch,
    _salvage_add,
    _unscoped_add_all,
    _validate_stub,
    _workspace_is_mounted,  # noqa: F401  (autouse fixture)
)


class _FakeRunner:
    def __init__(self, cmd: list[str] | None = None, version: str = "1.0.0", *, echo_prompt: bool = False) -> None:
        self._cmd = cmd or ["agy", "--model", "gemini-3.5-flash", "prompt"]
        self._version = version
        self._echo_prompt = echo_prompt
        self.validate_calls = 0
        self.build_cmd_calls = 0

    def get_version(self) -> str:
        return self._version

    def validate(self) -> None:
        self.validate_calls += 1

    def build_cmd(self, *_args: object, **_kwargs: object) -> list[str]:
        self.build_cmd_calls += 1
        if self._echo_prompt:
            return ["agy", str(_args[3])]
        return list(self._cmd)


@dataclass(frozen=True)
class _NotesTurn:
    content: str | None
    returncode: int = 0
    stop_reason: str | None = None
    breach: BudgetBreach | None = None
    stdout: str = ""
    stderr: str = ""


def _completed_process(returncode: int = 0, stdout: str = "", stderr: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def _write_plan_rows(cwd: str, rows: list[dict[str, object]]) -> None:
    ledger_dir = os.path.join(cwd, "holon-knowledge/ledger")
    os.makedirs(ledger_dir, exist_ok=True)
    with open(os.path.join(ledger_dir, "plans.jsonl"), "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row) + "\n")


def _run_incremental_notes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    turns: list[_NotesTurn],
    env: dict[str, str] | None = None,
) -> dict[str, object]:
    scripted = list(turns)
    prompts: list[str] = []
    git_cmds: list[list[str]] = []

    def fake_run_cmd(args: list[str], cwd: str | None = None, **_kwargs: object) -> SimpleNamespace:
        git_cmds.append(list(args))
        if _cuts_branch(args) and cwd is not None:
            _write_plan_rows(cwd, [{"plan_id": "P-123", "intent_branch": "I-456/_", "entropy": 2.0}])
        # why: #95 empty-diff guard treats notes alone as an empty diff, so the agent also changes a source file
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return _completed_process(0, "plan-tip-sha\n")
        if "diff" in args and "--name-only" in args:
            return _completed_process(0, "executions/E-1-agent-model.md\0src/app.py\0")
        return _completed_process(0)

    def fake_run_turn(cmd: list[str], **kwargs: object) -> TurnResult:
        prompts.append(cmd[-1])
        assert scripted, "executor ran more agent turns than scripted"
        spec = scripted.pop(0)
        watch_path = str(kwargs["watch_path"])
        if spec.content is not None:
            os.makedirs(os.path.dirname(watch_path), exist_ok=True)
            with open(watch_path, "a", encoding="utf-8") as f:
                f.write(spec.content)
        return TurnResult(
            returncode=spec.returncode,
            stop_reason=spec.stop_reason,
            breach=spec.breach,
            stdout=spec.stdout,
            stderr=spec.stderr,
        )

    runner = _FakeRunner(echo_prompt=True)
    monkeypatch.setenv("HOLON_TARGET_WORKTREE", str(tmp_path))
    for key, value in (env or {}).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(seams, "run_cmd", fake_run_cmd)
    monkeypatch.setattr(seams, "run_turn", fake_run_turn)
    monkeypatch.setattr(seams, "get_runner", lambda *_args, **_kwargs: runner)
    monkeypatch.setattr(seams, "validate_mounted_workspace", _validate_stub)
    monkeypatch.setattr(sys, "argv", ["executor.py", "I-456/P-123/_", "antigravity-agent", "gemini-3.5-flash"])

    exit_code: object = 0
    try:
        executor.main()
    except SystemExit as exc:
        exit_code = exc.code
    captured = capsys.readouterr()
    entries = read_merged_rows(str(tmp_path / "holon-knowledge/ledger/executions.jsonl"))
    return {
        "exit_code": exit_code,
        "entries": entries,
        "prompts": prompts,
        "git_cmds": git_cmds,
        "stdout": captured.out,
        "stderr": captured.err,
    }


def _summary(run: dict[str, object]) -> dict[str, object]:
    entries = run["entries"]
    assert isinstance(entries, list)
    return next(e for e in entries if e.get("entry_type") == "summary")


def test_main_execution_flow(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    runner = _FakeRunner()

    def fake_run_cmd(args: list[str], cwd: str | None = None, **_kwargs: object) -> SimpleNamespace:
        if _cuts_branch(args) and cwd is not None:
            _write_plan_rows(
                cwd,
                [
                    {"plan_id": None},
                    {"plan_id": "P-123", "intent_branch": "I-456/_", "entropy": 2.0, "entropy_budget": 5.0},
                ],
            )
        return _completed_process(0, "OK")

    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.run_cmd", fake_run_cmd)
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.get_runner", lambda *_args, **_kwargs: runner)
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.validate_mounted_workspace", _validate_stub)
    monkeypatch.setenv("HOLON_TARGET_WORKTREE", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["executor.py", "I-456/P-123/_", "antigravity-agent", "gemini-3.5-flash"])

    executor.main()

    assert runner.validate_calls == 1
    assert runner.build_cmd_calls == 1
    content = read_merged_text(str(tmp_path / "holon-knowledge/ledger/executions.jsonl"))
    assert content is not None
    assert "P-123" in content
    assert "success" in content


def test_main_sweeps_locks_with_its_own_run_start_before_cutting_the_branch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runner = _FakeRunner()
    events: list[tuple[object, ...]] = []
    cut_branch = run_module.start_execution_branch

    def fake_run_cmd(args: list[str], cwd: str | None = None, **_kwargs: object) -> SimpleNamespace:
        if _cuts_branch(args) and cwd is not None:
            _write_plan_rows(
                cwd,
                [{"plan_id": "P-123", "intent_branch": "I-456/_", "entropy": 2.0, "entropy_budget": 5.0}],
            )
        return _completed_process(0, "OK")

    def record_sweep(repo_dir: str, *, run_started_at: float | None = None) -> None:
        events.append(("sweep", repo_dir, run_started_at, time.time()))

    def record_branch(*args: object, **kwargs: object) -> str | None:
        events.append(("branch",))
        return cut_branch(*args, **kwargs)

    monkeypatch.setattr("sandbox_executor.entrypoint.executor.run.clear_abandoned_locks", record_sweep)
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.run.start_execution_branch", record_branch)
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.run_cmd", fake_run_cmd)
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.get_runner", lambda *_args, **_kwargs: runner)
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.validate_mounted_workspace", _validate_stub)
    monkeypatch.setenv("HOLON_TARGET_WORKTREE", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["executor.py", "I-456/P-123/_", "antigravity-agent", "gemini-3.5-flash"])
    test_started = time.time()

    executor.main()

    sweeps = [event for event in events if event[0] == "sweep"]
    assert len(sweeps) == 1
    _, repo_dir, run_started_at, sweep_time = sweeps[0]
    assert repo_dir == str(tmp_path)
    assert isinstance(run_started_at, float)
    assert isinstance(sweep_time, float)
    assert test_started <= run_started_at <= sweep_time
    assert events.index(sweeps[0]) < events.index(("branch",))


def test_main_converges_prettier_on_markdown_artifacts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    runner = _FakeRunner()
    converge_calls: list[tuple[list[str], dict[str, object]]] = []

    def fake_run_cmd(args: list[str], cwd: str | None = None, **_kwargs: object) -> SimpleNamespace:
        if _cuts_branch(args) and cwd is not None:
            _write_plan_rows(
                cwd,
                [{"plan_id": "P-123", "intent_branch": "I-456/_", "entropy": 2.0, "entropy_budget": 5.0}],
            )
        elif "status" in args and "--porcelain" in args:
            return _completed_process(0, " M docs/guide.md\n?? notes.md\n M src/code.py\n")
        return _completed_process(0, "OK")

    def fake_converge(files: list[str], **kwargs: object) -> None:
        converge_calls.append((list(files), kwargs))

    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.converge_prettier", fake_converge)
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.run_cmd", fake_run_cmd)
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.get_runner", lambda *_args, **_kwargs: runner)
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.validate_mounted_workspace", _validate_stub)
    monkeypatch.setenv("HOLON_TARGET_WORKTREE", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["executor.py", "I-456/P-123/_", "antigravity-agent", "gemini-3.5-flash"])

    executor.main()

    assert len(converge_calls) == 1
    call_files, call_kwargs = converge_calls[0]
    assert "docs/guide.md" in call_files
    assert "notes.md" in call_files
    assert "src/code.py" not in call_files
    assert not any(f.startswith("executions/") for f in call_files)
    assert call_kwargs.get("repo_dir") == str(tmp_path)


def test_main_custom_holon_repo_dir_not_deleted(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    runner = _FakeRunner()
    custom_dir = tmp_path / "custom_repo"
    custom_dir.mkdir()

    monkeypatch.setattr(
        "sandbox_executor.entrypoint.executor.seams.run_cmd", lambda *_args, **_kwargs: _completed_process(0)
    )
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.get_runner", lambda *_args, **_kwargs: runner)
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.validate_mounted_workspace", _validate_stub)
    monkeypatch.setenv("HOLON_TARGET_WORKTREE", str(custom_dir))
    monkeypatch.setattr(sys, "argv", ["executor.py", "I-456/P-123/_", "antigravity-agent", "gemini-3.5-flash"])

    executor.main()
    assert custom_dir.exists()


def test_main_raises_exception_on_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    runner = _FakeRunner()

    def failing_run_cmd(*_args: object, **_kwargs: object) -> SimpleNamespace:
        raise subprocess.CalledProcessError(1, ["git", "checkout"])

    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.run_cmd", failing_run_cmd)
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.get_runner", lambda *_args, **_kwargs: runner)
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.validate_mounted_workspace", _validate_stub)
    monkeypatch.setenv("HOLON_TARGET_WORKTREE", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["executor.py", "I-456/P-123/_", "antigravity-agent", "gemini-3.5-flash"])

    with pytest.raises(subprocess.CalledProcessError):
        executor.main()
    assert "Execution failed:" in capsys.readouterr().err


def test_main_git_add_not_called_on_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    runner = _FakeRunner(cmd=["agy", "run"])
    recorded_cmds: list[list[str]] = []

    def fake_run_cmd(args: list[str], cwd: str | None = None, **_kwargs: object) -> SimpleNamespace:
        recorded_cmds.append(list(args))
        if _cuts_branch(args) and cwd is not None:
            _write_plan_rows(
                cwd,
                [{"plan_id": "P-123", "intent_branch": "I-456/_", "entropy": 2.0, "entropy_budget": 5.0}],
            )
        if "agy" in args:
            return _completed_process(1, "Failure stdout", "Failure stderr")
        return _completed_process(0)

    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.run_cmd", fake_run_cmd)
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.get_runner", lambda *_args, **_kwargs: runner)
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.validate_mounted_workspace", _validate_stub)
    monkeypatch.setenv("HOLON_TARGET_WORKTREE", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["executor.py", "I-456/P-123/_", "antigravity-agent", "gemini-3.5-flash"])

    executor.main()
    assert not _unscoped_add_all(recorded_cmds)


def _action_logging_run_cmd(args: list[str], cwd: str | None = None, **_kwargs: object) -> SimpleNamespace:
    if _cuts_branch(args) and cwd is not None:
        _write_plan_rows(
            cwd,
            [{"plan_id": "P-777", "intent_branch": "I-777/_", "entropy": 1.0, "entropy_budget": 5.0}],
        )
    if "agy" in args:
        return _completed_process(0, "Task complete.\n")
    if "diff" in args and "--cached" in args and "--quiet" in args:
        return _completed_process(1)
    if "rev-parse" in args and "--verify" in args and "HEAD^" in args:
        return _completed_process(0, "parent-commit-sha\n")
    if args[:3] == ["git", "rev-parse", "HEAD"]:
        return _completed_process(0, "plan-tip-sha\n")
    if "diff" in args and "--name-only" in args:
        return _completed_process(0, "src/feature.py\0")
    return _completed_process(0)


def test_execution_run_records_action_and_summary_records_with_entry_type(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runner = _FakeRunner(cmd=["agy", "run"], version="1.3.3")
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.run_cmd", _action_logging_run_cmd)
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.get_runner", lambda *_args, **_kwargs: runner)
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.validate_mounted_workspace", _validate_stub)
    monkeypatch.setattr(
        "sandbox_executor.entrypoint.executor.seams.get_workspace_dir", lambda *_args, **_kwargs: str(tmp_path)
    )
    for key, value in {
        "HOLON_TARGET_WORKTREE": str(tmp_path),
        "HOLON_ACTION_LOGGING": "1",
        "HOLON_ACTION_ORIGIN": "pr_review",
        "HOLON_REVIEW_SEVERITY": "critical",
        "HOLON_REVIEW_ITERATION": "2",
        "HOLON_REVIEW_FINDING_IDS": "FIND-777",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(sys, "argv", ["executor.py", "I-777/P-777/_", "antigravity-agent", "gemini-3.8-flash"])

    executor.main()

    entries = read_merged_rows(str(tmp_path / "holon-knowledge" / "ledger" / "executions.jsonl"))
    assert entries

    action_entries = [e for e in entries if e.get("entry_type") == "action"]
    summary_entries = [e for e in entries if e.get("entry_type") == "summary"]
    assert len(action_entries) >= 1
    assert len(summary_entries) == 1

    cmd_action = action_entries[0]
    assert cmd_action["entry_type"] == "action"
    assert cmd_action["event_type"] == "command_execution"
    assert cmd_action["action_origin"] == "pr_review"
    assert cmd_action["review_severity"] == "critical"
    assert cmd_action["review_iteration"] == 2
    assert cmd_action["review_finding_ids"] == ["FIND-777"]
    assert cmd_action["outcome"] == "success"

    summary = summary_entries[0]
    assert summary["entry_type"] == "summary"
    assert summary["status"] == "success"


def test_execution_run_stamps_a_zulu_timestamp_str() -> None:
    run = ExecutionRun(ExecutionArgs(plan_branch="I-1/P-1/_", agent_name="a", model_name="m", partial_branch=None))
    stamped = run.timestamp_str
    assert stamped.endswith("Z")
    instant = parse_created_at(stamped)
    assert instant is not None and instant.tzinfo is UTC


def test_prompt_carries_the_notes_write_protocol(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    run = _run_incremental_notes(monkeypatch, capsys, tmp_path, [_NotesTurn(VALID_NOTES)])
    prompts = run["prompts"]
    assert isinstance(prompts, list)
    assert "WRITE PROTOCOL" in prompts[0]
    assert "executions/E-" in prompts[0]


def test_valid_notes_after_truncated_final_message_count_as_success(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    run = _run_incremental_notes(
        monkeypatch, capsys, tmp_path, [_NotesTurn(VALID_NOTES, returncode=1, stop_reason="length")]
    )
    summary = _summary(run)
    assert summary["status"] == "success"
    assert summary["execution_notes_valid"] is True
    assert "treating the exit status as informational" in str(run["stdout"])
    assert _unscoped_add_all(run["git_cmds"])
    assert re.search(r"execute: ok \(\d+\.\d min / 45 min\)", str(run["stdout"]))


def test_missing_notes_logs_warning_without_failing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    run = _run_incremental_notes(monkeypatch, capsys, tmp_path, [_NotesTurn(None)])
    summary = _summary(run)
    assert summary["status"] == "success"
    assert summary["execution_notes_valid"] is False
    assert "WARNING: agent did not write executions/E-" in str(run["stderr"])
    assert len(run["prompts"]) == 1


def test_partial_notes_trigger_one_targeted_reprompt(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    partial = VALID_NOTES.split("## Tests Run")[0]
    run = _run_incremental_notes(
        monkeypatch, capsys, tmp_path, [_NotesTurn(partial), _NotesTurn("## Tests Run\n\n- passed\n")]
    )
    assert len(run["prompts"]) == 2
    reprompt = run["prompts"][1]
    assert "`## Tests Run`" in reprompt
    assert "`## Summary`" not in reprompt.split("missing required content")[-1]
    assert "Do not modify any code" in reprompt
    assert _summary(run)["execution_notes_valid"] is True


def test_budget_failure_records_one_act_budget_and_exits_non_zero(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    stall = BudgetBreach("execute", "stall", 90, 92)
    run = _run_incremental_notes(
        monkeypatch,
        capsys,
        tmp_path,
        [_NotesTurn("# Execution Record: E-1\n", breach=stall), _NotesTurn(None, breach=stall)],
    )
    assert run["exit_code"] == 1
    budget = [e for e in run["entries"] if str(e.get("action_id", "")).startswith("ACT-BUDGET-")]
    assert len(budget) == 1
    assert budget[0]["stage"] == "execute"
    assert budget[0]["budget_name"] == "stall"
    assert budget[0]["outcome"] == "failure"
    assert _summary(run)["status"] == "failure"
    add_cmds = [c for c in run["git_cmds"] if c[:2] == ["git", "add"]]
    assert any(arg.startswith("executions/E-") for c in add_cmds if c[2] != "-A" for arg in c)
    assert _salvage_add(add_cmds)
    assert not _unscoped_add_all(add_cmds)


def test_breach_then_notes_only_resume_is_not_success(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    turn_breach = BudgetBreach("execute", "turn", 300, 301)
    head = VALID_NOTES.split("## Steps Executed")[0]
    tail = "## Steps Executed" + VALID_NOTES.split("## Steps Executed")[1]
    run = _run_incremental_notes(
        monkeypatch,
        capsys,
        tmp_path,
        [_NotesTurn(head, returncode=-15, breach=turn_breach), _NotesTurn(tail, returncode=0)],
    )
    assert len(run["prompts"]) == 2
    assert "Do not modify any code" in run["prompts"][1]
    summary = _summary(run)
    assert summary["status"] == "failure"
    assert "turn budget" in str(summary["summary"])
    budget = [e for e in run["entries"] if str(e.get("action_id", "")).startswith("ACT-BUDGET-")]
    assert len(budget) == 1
    assert budget[0]["budget_name"] == "turn"
    assert "implementation turn did not finish" in budget[0]["action"]
    assert run["exit_code"] == 1
    add_cmds = [c for c in run["git_cmds"] if c[:2] == ["git", "add"]]
    assert not _unscoped_add_all(add_cmds)
    commits = [c for c in run["git_cmds"] if c[:2] == ["git", "commit"]]
    assert all("completed for plan" not in " ".join(c) for c in commits)


def test_breached_notes_only_reprompt_after_clean_implementation_turn_is_success(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    partial = VALID_NOTES.split("## Tests Run")[0]
    stall = BudgetBreach("execute", "stall", 90, 91)
    run = _run_incremental_notes(
        monkeypatch, capsys, tmp_path, [_NotesTurn(partial), _NotesTurn(None, returncode=-15, breach=stall)]
    )
    assert len(run["prompts"]) == 2
    summary = _summary(run)
    assert summary["status"] == "success"
    assert summary["execution_notes_valid"] is True
    assert run["exit_code"] == 0
    assert not [e for e in run["entries"] if str(e.get("action_id", "")).startswith("ACT-BUDGET-")]
    assert _unscoped_add_all(run["git_cmds"])
    assert "notes-only follow-up turn stopped" in str(run["stderr"])


def test_breached_reprompt_with_unusable_notes_after_clean_implementation_turn_is_success(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    stall = BudgetBreach("execute", "stall", 90, 91)
    run = _run_incremental_notes(
        monkeypatch,
        capsys,
        tmp_path,
        [_NotesTurn("# Execution Record: E-1\n"), _NotesTurn(None, returncode=-15, breach=stall)],
    )
    summary = _summary(run)
    assert summary["status"] == "success"
    assert summary["execution_notes_valid"] is False
    assert run["exit_code"] == 0
    assert not [e for e in run["entries"] if str(e.get("action_id", "")).startswith("ACT-BUDGET-")]


def test_breach_without_stage_time_for_resume_does_not_claim_a_resume(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    stage = BudgetBreach("execute", "stage", 2700, 2700)
    run = _run_incremental_notes(
        monkeypatch,
        capsys,
        tmp_path,
        [_NotesTurn("# Execution Record: E-1\n", returncode=-15, breach=stage)],
        env={"HOLON_STAGE_BUDGET_SECONDS": "0.000001"},
    )
    assert len(run["prompts"]) == 1
    budget = [e for e in run["entries"] if str(e.get("action_id", "")).startswith("ACT-BUDGET-")]
    assert len(budget) == 1
    assert "resume did not recover" not in budget[0]["action"]
    assert run["exit_code"] == 1


def test_ledger_output_and_error_context_describe_the_implementation_turn(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    partial = VALID_NOTES.split("## Tests Run")[0]
    impl_out = "implementation output line\n" * 20
    run = _run_incremental_notes(
        monkeypatch,
        capsys,
        tmp_path,
        [
            _NotesTurn(partial, returncode=1, stop_reason="length", stdout=impl_out, stderr="impl err"),
            _NotesTurn("## Tests Run\n\n- passed\n", returncode=0, stdout="ok\n"),
        ],
        env={"HOLON_ACTION_LOGGING": "1"},
    )
    summary = _summary(run)
    assert summary["agent_output_bytes"] == len((impl_out + "impl err").encode("utf-8"))
    actions = [e for e in run["entries"] if e.get("event_type") == "command_execution"]
    assert len(actions) == 1
    assert "impl err" in actions[0]["error_context"]


def test_missing_notes_warning_does_not_claim_output_is_in_the_ledger(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    run = _run_incremental_notes(monkeypatch, capsys, tmp_path, [_NotesTurn(None)])
    assert "agent output captured in the execution ledger" not in str(run["stderr"])
    assert "agent_output_bytes" in str(run["stderr"])


def test_breach_with_complete_notes_is_not_success(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    stage = BudgetBreach("execute", "stage", 2700, 2700)
    run = _run_incremental_notes(monkeypatch, capsys, tmp_path, [_NotesTurn(VALID_NOTES, returncode=-15, breach=stage)])
    assert len(run["prompts"]) == 1
    assert _summary(run)["status"] == "failure"
    assert run["exit_code"] == 1
    assert re.search(r"execute: failed \(\d+\.\d min / 45 min\)", str(run["stdout"]))


def test_generic_exit_one_with_usable_notes_is_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    run = _run_incremental_notes(monkeypatch, capsys, tmp_path, [_NotesTurn(VALID_NOTES, returncode=1)])
    summary = _summary(run)
    assert summary["status"] == "failure"
    assert "treating the exit status as informational" not in str(run["stdout"])
    assert not _unscoped_add_all(run["git_cmds"])
    assert _salvage_add(run["git_cmds"])


def test_truncation_with_incomplete_notes_is_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    partial = VALID_NOTES.split("## Tests Run")[0]
    run = _run_incremental_notes(
        monkeypatch,
        capsys,
        tmp_path,
        [_NotesTurn(partial, returncode=1, stop_reason="length"), _NotesTurn(None, returncode=0)],
    )
    assert _summary(run)["status"] == "failure"


def test_execution_run_composes_explicit_collaborators_without_mixin_inheritance() -> None:
    assert ExecutionRun.__bases__ == (object,)

    run = ExecutionRun(ExecutionArgs("I-1/P-1/_", "antigravity-agent", "gemini-3.5-flash", None))

    assert isinstance(run.sub_intents, SubIntentRecorder)
    assert isinstance(run.agent_output, AgentOutputRecorder)
    assert isinstance(run.work_checker, WorkChecker)
    assert isinstance(run.outcome_recorder, OutcomeRecorder)
    assert isinstance(run.pre_push, PrePushPublisher)
    assert run.sub_intents._run is run
    assert run.agent_output._run is run
    assert run.work_checker._run is run
    assert run.outcome_recorder._run is run
    assert run.pre_push._run is run


@pytest.mark.parametrize(
    ("skip_agent", "expected_calls"),
    [
        (
            False,
            [
                "prepare_workspace",
                "load_plan",
                "sub_intents.record_decision",
                "run_turns",
                "work_checker.check_work",
                "work_checker.salvage",
                "outcome_recorder.record_ledger",
                "stage_changes",
                "commit_steps",
                "pre_push.record_branch",
                "exit:False",
            ],
        ),
        (
            True,
            [
                "prepare_workspace",
                "load_plan",
                "sub_intents.record_decision",
                "commit_steps",
                "pre_push.record_branch",
                "exit:True",
            ],
        ),
    ],
)
def test_run_steps_delegates_to_collaborators_in_order(
    monkeypatch: pytest.MonkeyPatch, skip_agent: bool, expected_calls: list[str]
) -> None:
    run = ExecutionRun(ExecutionArgs("I-1/P-1/_", "antigravity-agent", "gemini-3.5-flash", None))
    calls: list[str] = []

    def record(name: str, result: object = None) -> object:
        calls.append(name)
        return result

    monkeypatch.setattr(run, "prepare_workspace", lambda: record("prepare_workspace"))
    monkeypatch.setattr(run, "load_plan", lambda: record("load_plan"))
    monkeypatch.setattr(run, "run_turns", lambda: record("run_turns"))
    monkeypatch.setattr(run, "stage_changes", lambda: record("stage_changes"))
    monkeypatch.setattr(run, "commit_steps", lambda: record("commit_steps", True))
    monkeypatch.setattr(run, "_exit_with_status", lambda skipped: record(f"exit:{skipped}"))
    run.sub_intents = SimpleNamespace(record_decision=lambda: record("sub_intents.record_decision", skip_agent))
    run.work_checker = SimpleNamespace(
        check_work=lambda: record("work_checker.check_work"),
        salvage=lambda: record("work_checker.salvage"),
    )
    run.outcome_recorder = SimpleNamespace(record_ledger=lambda: record("outcome_recorder.record_ledger"))
    run.pre_push = SimpleNamespace(record_branch=lambda: record("pre_push.record_branch"))

    run._run_steps()

    assert calls == expected_calls


def test_run_turns_delegates_agent_output_collaborator_in_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run = ExecutionRun(ExecutionArgs("I-1/P-1/_", "antigravity-agent", "gemini-3.5-flash", None))
    run.repo_dir = str(tmp_path)
    run.exec_id = "E-1"
    run.plan_data = {"plan_id": "P-1"}
    run.plan_content = "# Plan"
    run.intent_data = {"slug": "test", "goal": "test"}
    calls: list[str] = []

    monkeypatch.setattr(run, "_supervise_authoring", lambda _base, _full, _turn: calls.append("supervise_authoring"))
    monkeypatch.setattr(run, "_record_budget_failure", lambda: calls.append("record_budget_failure"))
    run.agent_output = SimpleNamespace(
        resolve_action_provenance=lambda: calls.append("agent_output.resolve_action_provenance"),
        record_agent_action=lambda: calls.append("agent_output.record_agent_action"),
        capture_agent_output=lambda: calls.append("agent_output.capture_agent_output"),
    )

    run.run_turns()

    assert calls == [
        "supervise_authoring",
        "record_budget_failure",
        "agent_output.resolve_action_provenance",
        "agent_output.record_agent_action",
        "agent_output.capture_agent_output",
    ]
