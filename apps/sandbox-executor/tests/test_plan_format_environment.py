from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from sandbox_executor import formatting
from sandbox_executor.artefacts import PLAN_SPEC, validate_artefact
from sandbox_executor.entrypoint import planner_run
from sandbox_executor.entrypoint.planner_helpers import PlanContext
from sandbox_executor.entrypoint.planner_run import PlannerHooks, commit_plan_and_ledger
from sandbox_executor.formatting import PlanFormatError, format_plan_markdown, is_environment_failure
from sandbox_executor.ledger import read_merged_rows

PLAN_REL = "plans/I-123-demo/P-1-test.md"
PRIOR_ROW = '{"plan_id": "P-0"}\n'
SEEDED_SECRET = "ghp_" + "Z9" * 18
KEEP_WARNING = "plan kept as written for the flow markdown repair."

PLAN_MARKDOWN = """# Plan for I-123-demo

## Overall Plan Metrics

| metric | value |
| --- | --- |
| p_success_pred | 0.90 |
| entropy_pred | 3.0 |
| impact_pred | 50.0 |
| cost_pred | 5.0 |
| learning_value_pred | 4.0 |
| ev_pred | 41.10 |

## Strategy & Plan Description

Classify plan formatting failures so an environment failure keeps the finished plan and its plans ledger row.
A content failure still discards the plan and fails the attempt, so the next attempt re-plans it as before.
Both paths are pinned by hermetic tests that never spawn npm, npx or Prettier.

## Touch Set

- `apps/sandbox-executor/src/sandbox_executor/formatting.py`
- `apps/sandbox-executor/src/sandbox_executor/entrypoint/planner_run.py`

## Step 1: Classify failures

Add the environment flag to the plan formatting error and branch on it in the planner run before the ledger append.
"""


def _make_ctx(repo_dir: Path) -> PlanContext:
    return PlanContext(
        repo_dir=str(repo_dir),
        intent_branch="I-123-demo/_",
        intent_branch_prefix="I-123-demo",
        plan_id="P-1-test",
        plan_branch="I-123-demo/P-1-test/_",
        plan_seq=1700000000,
        agent_name="pi-agent",
        model_name="claude-sonnet",
        safe_model="claude-sonnet",
        entropy_budget=10.0,
        plan_md_rel=PLAN_REL,
        plan_md_path=str(repo_dir / PLAN_REL),
    )


def _make_hooks(recorded_commands: list[list[str]]) -> PlannerHooks:
    def record_run_cmd(args, cwd=None, env=None, check=True):
        recorded_commands.append(list(args))
        return subprocess.CompletedProcess(args, 0, "", "")

    return PlannerHooks(
        run_cmd=record_run_cmd,
        run_turn=lambda *a, **kw: None,
        get_runner=lambda name: None,
        unique_temp_file=lambda prefix, suffix: "",
        get_file_structure=lambda *a, **kw: "",
        build_replan_paragraph=lambda *a, **kw: "",
        check_plan_ev=lambda *a: None,
    )


def _plans_ledger_with_prior_row(repo_dir: Path) -> Path:
    plans_ledger = repo_dir / "holon-knowledge" / "ledger" / "plans.jsonl"
    plans_ledger.parent.mkdir(parents=True)
    plans_ledger.write_text(PRIOR_ROW, encoding="utf-8")
    return plans_ledger


def _write_plan_in_git_repo(repo_dir: Path, ctx: PlanContext) -> None:
    subprocess.run(["git", "init", "-q", str(repo_dir)], check=True)
    Path(ctx.plan_md_path).parent.mkdir(parents=True)
    Path(ctx.plan_md_path).write_text(PLAN_MARKDOWN, encoding="utf-8")


