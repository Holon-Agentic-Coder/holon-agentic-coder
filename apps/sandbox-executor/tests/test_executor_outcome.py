from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor.entrypoint import executor
from sandbox_executor.entrypoint.execution_args import ExecutionArgs
from sandbox_executor.entrypoint.executor.outcome import classify_execution_outcome
from sandbox_executor.entrypoint.executor.pre_push import PrePushPublisher
from sandbox_executor.entrypoint.executor.run import ExecutionRun
from sandbox_executor.entrypoint.executor_targeted_run import TargetedSelectionInputs
from sandbox_executor.ledger import read_merged_rows, read_merged_rows_at_ref
from sandbox_executor.quota_park import QuotaStop, read_quota_stop
from sandbox_executor.turns import AuthoringOutcome, TurnResult

from tests.executor_fixtures import (
    _add_all_kinds,
    _agent_turns_use_run_cmd,  # noqa: F401  (autouse fixture)
    _cuts_branch,
    _run_executor_main,
    _validate_stub,
    _workspace_is_mounted,  # noqa: F401  (autouse fixture)
)
from tests.process_helpers import ProcessResult, checked_git

NOT_RECORDED_LINE = (
    "Error: plan I-456/P-123/_ was not executed: its entropy 8.0 exceeds the entropy budget 5.0 and it lists "
    "no sub-intent list. Its over_budget row was not recorded on an execution branch."
)


class _FakeRunner:
    def __init__(self, cmd: list[str] | None = None, version: str = "1.0.0") -> None:
        self._cmd = cmd or ["agy", "--model", "gemini-3.5-flash", "prompt"]
        self._version = version
        self.validate_calls = 0
        self.build_cmd_calls = 0

    def get_version(self) -> str:
        return self._version

    def validate(self) -> None:
        self.validate_calls += 1

    def build_cmd(self, *_args: object, **_kwargs: object) -> list[str]:
        self.build_cmd_calls += 1
        return list(self._cmd)


@dataclass
class _OverBudgetOptions:
    staged: bool = True
    has_parent: bool = True
    git_calls: list[list[str]] | None = None


