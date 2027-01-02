from __future__ import annotations

import contextlib
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import sandbox_executor.entrypoint.executor.criterion_proof as criterion_proof
import sandbox_executor.entrypoint.executor.seams as executor_seams
from sandbox_executor.cli import main as cli_main
from sandbox_executor.entrypoint.executor import main as executor_main
from sandbox_executor.entrypoint.executor.criterion_proof import (
    CRITERION_PROOF_RUNS_FIELD,
    CRITERION_PROOF_SECONDS_FIELD,
    CRITERION_PROOF_UNPROVEN_FIELD,
)
from sandbox_executor.entrypoint.executor.criterion_proof_runs import (
    CRITERION_PROOF_BASE_SOURCE,
    CRITERION_PROOF_HEAD_SOURCE,
)
from sandbox_executor.flow import host_remote
from sandbox_executor.flow.stages import review as review_stage
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.resolver_result import TEST_RUNS_KEY
from sandbox_executor.turns import AuthoringOutcome, TurnResult

from tests.flow.helpers import _git

CRITERIA = [
    "feature_one returns 10",
    "feature_two returns 20",
    "feature_three returns 30",
]


@dataclass
class _Harness:
    root: Path
    origin: Path
    host: Path
    checkpoint: Path
    repair_prompts: list[str] = field(default_factory=list)
    review_started: bool = False
    executor_called: bool = False
    repair_mode: str = "leave_missing"

    def execution_summary_rows(self) -> list[dict[str, Any]]:
        ledger = self.host / "holon-knowledge" / "ledger" / "executions.jsonl"
        return [row for row in read_merged_rows(str(ledger)) if row.get("entry_type") == "summary"]


def _write_file(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _build_flow_repo(tmp_path: Path, *, execute_completed: bool = False) -> _Harness:
    origin = tmp_path / "origin.git"
    host = tmp_path / "host"
    origin.mkdir()
    _git(origin, "init", "--bare", "-q", "-b", "main")
    host.mkdir()
    _git(host, "init", "-q", "-b", "main")
    _git(host, "remote", "add", "origin", str(origin))
    _write_file(host / "pyproject.toml", '[tool.pytest.ini_options]\npythonpath = ["src"]\n')
    _write_file(
        host / "src" / "features.py",
        "def feature_one():\n    return 0\n\ndef feature_two():\n    return 0\n\ndef feature_three():\n    return 0\n",
    )
    _write_file(
        host / "tests" / "test_features.py",
        "from features import feature_one\n\ndef test_base():\n    assert feature_one() == 0\n",
    )
    _git(host, "add", "-A")
    _git(host, "commit", "-q", "-m", "initial")
    _git(host, "push", "-q", "-u", "origin", "main")

    intent_branch = "I-1-proof/_"
    plan_branch = "I-1-proof/P-1-proof/_"
    _git(host, "checkout", "-q", "-b", intent_branch)
    intent_row = {
        "intent_id": "I-1-proof",
        "slug": "proof",
        "branch": intent_branch,
        "target_branch": "main",
        "description": "Proof flow test",
        "goal": "Verify criterion proofs",
        "acceptance_criteria": CRITERIA,
        "status": "proposed",
        "created_at": "2027-01-01T00:00:00Z",
    }
    _write_file(host / "holon-knowledge" / "ledger" / "intents.jsonl", json.dumps(intent_row) + "\n")
    _git(host, "add", "-A")
    _git(host, "commit", "-q", "-m", "intent")
    _git(host, "push", "-q", "-u", "origin", intent_branch)

    _git(host, "checkout", "-q", "-b", plan_branch)
    plan_rel = "plans/I-1-proof/P-1-proof.md"
    _write_file(host / plan_rel, "# Plan\n\n## Touch Set\n\n- `src/features.py`\n\n## Step 1\n\nImplement.\n")
    plan_row = {
        "plan_id": "P-1-proof",
        "intent_branch": intent_branch,
        "plan_file": plan_rel,
        "agent": "claude-agent",
        "model": "claude-opus-4-6",
        "entropy": 2.0,
        "created_at": "2027-01-01T00:01:00Z",
    }
    _write_file(host / "holon-knowledge" / "ledger" / "plans.jsonl", json.dumps(plan_row) + "\n")
    _git(host, "add", "-A")
    _git(host, "commit", "-q", "-m", "plan")
    _git(host, "push", "-q", "-u", "origin", plan_branch)

    exec_branch = ""
    completed_stages = ["intent", "plan"]
    current_stage = "execute"
    if execute_completed:
        exec_branch = "I-1-proof/P-1-proof/E-1-codex-m/_"
        _git(host, "checkout", "-q", "-b", exec_branch)
        _write_file(host / "src" / "features.py", "def feature_one():\n    return 10\n")
        _git(host, "add", "-A")
        _git(host, "commit", "-q", "-m", "pre-existing execution")
        _git(host, "push", "-q", "-u", "origin", exec_branch)
        completed_stages.append("execute")
        current_stage = "review"

    checkpoint = tmp_path / "checkpoint.json"
    checkpoint_data = {
        "schema_version": 1,
        "intent_slug": "proof",
        "current_stage": current_stage,
        "completed_stages": completed_stages,
        "context": {
            "intent_file": str(tmp_path / "intent.json"),
            "agent": "claude-agent",
            "model": "claude-opus-4-6",
            "target_branch": "main",
            "intent_branch": intent_branch,
            "plan_branch": plan_branch,
            "execution_branch": exec_branch,
            "skip_calibrate": True,
            "auto_calibrate": False,
            "logs": [],
        },
    }
    _write_file(tmp_path / "intent.json", json.dumps(intent_row))
    _write_file(checkpoint, json.dumps(checkpoint_data))
    return _Harness(tmp_path, origin, host, checkpoint)


def _write_initial_implementation(repo: Path, notes_rel: str) -> None:
    _write_file(
        repo / "src" / "features.py",
        "def feature_one():\n    return 10\n\n"
        "def feature_two():\n    return 20\n\n"
        "def feature_three():\n    return 30\n",
    )
    _write_file(
        repo / "tests" / "test_features.py",
        "from features import feature_one, feature_two, feature_three\n\n"
        "def test_one():\n    assert feature_one() == 10\n\n"
        "def test_two():\n    assert feature_two() == 20\n\n"
        "def test_three():\n    assert feature_three() == 30\n",
    )
    notes = (
        "# Execution Record\n\n"
        "## Summary\n\nImplemented features.\n\n"
        "## Actual Metrics\n\n"
        "| metric | value |\n| --- | --- |\n| success_actual | 1.0 |\n"
        "| entropy_actual | 1.0 |\n| impact_actual | 10.0 |\n| cost_actual | 1.0 |\n"
        "| learning_value_actual | 1.0 |\n\n"
        "## Acceptance Criteria Proof\n\n"
        f"- Criterion: {CRITERIA[0]}\n"
        "- Tests: tests/test_features.py::test_one\n"
        "- Entry point: features.feature_one\n\n"
        f"- Criterion: {CRITERIA[1]}\n"
        "- Tests: tests/test_features.py::test_two\n"
        "- Entry point: features.feature_two\n"
    )
    _write_file(repo / notes_rel, notes)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "implement features with two proofs")