def _stub_format_failure(monkeypatch: pytest.MonkeyPatch, *, environment: bool) -> None:
    def raise_format_error(rel, repo):
        raise PlanFormatError(f"Plan {rel} failed (write exited 1: token {SEEDED_SECRET})", environment=environment)

    monkeypatch.setattr(planner_run, "format_plan_markdown", raise_format_error)


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("no prettier binary found and npx is not on PATH", True),
        ("Prettier could not run: [Errno 2] No such file or directory", True),
        ("write exited 1: npm error code UNABLE_TO_VERIFY_LEAF_SIGNATURE | npm error errno UNABLE_TO_VERIFY", True),
        ("write exited 1: npm ERR! code ECONNREFUSED", True),
        ("write exited 2: [error] plans/x.md: SyntaxError: Unexpected token", False),
        ("check exited 1: [warn] plans/x.md", False),
        ("check exited 1: npm error code E404", False),
    ],
)
def test_is_environment_failure_separates_environment_from_content(reason: str, expected: bool) -> None:
    assert is_environment_failure(reason) is expected


def test_plan_format_error_defaults_to_content_failure() -> None:
    assert PlanFormatError("x").environment is False
    assert str(PlanFormatError("x", environment=True)) == "x"


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("write exited 1: npm error code UNABLE_TO_VERIFY_LEAF_SIGNATURE", True),
        ("write exited 2: [error] plans/x.md: SyntaxError: Unexpected token", False),
    ],
)
def test_format_plan_markdown_flags_environment_failures(
    monkeypatch: pytest.MonkeyPatch, reason: str, expected: bool
) -> None:
    monkeypatch.setattr(formatting, "format_plan_artifact", lambda rel, repo: None)
    monkeypatch.setattr(formatting.calibration_format, "repository_prettier_failure", lambda rel, repo: reason)
    monkeypatch.setattr(
        formatting.calibration_format, "prettier_reproduce_command", lambda repo, rel: f"prettier --check {rel}"
    )

    with pytest.raises(PlanFormatError) as excinfo:
        format_plan_markdown("plans/x.md", "/repo")

    assert excinfo.value.environment is expected
    assert str(excinfo.value).startswith("Plan plans/x.md failed the repository Prettier check (")


def test_environment_failure_keeps_plan_with_its_row_and_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ctx = _make_ctx(tmp_path)
    _write_plan_in_git_repo(tmp_path, ctx)
    report = validate_artefact(ctx.plan_md_path, PLAN_SPEC)
    plans_ledger = _plans_ledger_with_prior_row(tmp_path)
    _stub_format_failure(monkeypatch, environment=True)
    recorded_commands: list[list[str]] = []

    commit_plan_and_ledger(ctx, "1.0", report, {"branch": "I-123-demo/_"}, _make_hooks(recorded_commands))

    assert Path(ctx.plan_md_path).exists()
    assert [row["plan_id"] for row in read_merged_rows(str(plans_ledger))] == ["P-0", "P-1-test"]
    assert any(cmd[:2] == ["git", "add"] and PLAN_REL in cmd for cmd in recorded_commands)
    assert any("commit" in cmd for cmd in recorded_commands)
    stderr = capsys.readouterr().err
    assert stderr.count(KEEP_WARNING) == 1
    assert SEEDED_SECRET not in stderr


def test_content_failure_discards_plan_without_row_or_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ctx = _make_ctx(tmp_path)
    _write_plan_in_git_repo(tmp_path, ctx)
    report = validate_artefact(ctx.plan_md_path, PLAN_SPEC)
    plans_ledger = _plans_ledger_with_prior_row(tmp_path)
    _stub_format_failure(monkeypatch, environment=False)
    recorded_commands: list[list[str]] = []

    with pytest.raises(SystemExit) as excinfo:
        commit_plan_and_ledger(ctx, "1.0", report, {"branch": "I-123-demo/_"}, _make_hooks(recorded_commands))

    assert excinfo.value.code == 1
    assert [row["plan_id"] for row in read_merged_rows(str(plans_ledger))] == ["P-0"]
    assert not Path(ctx.plan_md_path).exists()
    assert not any("commit" in cmd for cmd in recorded_commands)
    stderr = capsys.readouterr().err
    assert KEEP_WARNING not in stderr
    assert SEEDED_SECRET not in stderr
