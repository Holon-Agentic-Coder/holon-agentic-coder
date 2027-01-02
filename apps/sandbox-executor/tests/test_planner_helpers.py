from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from sandbox_executor import git_object_retry
from sandbox_executor.artefacts import PLAN_SPEC, ArtefactReport, validate_artefact
from sandbox_executor.budgets import BudgetBreach, StageTimer
from sandbox_executor.entrypoint import planner, planner_command, planner_helpers, planner_run
from sandbox_executor.entrypoint.planner_helpers import (
    PLANNER_GIT_IDENTITY,
    PlanContext,
    build_plan_entry,
    build_replan_paragraph,
    build_template_values,
    get_file_structure,
    load_planner_template,
    split_replan_feedback,
)
from sandbox_executor.entrypoint.planner_run import (
    PlannerHooks,
    _record_plan_budget_failure,
    _resolve_usable_report,
    _validate_report_ready,
    commit_plan_and_ledger,
    load_intent_data,
)
from sandbox_executor.formatting import PlanFormatError
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.plan_ev_calibration import EXECUTIONS_LEDGER_REL, ev_bias_correction
from sandbox_executor.plan_ev_sync import PlanEvSyncError
from sandbox_executor.turns import AuthoringOutcome, TurnResult

VALID_PLAN_MARKDOWN = """# Plan for I-123-demo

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

Keep the change modular and well tested across all helper functions so the plan exceeds the minimum size floor.
Decompose the planner entrypoint into pure helper utilities, turn-authoring orchestration, and a thin CLI facade.
Preserve all existing module-level seams, error precedence, temp-file cleanup guarantees, and ledger rollback.

## Touch Set

- `apps/sandbox-executor/src/sandbox_executor/entrypoint/planner.py`
- `apps/sandbox-executor/src/sandbox_executor/entrypoint/planner_helpers.py`
- `apps/sandbox-executor/src/sandbox_executor/entrypoint/planner_run.py`

## Step 1: Implement helper

Extract pure helper functions and verify them with focused pytest unit tests, ruff checks, and line-budget checks.
"""


def _make_ctx(repo_dir: Path) -> PlanContext:
    plan_md_rel = "plans/I-123-demo/P-1-test.md"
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
        plan_md_rel=plan_md_rel,
        plan_md_path=str(repo_dir / plan_md_rel),
    )


def _make_hooks(
    *,
    run_cmd_fn=None,
    check_plan_ev_fn=None,
) -> PlannerHooks:
    def _default_check_ev(plan_md_path, plans_ledger_path, plan_id, intent_branch):
        return None

    return PlannerHooks(
        run_cmd=run_cmd_fn
        or (lambda args, cwd=None, env=None, check=True: subprocess.CompletedProcess(args, 0, "", "")),
        run_turn=lambda *a, **kw: None,
        get_runner=lambda name: None,
        unique_temp_file=lambda prefix, suffix: "",
        get_file_structure=get_file_structure,
        build_replan_paragraph=build_replan_paragraph,
        check_plan_ev=check_plan_ev_fn or _default_check_ev,
    )


def test_split_replan_feedback_variants() -> None:
    assert split_replan_feedback("") == ("", "")
    assert split_replan_feedback("Reduce entropy below 5.0") == ("Reduce entropy below 5.0", "")
    raw = "Trim step 3.\n\n## Target branch merged\nMain moved ahead."
    feedback, notice = split_replan_feedback(raw)
    assert feedback == "Trim step 3."
    assert notice == "## Target branch merged\nMain moved ahead."


def test_load_planner_template_reads_repo_file_or_fallback(tmp_path: Path) -> None:
    fallback = load_planner_template(str(tmp_path))
    assert "{intent_json}" in fallback
    assert "{ev_pred}" in fallback

    template_path = tmp_path / "holon-config" / "prompts" / "planner.template.md"
    template_path.parent.mkdir(parents=True)
    template_path.write_text("Custom template for {plan_id}", encoding="utf-8")
    assert load_planner_template(str(tmp_path)) == "Custom template for {plan_id}"