class _FakeRunner:
    uses_stdin = False

    def validate(self) -> None:
        return None

    def get_version(self) -> str:
        return "1.0.0"

    def build_command(self, prompt: str, _model: str) -> list[str]:
        return ["fake-agent", prompt]


def _make_fake_repair(harness: _Harness) -> Any:
    def fake_repair(repo_dir: str, _agent: str, _model: str, prompt: str) -> Any:
        harness.repair_prompts.append(prompt)
        if harness.repair_mode == "fix":
            notes_files = sorted((Path(repo_dir) / "executions").glob("E-*.md"))
            extra = (
                f"\n- Criterion: {CRITERIA[2]}\n"
                "- Tests: tests/test_features.py::test_three\n"
                "- Entry point: features.feature_three\n"
            )
            notes_files[-1].write_text(notes_files[-1].read_text(encoding="utf-8") + extra, encoding="utf-8")
            return None
        if harness.repair_mode == "fail":
            return SimpleNamespace(verdict="failed", reason="fake repair turn failed")
        return None

    return fake_repair


def _run_in_process_executor(
    harness: _Harness, role_args: list[str], worktree: str, monkeypatch: pytest.MonkeyPatch
) -> int:
    def fake_supervise(_build_cmd: Any, _prompt: str, **kwargs: Any) -> AuthoringOutcome:
        _write_initial_implementation(harness.host, str(kwargs["artefact_rel"]))
        return AuthoringOutcome(turns=[TurnResult(returncode=0, stdout="ok", stderr="")], report=None)

    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(harness.root / "gitconfig"))
    monkeypatch.setattr(executor_seams, "get_workspace_dir", lambda: worktree)
    monkeypatch.setattr(executor_seams, "workspace_mounted", lambda: True)
    monkeypatch.setattr(executor_seams, "get_runner", lambda _name: _FakeRunner())
    monkeypatch.setattr(executor_seams, "supervise_authoring_turn", fake_supervise)
    monkeypatch.setattr(
        executor_seams,
        "measure_run_tests",
        lambda *_a, **_kw: {
            "test_pass_rate": 1.0,
            "tests_passed": 3,
            "tests_failed": 0,
            "tests_errored": 0,
            "test_exit_code": 0,
            "test_source": "stage_3",
        },
    )
    monkeypatch.setattr(executor_seams, "converge_prettier", lambda *_a, **_kw: None)
    monkeypatch.setattr(executor_seams, "format_execution_notes", lambda *_a, **_kw: False)
    monkeypatch.setattr(criterion_proof, "run_agent_turn", _make_fake_repair(harness))
    old_argv = list(sys.argv)
    try:
        sys.argv = ["executor.py", *role_args]
        with contextlib.suppress(SystemExit):
            executor_main()
        return 0
    finally:
        sys.argv = old_argv