def _run_main_with_agent_diff(
    monkeypatch: pytest.MonkeyPatch,
    work_dir: Path,
    diff_stdout: str,
    untracked_stdout: str = "",
    tip_stdout: str = "tip-sha\n",
) -> tuple[list[dict], list[list[str]]]:
    runner = _FakeRunner()
    recorded_argv: list[list[str]] = []

    def fake_run_cmd(args: list[str], cwd: str | None = None, **_kwargs: object) -> ProcessResult:
        recorded_argv.append(list(args))
        if _cuts_branch(args) and cwd is not None:
            ledger_dir = os.path.join(cwd, "holon-knowledge/ledger")
            os.makedirs(ledger_dir, exist_ok=True)
            with open(os.path.join(ledger_dir, "plans.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"plan_id": "P-123", "intent_branch": "I-456/_", "entropy": 2.0}) + "\n")
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return ProcessResult(0 if tip_stdout else 1, tip_stdout)
        if "diff" in args and "--name-only" in args:
            return ProcessResult(0, diff_stdout)
        if "ls-files" in args and "--others" in args:
            return ProcessResult(0, untracked_stdout)
        return ProcessResult(0, "OK")

    work_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.run_cmd", fake_run_cmd)
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.get_runner", lambda *_args, **_kwargs: runner)
    monkeypatch.setattr(
        "sandbox_executor.entrypoint.executor.seams.validate_mounted_workspace",
        lambda *_args: tip_stdout.strip(),
    )
    monkeypatch.setenv("HOLON_TARGET_WORKTREE", str(work_dir))
    monkeypatch.setattr(sys, "argv", ["executor.py", "I-456/P-123/_", "antigravity-agent", "gemini-3.5-flash"])

    executor.main()
    rows = read_merged_rows(str(work_dir / "holon-knowledge/ledger/executions.jsonl"))
    return [r for r in rows if r.get("entry_type") == "summary"], recorded_argv


def test_main_ledger_and_plan_only_diff_records_failed_and_skips_code_commit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    summaries, argv = _run_main_with_agent_diff(
        monkeypatch,
        tmp_path,
        "holon-knowledge/ledger/executions.jsonl\0plans/P-123.md\0",
        untracked_stdout="plans/notes.md\0",
    )
    assert len(summaries) == 1
    assert summaries[0]["status"] == "failed"
    assert summaries[0]["failure_reason"] == "empty_diff"
    assert "no changes outside holon-knowledge/ledger/, plans/ and executions/" in summaries[0]["summary"]
    assert "test_pass_rate" not in summaries[0]
    assert "unscoped" not in _add_all_kinds(argv)
    assert "salvage" in _add_all_kinds(argv)
    assert not any(c[:2] == ["git", "commit"] and "completed for plan" in " ".join(c) for c in argv)
    diff_calls = [cmd for cmd in argv if "diff" in cmd and "--name-only" in cmd]
    assert diff_calls and "tip-sha" in diff_calls[0]


def test_main_source_change_still_succeeds_and_stages_everything(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    summaries, argv = _run_main_with_agent_diff(
        monkeypatch, tmp_path, "holon-knowledge/ledger/executions.jsonl\0src/app.py\0"
    )
    assert summaries[0]["status"] == "success"
    assert "failure_reason" not in summaries[0]
    assert "unscoped" in _add_all_kinds(argv)


def test_main_records_measured_test_fields_on_success_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fields = {"test_pass_rate": 0.8, "tests_passed": 8, "tests_failed": 2, "tests_errored": 0, "test_exit_code": 1}
    monkeypatch.setattr(
        "sandbox_executor.entrypoint.executor.seams.measure_executor_tests",
        lambda _dir, _repo, status, **_kw: fields if status == "success" else {},
    )
    ok, _ = _run_main_with_agent_diff(monkeypatch, tmp_path / "ok", "src/app.py\0")
    empty, _ = _run_main_with_agent_diff(monkeypatch, tmp_path / "empty", "plans/P-123.md\0")
    assert ok[0]["test_pass_rate"] == 0.8
    assert ok[0]["test_exit_code"] == 1
    assert "test_pass_rate" not in empty[0]


def test_main_empty_diff_guard_fails_closed_without_plan_tip(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    summaries, argv = _run_main_with_agent_diff(monkeypatch, tmp_path, "src/app.py\0", tip_stdout="")
    assert summaries[0]["status"] == "failed"
    assert summaries[0]["failure_reason"] == "diff_unverified"
    # why: without a plan tip there is no diff base, so nothing is salvaged and nothing is staged wholesale.
    assert not any(cmd[:3] == ["git", "add", "-A"] for cmd in argv)


def _run_over_budget_main(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    sync_result: tuple[bool, str],
    options: _OverBudgetOptions | None = None,
) -> tuple[object, list[str], list[str], list[dict], list[str], _FakeRunner]:
    opts = options or _OverBudgetOptions()
    runner = _FakeRunner()
    plan_row = {"plan_id": "P-123", "intent_branch": "I-456/_", "entropy": 8.0, "entropy_budget": 5.0}

    def fake_run_cmd(args: list[str], cwd: str | None = None, **_kwargs: object) -> ProcessResult:
        if opts.git_calls is not None:
            opts.git_calls.append(list(args))
        result = ProcessResult(0)
        if _cuts_branch(args) and cwd is not None:
            ledger_dir = os.path.join(cwd, "holon-knowledge/ledger")
            os.makedirs(ledger_dir, exist_ok=True)
            with open(os.path.join(ledger_dir, "plans.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps(plan_row) + "\n")
            with open(os.path.join(ledger_dir, "intents.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"branch": "I-456/_", "slug": "parent-intent"}) + "\n")
        elif args[:4] == ["git", "diff", "--cached", "--quiet"]:
            result.returncode = 1 if opts.staged else 0
        elif args == ["git", "rev-parse", "--verify", "HEAD^"]:
            result.returncode = 0 if opts.has_parent else 1
        return result

    monkeypatch.setenv("HOLON_TARGET_WORKTREE", str(tmp_path))
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.run_cmd", fake_run_cmd)
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.get_runner", lambda *_args, **_kwargs: runner)
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.validate_mounted_workspace", _validate_stub)
    monkeypatch.setattr(
        "sandbox_executor.entrypoint.executor.pre_push.sync_and_reconcile_pre_push",
        lambda *_args, **_kwargs: sync_result,
    )
    monkeypatch.setattr(sys, "argv", ["executor.py", "I-456/P-123/_", "antigravity-agent", "gemini-3.5-flash"])

    with pytest.raises(SystemExit) as refused:
        executor.main()
    captured = capsys.readouterr()
    ledger_dir = tmp_path / "holon-knowledge/ledger"
    rows = read_merged_rows(str(ledger_dir / "executions.jsonl"))
    intent_slugs = [row["slug"] for row in read_merged_rows(str(ledger_dir / "intents.jsonl"))]
    return refused.value.code, captured.out.splitlines(), captured.err.splitlines(), rows, intent_slugs, runner


def test_main_over_budget_flow_writes_no_intent_rows(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    code, _, stderr_lines, rows, intent_slugs, runner = _run_over_budget_main(
        monkeypatch, capsys, tmp_path, (True, "ok")
    )

    # why: a refused plan is a failure for a direct run too, with an exit status the flow can tell apart.
    assert code == executor.OVER_BUDGET_EXIT_CODE
    assert executor.OVER_BUDGET_EXIT_CODE not in (0, 1)
    # why: the status is a documented interface: budgets.md, git_flow.md and the specification say exit code 3.
    assert executor.OVER_BUDGET_EXIT_CODE == 3
    assert (
        "Error: plan I-456/P-123/_ was not executed: its entropy 8.0 exceeds the entropy budget 5.0 and it lists "
        "no sub-intent list. Re-plan it within the budget, or add an explicit sub-intent list."
    ) in stderr_lines
    assert runner.validate_calls == 1
    assert len(rows) == 1
    assert rows[0]["status"] == "over_budget"
    assert rows[0]["entropy"] == 8.0
    assert rows[0]["entropy_budget"] == 5.0
    assert "sub_intents" not in rows[0]
    assert "exceeds the entropy budget" in rows[0]["summary"]
    assert runner.build_cmd_calls == 0
    assert intent_slugs == ["parent-intent"]


def test_main_over_budget_with_a_failed_pre_push_sync_exits_1_without_claiming_a_recorded_row(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    code, _, stderr_lines, rows, intent_slugs, runner = _run_over_budget_main(
        monkeypatch, capsys, tmp_path, (False, "unresolvable conflicts")
    )

    # why: no execution branch records the over_budget row, so the run is a plain failure, not the refusal code.
    assert code == 1
    assert NOT_RECORDED_LINE in stderr_lines
    assert "Refusing to publish execution branch: safety or sync verification failed." in stderr_lines
    assert not any("Re-plan it within the budget" in line for line in stderr_lines)
    assert [row["status"] for row in rows] == ["over_budget", "failure"]
    assert "Pre-push sync failure" in rows[1]["summary"]
    assert rows[1]["summary"].endswith("The branch was not published.")
    assert runner.build_cmd_calls == 0
    assert intent_slugs == ["parent-intent"]


def test_main_over_budget_with_nothing_staged_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    git_calls: list[list[str]] = []
    code, stdout_lines, stderr_lines, rows, _, _ = _run_over_budget_main(
        monkeypatch, capsys, tmp_path, (True, "ok"), _OverBudgetOptions(staged=False, git_calls=git_calls)
    )

    # why: nothing was committed, so no branch records the over_budget row: a plain failure, not the refusal code.
    assert code == 1
    assert "No staged changes to commit." in stdout_lines
    assert NOT_RECORDED_LINE in stderr_lines
    assert not any("Re-plan it within the budget" in line for line in stderr_lines)
    assert not any(call[:2] in (["git", "commit"], ["git", "push"]) for call in git_calls)
    assert [row["status"] for row in rows] == ["over_budget"]


def test_main_over_budget_on_a_parentless_commit_is_not_recorded_and_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    git_calls: list[list[str]] = []
    code, _, stderr_lines, rows, _, _ = _run_over_budget_main(
        monkeypatch, capsys, tmp_path, (True, "ok"), _OverBudgetOptions(has_parent=False, git_calls=git_calls)
    )

    # why: a branch with no parent is never published, so the over_budget row is not recorded and the run fails.
    assert code == 1
    assert ["git", "rev-parse", "--verify", "HEAD^"] in git_calls
    assert not any(call[:2] == ["git", "push"] for call in git_calls)
    assert "Refusing to publish execution branch: safety or sync verification failed." in stderr_lines
    assert NOT_RECORDED_LINE in stderr_lines
    assert [row["status"] for row in rows] == ["over_budget"]


def _init_over_budget_workspace(root: Path, plan_branch: str, plan_row: dict[str, object]) -> tuple[Path, Path]:
    origin = root / "origin.git"
    seed = root / "seed"
    workspace = root / "workspace"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True, capture_output=True)
    checked_git(seed, "config", "user.email", "test@example.test")
    checked_git(seed, "config", "user.name", "Test")
    ledger_dir = seed / "holon-knowledge" / "ledger"
    ledger_dir.mkdir(parents=True)
    (ledger_dir / "intents.jsonl").write_text(
        json.dumps({"branch": "I-456/_", "slug": "parent-intent"}) + "\n", encoding="utf-8"
    )
    checked_git(seed, "add", "-A")
    checked_git(seed, "commit", "-q", "-m", "intent")
    (ledger_dir / "plans.jsonl").write_text(json.dumps(plan_row) + "\n", encoding="utf-8")
    checked_git(seed, "add", "-A")
    checked_git(seed, "commit", "-q", "-m", "plan")
    checked_git(seed, "push", "-q", str(origin), f"HEAD:refs/heads/{plan_branch}")
    # why: the host fetched the plan branch into the worktree it mounts.
    checked_git(root, "clone", "-q", "--branch", plan_branch, str(origin), str(workspace))
    checked_git(workspace, "checkout", "-q", "--detach")
    return origin, workspace


def test_main_over_budget_commits_locally_exits_with_the_refusal_code_and_never_pushes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    plan_branch = "I-456/P-123/_"
    plan_row = {"plan_id": "P-123", "intent_branch": "I-456/_", "entropy": 8.0, "entropy_budget": 5.0}
    runner = _FakeRunner()
    origin, workspace = _init_over_budget_workspace(tmp_path, plan_branch, plan_row)
    origin_refs = checked_git(origin, "for-each-ref", "--format=%(refname)", strip=False)

    monkeypatch.setenv("HOLON_TARGET_WORKTREE", str(workspace))
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.get_runner", lambda *_args, **_kwargs: runner)
    monkeypatch.setattr(
        "sandbox_executor.entrypoint.executor.pre_push.sync_and_reconcile_pre_push",
        lambda *_args, **_kwargs: (True, "ok"),
    )
    monkeypatch.setattr(sys, "argv", ["executor.py", plan_branch, "antigravity-agent", "gemini-3.5-flash"])

    with pytest.raises(SystemExit) as refused:
        executor.main()
    captured = capsys.readouterr()

    heads = checked_git(
        workspace, "for-each-ref", "--format=%(refname:short)", "refs/heads/I-456/P-123/", strip=False
    ).split()
    local = [ref for ref in heads if ref != plan_branch]
    rows = read_merged_rows_at_ref(str(workspace), local[0], "executions.jsonl")
    origin_after = checked_git(origin, "for-each-ref", "--format=%(refname)", strip=False)

    assert runner.build_cmd_calls == 0
    # why: the refusal exit code tells the flow the over_budget row is recorded on a local execution branch.
    assert refused.value.code == executor.OVER_BUDGET_EXIT_CODE
    assert "Re-plan it within the budget" in captured.err
    assert NOT_RECORDED_LINE not in captured.err.splitlines()
    assert len(local) == 1
    assert re.search(r"^I-456/P-123/E-[^/]+/_$", local[0])
    assert [row["status"] for row in rows] == ["over_budget"]
    # why: the executor never pushes: the host does that after the container returns.
    assert origin_after == origin_refs


def test_main_over_budget_reads_intent_budget_when_plan_row_has_none(tmp_path: Path) -> None:
    plan_row = {"plan_id": "P-123", "intent_branch": "I-456/_", "entropy": 12.6, "plan_file": "plans/P-123.md"}
    intent_row = {"branch": "I-456", "slug": "parent", "entropy_budget": 5.0}

    rows = _run_executor_main(tmp_path, plan_row, "# Plan\n", intent_row)

    summaries = [r for r in rows if r.get("entry_type") == "summary"]
    assert [s["status"] for s in summaries] == ["over_budget"]
    assert summaries[0]["entropy_budget"] == 5.0
    assert "sub_intents" not in summaries[0]


def test_main_over_budget_without_a_plan_row_judges_the_fallback_entropy_against_the_intent_budget(
    tmp_path: Path,
) -> None:
    # why: no plans.jsonl row matches, so the fallback plan carries entropy 3.0 and no budget of its own
    # why: the intent's budget (2.0) decides, never a fixed fallback budget
    plan_row = {"plan_id": "P-999", "intent_branch": "I-456/_", "entropy": 1.0}
    intent_row = {"branch": "I-456", "slug": "parent", "entropy_budget": 2.0}

    rows = _run_executor_main(tmp_path, plan_row, None, intent_row)

    (summary,) = [r for r in rows if r.get("entry_type") == "summary"]
    assert (summary["status"], summary["entropy"], summary["entropy_budget"]) == ("over_budget", 3.0, 2.0)


def test_main_fallback_plan_of_a_nested_child_derives_the_child_intent_branch(tmp_path: Path) -> None:
    # why: a child's plan branch is I-456/P-9--1-child/P-999/_, so its intent branch is I-456/P-9--1-child, not I-456.
    plan_row = {"plan_id": "P-000", "intent_branch": "I-456/_", "entropy": 1.0}
    intent_row = {"branch": "I-456/P-9--1-child", "slug": "child", "entropy_budget": 2.0}

    rows = _run_executor_main(tmp_path, plan_row, None, intent_row, plan_branch="I-456/P-9--1-child/P-999/_")

    (summary,) = [r for r in rows if r.get("entry_type") == "summary"]
    assert (summary["status"], summary["entropy_budget"]) == ("over_budget", 2.0)


@pytest.mark.parametrize(
    ("plan_md", "stdout_line", "stderr_line"),
    [
        (
            "# Plan\n\n## Sub-intent list\n\n1. Add the parser\n2. Add the CLI flag\n",
            "The plan records an explicit sub-intent list of 2 item(s); referring to it.",
            None,
        ),
        (
            "# Plan\n",
            "Plan entropy 12.6 exceeds the entropy budget 5.0 and the plan lists no sub-intent list; the plan was not "
            "executed.",
            "Error: plan I-456/P-123/_ was not executed: its entropy 12.6 exceeds the entropy budget 5.0 and it lists "
            "no sub-intent list. Re-plan it within the budget, or add an explicit sub-intent list.",
        ),
    ],
    ids=["decomposed", "over-budget"],
)
def test_main_non_execute_outcome_reports_on_stdout_and_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], plan_md: str, stdout_line: str, stderr_line: str | None
) -> None:
    plan_row = {"plan_id": "P-123", "intent_branch": "I-456/_", "entropy": 12.6, "plan_file": "plans/P-123.md"}
    intent_row = {"branch": "I-456", "slug": "parent", "entropy_budget": 5.0}

    _run_executor_main(tmp_path, plan_row, plan_md, intent_row)

    out, err = capsys.readouterr()
    assert stdout_line in out.splitlines()
    if stderr_line is None:
        assert "was not executed" not in err
    else:
        assert stderr_line in err.splitlines()


@pytest.mark.parametrize(
    ("plan_md", "expected_status", "expected_outcome"),
    [
        ("# Plan\n\n## Sub-intent list\n\n1. Add the parser\n2. Add the CLI flag\n", "decomposed", "success"),
        ("# Plan\n", "over_budget", "failure"),
    ],
    ids=["decomposed-success", "over-budget-failure"],
)
def test_main_plan_decomposition_action_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plan_md: str, expected_status: str, expected_outcome: str
) -> None:
    monkeypatch.setenv("HOLON_ACTION_LOGGING", "1")
    plan_row = {"plan_id": "P-123", "intent_branch": "I-456/_", "entropy": 12.6, "plan_file": "plans/P-123.md"}
    intent_row = {"branch": "I-456", "slug": "parent", "entropy_budget": 5.0}

    rows = _run_executor_main(tmp_path, plan_row, plan_md, intent_row)

    assert [r["status"] for r in rows if r.get("entry_type") == "summary"] == [expected_status]
    actions = [r for r in rows if r.get("event_type") == "plan_decomposition"]
    assert len(actions) == 1
    assert actions[0]["entry_type"] == "action"
    assert actions[0]["outcome"] == expected_outcome
    assert actions[0]["target"] == "I-456/P-123/_"


@pytest.mark.parametrize(
    ("plan_md", "expected"),
    [
        (
            "# Plan\n\n## Sub-intent list\n\n1. Add the parser\n2. Add the CLI flag\n",
            (
                "The plan I-456/P-123/_ records 2 sub-intent(s); the flow runs each one through the full pipeline.",
                "The plan I-456/P-123/_ records 2 sub-intent(s)",
                "execute: the plan I-456/P-123/_ records 2 sub-intent(s)",
            ),
        ),
        (
            "# Plan\n",
            (
                "Plan entropy 12.6 exceeds the entropy budget 5.0 and the plan lists no sub-intent list; the plan was "
                "not executed.",
                "Refused over-budget plan I-456/P-123/_",
                "execute: plan I-456/P-123/_ is over its entropy budget",
            ),
        ),
    ],
    ids=["decomposed", "over-budget"],
)
def test_main_non_execute_row_summary_action_and_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plan_md: str, expected: tuple[str, str, str]
) -> None:
    summary, action, commit = expected
    monkeypatch.setenv("HOLON_ACTION_LOGGING", "1")
    plan_row = {"plan_id": "P-123", "intent_branch": "I-456/_", "entropy": 12.6, "plan_file": "plans/P-123.md"}
    intent_row = {"branch": "I-456", "slug": "parent", "entropy_budget": 5.0}
    commands: list[list[str]] = []

    rows = _run_executor_main(tmp_path, plan_row, plan_md, intent_row, commands=commands)

    (row,) = [r for r in rows if r.get("entry_type") == "summary"]
    assert row["summary"] == summary
    assert row["entropy"] == 12.6
    (recorded,) = [r for r in rows if r.get("event_type") == "plan_decomposition"]
    assert recorded["action"] == action
    assert ["git", "add", "holon-knowledge/ledger/pending/executions"] in commands
    assert not any(
        cmd[:2] == ["git", "add"]
        and any(
            arg.startswith(("holon-knowledge/ledger/intents.jsonl", "holon-knowledge/ledger/pending/intents"))
            for arg in cmd
        )
        for cmd in commands
    )
    assert ["git", "commit", "-m", commit] in commands


QUOTA_WITH_RESET = "API Error: 429 rate limit reached; quota resets 2099-01-01T10:30:45Z"


@pytest.mark.parametrize(
    "turn",
    [TurnResult(returncode=3, stderr=QUOTA_WITH_RESET), TurnResult(returncode=3, stdout=QUOTA_WITH_RESET)],
)
def test_quota_failure_summary_names_the_reset(turn: TurnResult) -> None:
    status, summary, breach, reason = classify_execution_outcome(AuthoringOutcome(turns=[turn]))
    assert summary == "Plan execution failed with exit code 3 (quota (resets 2099-01-01T10:30Z))"
    assert (status, breach, reason) == ("failure", None, "")
    assert read_quota_stop(summary) == QuotaStop(datetime(2099, 1, 1, 10, 30, tzinfo=UTC))


def test_quota_failure_summary_without_reset_names_bare_quota() -> None:
    status, summary, breach, reason = classify_execution_outcome(
        AuthoringOutcome(turns=[TurnResult(returncode=3, stderr="API Error: 429 rate limit reached")])
    )
    assert summary == "Plan execution failed with exit code 3 (quota)"
    assert (status, breach, reason) == ("failure", None, "")
    assert read_quota_stop(summary) == QuotaStop(None)


@pytest.mark.parametrize(
    ("turn", "expected"),
    [
        (TurnResult(returncode=1, stderr="Invalid API key · Please run /login"), "exit code 1"),
        (TurnResult(returncode=2, stderr="Traceback: something broke"), "exit code 2"),
        (TurnResult(returncode=3), "exit code 3"),
        (TurnResult(returncode=1, stdout="fixed the invalid model check\ntests failed"), "exit code 1"),
        (TurnResult(returncode=1, stderr="error: unknown model in config fixture"), "exit code 1"),
    ],
)
def test_non_quota_failure_summary_is_unchanged(turn: TurnResult, expected: str) -> None:
    status, summary, breach, reason = classify_execution_outcome(AuthoringOutcome(turns=[turn]))
    assert summary == f"Plan execution failed with {expected}"
    assert (status, breach, reason) == ("failure", None, "")


AGY_UNKNOWN_MODEL = (
    'invalid model selection (--model "gemini-4-argon" --effort ""): '
    "model gemini-4-argon is not recognized as a known model"
)


@pytest.mark.parametrize(
    "turn",
    [
        TurnResult(returncode=1, stderr=AGY_UNKNOWN_MODEL),
        TurnResult(returncode=1, stdout=f"starting\n{AGY_UNKNOWN_MODEL}"),
    ],
)
def test_unknown_model_failure_summary_names_the_unknown_model_cause(turn: TurnResult) -> None:
    status, summary, breach, reason = classify_execution_outcome(AuthoringOutcome(turns=[turn]))
    assert summary == "Plan execution failed with exit code 1 (unknown model)"
    assert (status, breach, reason) == ("failure", None, "")
    assert read_quota_stop(summary) is None


def test_main_wires_the_plan_touch_set_into_the_impacted_precheck(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    work_dir = tmp_path / "wired"
    plan_dir = work_dir / "plans" / "I-456"
    plan_dir.mkdir(parents=True)
    (plan_dir / "P-123.md").write_text(
        "# Plan for I-456/_\n\n## Touch Set\n\n- `src/app.py`\n\n## Goal\n\nWire the thing.\n", encoding="utf-8"
    )
    captured: list[list[str]] = []
    monkeypatch.setattr(
        "sandbox_executor.entrypoint.executor.seams.run_impacted_precheck",
        lambda _dir, touched, **_kw: captured.append(list(touched)),
    )

    _run_main_with_agent_diff(monkeypatch, work_dir, "src/app.py\0")

    assert captured == [["src/app.py"]]


def _stub_precheck_and_full_suite(monkeypatch: pytest.MonkeyPatch, precheck: object) -> list[tuple]:
    import sandbox_executor.entrypoint.executor.seams as executor_seams

    monkeypatch.setattr(executor_seams, "run_impacted_precheck", lambda *_a, **_kw: precheck)
    full_suite_calls: list[tuple] = []
    monkeypatch.setattr(
        executor_seams,
        "measure_executor_tests",
        lambda *args, **kw: full_suite_calls.append((args, kw)) or {"test_pass_rate": 1.0},
    )
    return full_suite_calls


def test_a_failing_impacted_precheck_skips_the_full_suite_and_reports_the_regression(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sandbox_executor.entrypoint.executor.seams as executor_seams
    from sandbox_executor.entrypoint.test_measurement import TestMeasurement

    regression = TestMeasurement(0.0, 0, 1, 0, 1, None, "1 failed in 1s")
    full_suite_calls = _stub_precheck_and_full_suite(monkeypatch, regression)

    fields = executor_seams.measure_executor_tests_with_precheck(
        "/w", object(), "success", fixer=None, touched_paths=["src/app.py"]
    )

    assert fields["test_pass_rate"] == 0.0
    assert fields["tests_failed"] == 1
    assert fields["test_exit_code"] == 1
    assert full_suite_calls == []


def test_a_passing_impacted_precheck_still_runs_the_full_suite(monkeypatch: pytest.MonkeyPatch) -> None:
    import sandbox_executor.entrypoint.executor.seams as executor_seams
    from sandbox_executor.entrypoint.test_measurement import TestMeasurement

    passed = TestMeasurement(1.0, 2, 0, 0, 0, None, "2 passed in 1s")
    full_suite_calls = _stub_precheck_and_full_suite(monkeypatch, passed)

    fields = executor_seams.measure_executor_tests_with_precheck(
        "/w", object(), "success", fixer=None, touched_paths=["src/app.py"]
    )

    assert fields == {"test_pass_rate": 1.0}
    assert len(full_suite_calls) == 1


def test_a_failed_exec_status_records_no_test_fields_even_with_touched_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sandbox_executor.entrypoint.executor.seams as executor_seams

    def unexpected_precheck(*_a: object, **_kw: object) -> None:
        raise AssertionError("the impacted pre-check must not run for a failed exec_status")

    monkeypatch.setattr(executor_seams, "run_impacted_precheck", unexpected_precheck)
    monkeypatch.setattr(executor_seams, "measure_executor_tests", lambda *_a, **_kw: {"test_pass_rate": 1.0})

    fields = executor_seams.measure_executor_tests_with_precheck(
        "/w", object(), "failure", fixer=None, touched_paths=["src/app.py"]
    )

    assert fields == {}


def test_no_impacted_tests_falls_back_to_the_full_suite(monkeypatch: pytest.MonkeyPatch) -> None:
    import sandbox_executor.entrypoint.executor.seams as executor_seams

    full_suite_calls = _stub_precheck_and_full_suite(monkeypatch, None)

    fields = executor_seams.measure_executor_tests_with_precheck(
        "/w", object(), "success", fixer=None, touched_paths=["src/app.py"]
    )

    assert fields == {"test_pass_rate": 1.0}
    assert len(full_suite_calls) == 1


def test_run_impacted_precheck_returns_none_when_the_full_suite_applies(monkeypatch: pytest.MonkeyPatch) -> None:
    from sandbox_executor.entrypoint.executor_impacted_tests import FULL_SUITE_COMMAND, ImpactedTestSelection
    from sandbox_executor.entrypoint.executor_test_run import run_impacted_precheck

    monkeypatch.setattr(
        "sandbox_executor.entrypoint.executor_impacted_tests.resolve_impacted_tests",
        lambda *_a, **_kw: ImpactedTestSelection((), FULL_SUITE_COMMAND),
    )

    assert run_impacted_precheck("/w", ["src/app.py"]) is None


def test_run_impacted_precheck_measures_the_targeted_command(monkeypatch: pytest.MonkeyPatch) -> None:
    from sandbox_executor.entrypoint.executor_impacted_tests import ImpactedTestSelection
    from sandbox_executor.entrypoint.executor_test_run import run_impacted_precheck

    selection = ImpactedTestSelection(("tests/test_reads.py",), ("uv", "run", "pytest", "tests/test_reads.py"))
    monkeypatch.setattr(
        "sandbox_executor.entrypoint.executor_impacted_tests.resolve_impacted_tests",
        lambda *_a, **_kw: selection,
    )
    commands: list[list[str]] = []

    def failing_session(argv: list[str], cwd: str, timeout: float) -> subprocess.CompletedProcess[str]:
        commands.append(argv)
        return subprocess.CompletedProcess(argv, 1, stdout="1 failed in 1s", stderr="")

    measurement = run_impacted_precheck("/w", ["src/app.py"], session=failing_session, timeout=5)

    assert commands == [["uv", "run", "pytest", "tests/test_reads.py"]]
    assert measurement is not None and (measurement.rate, measurement.exit_code) == (0.0, 1)
    assert measurement.seconds is not None and measurement.seconds >= 0.0


def test_run_impacted_precheck_falls_back_to_the_full_suite_when_the_command_cannot_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from sandbox_executor.entrypoint.executor_impacted_tests import ImpactedTestSelection
    from sandbox_executor.entrypoint.executor_test_run import run_impacted_precheck

    selection = ImpactedTestSelection(("tests/test_reads.py",), ("uv", "run", "pytest", "tests/test_reads.py"))
    monkeypatch.setattr(
        "sandbox_executor.entrypoint.executor_impacted_tests.resolve_impacted_tests",
        lambda *_a, **_kw: selection,
    )

    def missing_uv(*_a: object, **_kw: object) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError(2, "missing", "uv")

    assert run_impacted_precheck("/w", ["src/app.py"], session=missing_uv, timeout=5) is None
    assert "impacted-test pre-check could not run" in capsys.readouterr().err


ROOT_ROW = {"branch": "I-1-root", "goal": "Change the application"}
PARENT_PLAN = "I-1-root/P-2-CLA-CO5.5"
CHILD_PLAN = f"{PARENT_PLAN}/P-3-CLA-CO5.5"
OLD_CHILD = f"{PARENT_PLAN}--1-parser"
CHILD_ROW = {"branch": CHILD_PLAN, "goal": "Write the parser"}
AMENDED_CHILD_ROW = {"branch": CHILD_PLAN, "goal": "Write the parser and its tests", "ledger_revision": 2}


@pytest.mark.parametrize(
    ("plan_branch", "intent_branch", "rows", "goal"),
    [
        (CHILD_PLAN, PARENT_PLAN, [ROOT_ROW, CHILD_ROW], "Write the parser"),
        (CHILD_PLAN, PARENT_PLAN, [ROOT_ROW, CHILD_ROW, AMENDED_CHILD_ROW], "Write the parser and its tests"),
        (PARENT_PLAN, "I-1-root", [ROOT_ROW, CHILD_ROW], "Change the application"),
        (
            f"{OLD_CHILD}/P-3-CLA-CO5.5",
            OLD_CHILD,
            [ROOT_ROW, {"branch": OLD_CHILD, "goal": "Write the parser"}],
            "Write the parser",
        ),
        (CHILD_PLAN, PARENT_PLAN, [ROOT_ROW], None),
    ],
    ids=["child", "amended-child", "root-plan", "old-form-child", "child-without-a-row"],
)
def test_an_execution_reads_the_intent_recorded_for_its_own_plan(
    tmp_path: Path, plan_branch: str, intent_branch: str, rows: list[dict], goal: str | None
) -> None:
    ledger = tmp_path / "holon-knowledge/ledger"
    ledger.mkdir(parents=True)
    plan_row = {"plan_id": plan_branch.rsplit("/", 1)[-1], "intent_branch": f"{intent_branch}/_"}
    (ledger / "plans.jsonl").write_text(json.dumps(plan_row) + "\n", encoding="utf-8")
    (ledger / "intents.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    run = ExecutionRun(ExecutionArgs(f"{plan_branch}/_", "claude-agent", "claude-opus-5-5", None))
    run.repo_dir = str(tmp_path)

    run.load_plan()

    assert run.intent_data.get("goal") == goal


def test_a_child_without_a_readable_intent_row_is_reported(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run = ExecutionRun(ExecutionArgs(f"{CHILD_PLAN}/_", "claude-agent", "claude-opus-5-5", None))
    run.repo_dir = str(tmp_path)

    run.load_plan()

    assert run.intent_data == {"branch": f"{PARENT_PLAN}/_"}
    assert f"no readable intents row for sub-intent branch '{CHILD_PLAN}'" in capsys.readouterr().err


def _run_for_measurement(targeted: bool) -> SimpleNamespace:
    return SimpleNamespace(
        args=SimpleNamespace(targeted_execute_tests=targeted),
        repo_dir="/w",
        repo="repo",
        exec_status="success",
        plan_content="# Plan\n\n## Touch Set\n\n- `src/app.py`\n",
        pre_push=SimpleNamespace(target_base=lambda: "release"),
    )


def _record_measurement_seams(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, tuple, dict]]:
    import sandbox_executor.entrypoint.executor.seams as executor_seams

    calls: list[tuple[str, tuple, dict]] = []
    for name, mode in (
        ("measure_targeted_executor_tests", "targeted"),
        ("measure_executor_tests_with_precheck", "full"),
    ):
        monkeypatch.setattr(
            executor_seams,
            name,
            lambda *args, _name=name, _mode=mode, **kw: calls.append((_name, args, kw)) or {"test_mode": _mode},
        )
    return calls


def test_the_execute_flag_routes_the_measurement_to_the_targeted_run(monkeypatch: pytest.MonkeyPatch) -> None:
    import sandbox_executor.entrypoint.executor.seams as executor_seams

    calls = _record_measurement_seams(monkeypatch)
    run = _run_for_measurement(targeted=True)

    assert executor_seams.measure_run_tests(run, "fixer") == {"test_mode": "targeted"}
    assert calls == [
        (
            "measure_targeted_executor_tests",
            ("/w", "repo", "success"),
            {"fixer": "fixer", "inputs": TargetedSelectionInputs(run.plan_content, "release")},
        )
    ]


@pytest.mark.parametrize(("environment", "target_ref"), [("release", "release"), ("", "next"), (None, "next")])
def test_the_targeted_run_reads_its_changed_paths_against_the_base_of_the_pre_push_sync(
    monkeypatch: pytest.MonkeyPatch, environment: str | None, target_ref: str
) -> None:
    import sandbox_executor.entrypoint.executor.seams as executor_seams

    calls = _record_measurement_seams(monkeypatch)
    monkeypatch.delenv("HOLON_TARGET_BRANCH", raising=False)
    if environment is not None:
        monkeypatch.setenv("HOLON_TARGET_BRANCH", environment)
    run = _run_for_measurement(targeted=True)
    run.intent_data = {"target_branch": "next"}
    run.pre_push = PrePushPublisher(run)

    executor_seams.measure_run_tests(run, "fixer")

    assert [call[2]["inputs"] for call in calls] == [TargetedSelectionInputs(run.plan_content, target_ref)]


def test_without_the_execute_flag_the_measurement_keeps_the_precheck_seam_and_its_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sandbox_executor.entrypoint.executor.seams as executor_seams

    calls = _record_measurement_seams(monkeypatch)

    assert executor_seams.measure_run_tests(_run_for_measurement(targeted=False), "fixer") == {"test_mode": "full"}
    assert calls == [
        (
            "measure_executor_tests_with_precheck",
            ("/w", "repo", "success"),
            {"fixer": "fixer", "touched_paths": ["src/app.py"]},
        )
    ]


def test_main_records_the_test_mode_and_seconds_in_the_summary_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fields = {"test_pass_rate": 1.0, "test_exit_code": 0, "test_mode": "targeted", "test_seconds": 1.5}
    monkeypatch.setattr(
        "sandbox_executor.entrypoint.executor.seams.measure_run_tests", lambda _run, _fixer: dict(fields)
    )

    summaries, _ = _run_main_with_agent_diff(monkeypatch, tmp_path, "src/app.py\0")

    assert (summaries[0]["test_mode"], summaries[0]["test_seconds"]) == ("targeted", 1.5)