def test_build_template_values_and_build_plan_entry(tmp_path: Path) -> None:
    ev_config_path = tmp_path / "holon-config" / "metrics" / "ev_config.json"
    ev_config_path.parent.mkdir(parents=True)
    ev_config_path.write_text(json.dumps({"lambda": 0.4, "mu": 0.6}), encoding="utf-8")
    ctx = _make_ctx(tmp_path)
    intent_data = {"intent_id": "I-123-demo", "parent_intent_id": "I-000-root", "description": "Decompose planner"}

    values = build_template_values(ctx, "2.1.0", intent_data)
    assert values["plan_id"] == "P-1-test"
    assert values["agent_version"] == "2.1.0"
    assert values["parent_intent_id"] == "I-000-root"
    assert values["budget_from_intent"] == "10.0"

    metrics = {"p_success": 0.8, "entropy": 5.0, "impact": 50.0, "cost": 4.0, "learning_value": 5.0}
    entry, ev = build_plan_entry(ctx, "2.1.0", metrics)
    assert ev == pytest.approx(37.0)
    assert entry["plan_id"] == "P-1-test"
    assert entry["intent_branch"] == "I-123-demo/_"
    assert entry["ev"] == pytest.approx(37.0)
    assert entry["ev_uncorrected"] == pytest.approx(37.0)
    assert entry["ev_bias_correction"] == 0.0
    assert entry["ev_bias_rows"] == 0
    assert entry["status"] == "proposed"
    assert entry["entropy_budget"] == 10.0


def test_build_plan_entry_adds_calibration_bias_from_fixture_ledger(tmp_path: Path) -> None:
    ev_config_path = tmp_path / "holon-config" / "metrics" / "ev_config.json"
    ev_config_path.parent.mkdir(parents=True)
    ev_config_path.write_text(json.dumps({"lambda": 0.4, "mu": 0.6}), encoding="utf-8")
    ledger_path = tmp_path / EXECUTIONS_LEDGER_REL
    ledger_path.parent.mkdir(parents=True)
    fixture = Path(__file__).parent / "fixtures" / "plan_ev_calibration_rows.ndjson"
    ledger_path.write_text(fixture.read_text(encoding="utf-8"), encoding="utf-8")
    metrics = {"p_success": 0.8, "entropy": 5.0, "impact": 50.0, "cost": 4.0, "learning_value": 5.0}

    entry, ev = build_plan_entry(_make_ctx(tmp_path), "2.1.0", metrics)

    correction = ev_bias_correction(str(tmp_path), 0.4, 0.6).correction
    assert correction != 0.0
    assert ev == round(37.0 + correction, 4)
    assert entry["ev"] == ev
    assert entry["ev_uncorrected"] == pytest.approx(37.0)
    assert entry["ev_bias_correction"] == correction
    assert entry["ev_bias_rows"] == 20