def _wire_fake_agents(harness: _Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(harness.host)
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", sys.prefix)
    monkeypatch.setenv("UV_NO_SYNC", "1")
    monkeypatch.setenv("HOLON_AGENT", "claude-agent")
    monkeypatch.setenv("HOLON_MODEL", "claude-opus-4-6")
    monkeypatch.setattr(host_remote, "PUSH_BACKOFF_SECONDS", 0.0)
    monkeypatch.setattr("sandbox_executor.flow.stages.execute.memory_admission_refusal", lambda *_a, **_kw: None)
    monkeypatch.setattr("sandbox_executor.flow.stages.execute.at_stage_boundary", lambda *_a, **_kw: None)

    def fake_dispatch(role: str, _runner: str, _model: str, role_args: list[str], **kwargs: Any) -> int:
        if role == "executor":
            harness.executor_called = True
            worktree = str(kwargs.get("target_worktree") or harness.host)
            return _run_in_process_executor(harness, role_args, worktree, monkeypatch)
        return 0

    def fake_review(_context: Any) -> Any:
        harness.review_started = True
        from sandbox_executor.flow.context import FlowStage, StageResult, StageStatus

        return StageResult(stage=FlowStage.REVIEW, status=StageStatus.SUCCESS)

    monkeypatch.setattr("sandbox_executor.launcher.role_dispatch.dispatch_role_agent", fake_dispatch)
    monkeypatch.setattr("sandbox_executor.cli.dispatch_role_agent", fake_dispatch)
    monkeypatch.setattr(review_stage, "run_review_stage", fake_review)
    monkeypatch.setattr("sandbox_executor.flow.pipeline.run_review_stage", fake_review)


def _run_flow_cli(harness: _Harness, monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(
        sys,
        "argv",
        ["holon", "flow", "--checkpoint", str(harness.checkpoint), "--skip-calibrate"],
    )
    with pytest.raises(SystemExit) as exc:
        cli_main()
    return int(exc.value.code)


def test_flow_missing_proof_gives_one_repair_turn_reports_unproven_and_enters_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    harness = _build_flow_repo(tmp_path)
    harness.repair_mode = "leave_missing"
    _wire_fake_agents(harness, monkeypatch)

    exit_code = _run_flow_cli(harness, monkeypatch)

    output = capsys.readouterr().out
    assert exit_code == 0
    assert harness.review_started is True
    assert len(harness.repair_prompts) == 1
    assert CRITERIA[2] in harness.repair_prompts[0]
    assert f"Criterion proof not proven: {CRITERIA[2]}" in output
    assert "Criterion proof: 4 extra test run(s)" in output
    rows = harness.execution_summary_rows()
    assert rows[-1]["status"] == "success"
    assert rows[-1][CRITERION_PROOF_UNPROVEN_FIELD][0]["criterion"] == CRITERIA[2]
    assert rows[-1][CRITERION_PROOF_RUNS_FIELD] == 4
    assert isinstance(rows[-1][CRITERION_PROOF_SECONDS_FIELD], float)
    proof_sources = [
        entry["source"] for entry in rows[-1][TEST_RUNS_KEY] if entry["source"].startswith("criterion_proof_")
    ]
    assert proof_sources == [
        CRITERION_PROOF_HEAD_SOURCE,
        CRITERION_PROOF_BASE_SOURCE,
        CRITERION_PROOF_HEAD_SOURCE,
        CRITERION_PROOF_BASE_SOURCE,
    ]


def test_flow_repair_turn_fixes_missing_proof_and_clears_unproven_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    harness = _build_flow_repo(tmp_path)
    harness.repair_mode = "fix"
    _wire_fake_agents(harness, monkeypatch)

    exit_code = _run_flow_cli(harness, monkeypatch)

    output = capsys.readouterr().out
    assert exit_code == 0
    assert harness.review_started is True
    assert len(harness.repair_prompts) == 1
    assert f"Criterion proof not proven: {CRITERIA[2]}" not in output
    rows = harness.execution_summary_rows()
    assert rows[-1]["status"] == "success"
    assert rows[-1][CRITERION_PROOF_UNPROVEN_FIELD] == []


def test_flow_failing_repair_turn_warns_reports_unproven_and_enters_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    harness = _build_flow_repo(tmp_path)
    harness.repair_mode = "fail"
    _wire_fake_agents(harness, monkeypatch)

    exit_code = _run_flow_cli(harness, monkeypatch)

    captured = capsys.readouterr()
    assert exit_code == 0
    assert harness.review_started is True
    assert len(harness.repair_prompts) == 1
    assert "fake repair turn failed" in captured.err
    assert f"Criterion proof not proven: {CRITERIA[2]}" in captured.out
    rows = harness.execution_summary_rows()
    assert rows[-1]["status"] == "success"
    assert rows[-1][CRITERION_PROOF_UNPROVEN_FIELD][0]["criterion"] == CRITERIA[2]


def test_flow_checkpoint_with_completed_execute_resumes_directly_to_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _build_flow_repo(tmp_path, execute_completed=True)
    _wire_fake_agents(harness, monkeypatch)

    exit_code = _run_flow_cli(harness, monkeypatch)

    assert exit_code == 0
    assert harness.executor_called is False
    assert harness.repair_prompts == []
    assert harness.review_started is True