def test_load_intent_data_matches_branch_and_id_and_warns_on_malformed(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    intents_path = tmp_path / "holon-knowledge" / "ledger" / "intents.jsonl"
    intents_path.parent.mkdir(parents=True)
    intents_path.write_text(
        "{not-json\n"
        + json.dumps({"branch": "I-by-branch", "description": "branch match"})
        + "\n"
        + json.dumps({"intent_id": "I-by-id", "description": "id match"})
        + "\n",
        encoding="utf-8",
    )

    by_branch = load_intent_data(str(tmp_path), "I-by-branch")
    assert by_branch["description"] == "branch match"
    assert "skipping unreadable row" in capsys.readouterr().out

    by_id = load_intent_data(str(tmp_path), "I-by-id")
    assert by_id["description"] == "id match"

    with pytest.raises(SystemExit) as exc_info:
        load_intent_data(str(tmp_path), "I-missing")
    assert exc_info.value.code == 1


def test_record_plan_budget_failure_writes_row_and_commits(tmp_path: Path) -> None:
    ctx = _make_ctx(tmp_path)
    plan_file = Path(ctx.plan_md_path)
    plan_file.parent.mkdir(parents=True)
    plan_file.write_text("partial plan", encoding="utf-8")

    git_calls: list[list[str]] = []

    def fake_run_cmd(args, cwd=None, env=None, check=True):
        git_calls.append(list(args))
        return subprocess.CompletedProcess(args, 0, "", "")

    breach = BudgetBreach(stage="plan", budget_name="turn_seconds", budget_seconds=60.0, elapsed_seconds=61.5)
    timer = StageTimer("plan", 300.0)
    _record_plan_budget_failure(breach, ctx, timer, reason="resume did not recover", run_cmd_fn=fake_run_cmd)

    ledger_path = tmp_path / "holon-knowledge" / "ledger" / "executions.jsonl"
    rows = read_merged_rows(str(ledger_path))
    assert len(rows) == 1
    row = rows[0]
    assert row["execution_id"] == "P-1-test"
    assert row["event_type"] == "budget_breach"
    assert "turn_seconds" in row["labels"]
    assert len(git_calls) == 2
    assert git_calls[0][:2] == ["git", "add"]
    assert ctx.plan_md_rel in git_calls[0]
    assert git_calls[1][: len(PLANNER_GIT_IDENTITY)] == list(PLANNER_GIT_IDENTITY)
    assert git_calls[1][len(PLANNER_GIT_IDENTITY)] == "commit"


def test_resolve_usable_report_handles_informational_exit_and_stdout_fallback(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ctx = _make_ctx(tmp_path)
    Path(ctx.plan_md_path).parent.mkdir(parents=True)
    Path(ctx.plan_md_path).write_text(VALID_PLAN_MARKDOWN, encoding="utf-8")
    usable_report = validate_artefact(ctx.plan_md_path, PLAN_SPEC)
    outcome = AuthoringOutcome(
        turns=[TurnResult(returncode=1, stdout="", stderr="", stop_reason="max_tokens")],
        report=usable_report,
    )
    resolved = _resolve_usable_report(ctx, outcome)
    assert resolved is usable_report
    assert "treating the exit status as informational" in capsys.readouterr().out

    Path(ctx.plan_md_path).unlink()
    fenced_stdout = f"Here is the plan:\n```markdown\n{VALID_PLAN_MARKDOWN}\n```\n"
    fallback_outcome = AuthoringOutcome(
        turns=[TurnResult(returncode=0, stdout=fenced_stdout, stderr="")],
        report=None,
    )
    fallback_report = _resolve_usable_report(ctx, fallback_outcome)
    assert fallback_report is not None
    assert fallback_report.metrics_ok
    assert fallback_report.size_ok
    assert Path(ctx.plan_md_path).exists()


def test_resolve_usable_report_rejects_stdout_api_error(tmp_path: Path) -> None:
    ctx = _make_ctx(tmp_path)
    api_error_stdout = (
        'API Error: 400 {"type":"error","error":{"type":"invalid_request_error","message":"bad request"}}'
    )
    api_outcome = AuthoringOutcome(
        turns=[TurnResult(returncode=1, stdout=api_error_stdout, stderr="")],
        report=None,
    )
    with pytest.raises(SystemExit) as exc_info:
        _resolve_usable_report(ctx, api_outcome)
    assert exc_info.value.code == 1
    assert not Path(ctx.plan_md_path).exists()


def test_validate_report_ready_fails_on_missing_metrics_and_small_size(tmp_path: Path) -> None:
    ctx = _make_ctx(tmp_path)
    bad_metrics = ArtefactReport(
        path=ctx.plan_md_path,
        spec=PLAN_SPEC,
        exists=True,
        size=500,
        metrics={},
        missing_metrics=["p_success"],
        missing_sections=[],
    )
    with pytest.raises(SystemExit) as exc_info:
        _validate_report_ready(ctx, bad_metrics)
    assert exc_info.value.code == 1

    too_small = ArtefactReport(
        path=ctx.plan_md_path,
        spec=PLAN_SPEC,
        exists=True,
        size=10,
        metrics={"p_success": 0.9, "entropy": 1.0, "impact": 10.0, "cost": 1.0, "learning_value": 1.0},
        missing_metrics=[],
        missing_sections=[],
    )
    with pytest.raises(SystemExit) as exc_info2:
        _validate_report_ready(ctx, too_small)
    assert exc_info2.value.code == 1


def test_commit_plan_and_ledger_rolls_back_on_format_or_ev_sync_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _make_ctx(tmp_path)
    Path(ctx.plan_md_path).parent.mkdir(parents=True)
    Path(ctx.plan_md_path).write_text(VALID_PLAN_MARKDOWN, encoding="utf-8")
    report = validate_artefact(ctx.plan_md_path, PLAN_SPEC)
    plans_ledger = tmp_path / "holon-knowledge" / "ledger" / "plans.jsonl"
    plans_ledger.parent.mkdir(parents=True)
    plans_ledger.write_text('{"plan_id": "P-0"}\n', encoding="utf-8")

    def raise_format_error(rel, repo):
        raise PlanFormatError("prettier failed")

    monkeypatch.setattr(planner_run, "format_plan_markdown", raise_format_error)
    with pytest.raises(SystemExit) as exc_info:
        commit_plan_and_ledger(ctx, "1.0", report, {"branch": "I-123-demo/_"}, _make_hooks())
    assert exc_info.value.code == 1
    assert plans_ledger.read_text(encoding="utf-8") == '{"plan_id": "P-0"}\n'

    Path(ctx.plan_md_path).write_text(VALID_PLAN_MARKDOWN, encoding="utf-8")
    monkeypatch.setattr(planner_run, "format_plan_markdown", lambda rel, repo: None)

    def raise_ev_sync(*_args):
        raise PlanEvSyncError("ev mismatch")

    with pytest.raises(SystemExit) as exc_info2:
        commit_plan_and_ledger(
            ctx,
            "1.0",
            report,
            {"branch": "I-123-demo/_"},
            _make_hooks(check_plan_ev_fn=raise_ev_sync),
        )
    assert exc_info2.value.code == 1
    assert plans_ledger.read_text(encoding="utf-8") == '{"plan_id": "P-0"}\n'


def test_planner_facade_exposes_all_backward_compatible_attributes() -> None:
    required = (
        "PLANNER_GIT_IDENTITY",
        "render_placeholders",
        "run_cmd",
        "get_file_structure",
        "parse_metrics",
        "load_metrics_config",
        "build_replan_paragraph",
        "format_agent_cmd_for_display",
        "_record_plan_budget_failure",
        "_unique_temp_file",
        "_plan_decision_fields",
        "_touch_set_field",
        "_fail_plan_attempt",
        "_strip_markdown_fence",
        "_quota_stop_of",
        "main",
    )
    for name in required:
        assert hasattr(planner, name), f"Missing attribute on sandbox_executor.entrypoint.planner: {name}"


_UNREADABLE_OBJECT = "ce013625030ba8dba906f756967f9e9ca394464a"
_UNREADABLE_STDERR = f"error: unable to open loose object {_UNREADABLE_OBJECT}: Permission denied\n"


def _scripted_subprocess_run(monkeypatch: pytest.MonkeyPatch, *returncodes: int) -> list[list[str]]:
    calls: list[list[str]] = []
    remaining = list(returncodes)

    def run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(args))
        returncode = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        return subprocess.CompletedProcess(args, returncode, "", _UNREADABLE_STDERR if returncode else "")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(git_object_retry, "wait_before_retry", lambda _seconds: None)
    monkeypatch.setattr(git_object_retry, "retry_wait_budget", git_object_retry.WaitBudget())
    return calls


def test_planner_run_cmd_is_the_planner_command_runner() -> None:
    assert planner_helpers.run_cmd is planner_command.run_cmd


def test_planner_run_cmd_retries_a_transient_unreadable_object(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _scripted_subprocess_run(monkeypatch, 128, 0)
    assert planner_helpers.run_cmd(["git", "rev-parse", "HEAD"]).returncode == 0
    assert len(calls) == 2


def test_planner_run_cmd_lasting_failure_prints_the_note_and_exits(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _scripted_subprocess_run(monkeypatch, 128)
    with pytest.raises(SystemExit) as exc_info:
        planner_helpers.run_cmd(["git", "log", "-1"])
    assert exc_info.value.code == 128
    assert len(calls) == git_object_retry.MAX_ATTEMPTS
    stderr_block = capsys.readouterr().out.split("Stderr:\n", 1)[1]
    assert stderr_block.startswith(
        git_object_retry.lasting_failure_note(
            _UNREADABLE_OBJECT, git_object_retry.MAX_ATTEMPTS, sum(git_object_retry.RETRY_WAITS_SECONDS)
        )
    )


@pytest.mark.parametrize(
    ("intent_data", "expected_intent_id"),
    [
        ({"intent_id": "I-123-demo/_"}, "I-123-demo"),
        ({"intent_id": "I-123-root/P-2-CLA-X--1-kid/_"}, "I-123-root/P-2-CLA-X--1-kid"),
        ({"intent_id": "   ", "branch": "I-123-alias/_"}, "I-123-alias"),
        ({"intent_id": "/_", "branch": "I-123-alias"}, "I-123-alias"),
        ({"intent_id": "   ", "branch": "/_"}, "I-123-demo"),
        ({}, "I-123-demo"),
    ],
)
def test_build_template_values_normalises_intent_id_and_falls_through_blanks(
    tmp_path: Path, intent_data: dict[str, str], expected_intent_id: str
) -> None:
    values = build_template_values(_make_ctx(tmp_path), "2.1.0", intent_data)
    assert values["intent_id"] == expected_intent_id
