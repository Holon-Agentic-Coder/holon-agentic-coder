from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from sandbox_executor.agent_api_error import detect_api_error
from sandbox_executor.artefacts import (
    PLAN_REQUIRED_METRICS,
    PLAN_SPEC,
    ArtefactReport,
    plan_write_protocol,
    validate_artefact,
)
from sandbox_executor.budgets import BudgetBreach, StageTimer, format_stage_summary, load_budgets, read_replan_feedback
from sandbox_executor.entrypoint.planner_helpers import (
    PLANNER_GIT_IDENTITY,
    PlanContext,
    _fail_plan_attempt,
    _plan_decision_fields,
    _quota_stop_of,
    _strip_markdown_fence,
    _touch_set_field,
    build_plan_entry,
    format_agent_cmd_for_display,
    run_cmd,
    split_replan_feedback,
)
from sandbox_executor.entrypoint.planner_stall_detail import record_stall_detail
from sandbox_executor.formatting import PlanFormatError, format_plan_markdown
from sandbox_executor.ledger import atomic_ledger_append, read_merged_rows, validate_ledger_file_unique_ids
from sandbox_executor.ledger.fragments import ledger_commit_paths
from sandbox_executor.plan_ev_sync import (
    PlanEvSyncError,
    plans_ledger_files,
    restore_files,
    snapshot_files,
    write_plan_ev,
)
from sandbox_executor.proportional_metric import proportional_plan_impact
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.turns import AuthoringOutcome, record_budget_failure, supervise_authoring_turn


@dataclass(frozen=True)
class PlannerHooks:
    run_cmd: Callable[..., subprocess.CompletedProcess[str]]
    run_turn: Callable[..., Any]
    get_runner: Callable[[str], Any]
    unique_temp_file: Callable[[str, str], str]
    get_file_structure: Callable[[str], str]
    build_replan_paragraph: Callable[[str, float], str]
    check_plan_ev: Callable[[str, str, str, str], None]


@dataclass(frozen=True)
class ReplanNotice:
    replan_feedback: str
    merge_notice: str


def load_intent_data(repo_dir: str, intent_branch_prefix: str) -> dict:
    intents_file_path = os.path.join(repo_dir, "holon-knowledge/ledger/intents.jsonl")
    intent_data = None

    for data in read_merged_rows(
        intents_file_path,
        on_bad_line=lambda line_no, e: print(
            f"Warning: skipping unreadable row in {intents_file_path} at line {line_no}: {e}"
        ),
    ):
        if data.get("branch") == intent_branch_prefix or data.get("intent_id") == intent_branch_prefix:
            intent_data = data

    if not intent_data:
        print(f"Error: No intent found for branch prefix '{intent_branch_prefix}' in '{intents_file_path}'")
        sys.exit(1)
    return intent_data


# why: the ledger record would vanish with the container workspace if it were not committed
def _record_plan_budget_failure(
    breach: BudgetBreach,
    ctx: PlanContext,
    stage_timer: StageTimer,
    reason: str = "resume did not recover",
    run_cmd_fn: Callable[..., subprocess.CompletedProcess[str]] = run_cmd,
) -> None:
    ledger_rel = "holon-knowledge/ledger/executions.jsonl"
    record_budget_failure(
        os.path.join(ctx.repo_dir, ledger_rel),
        breach,
        record_id=ctx.plan_id,
        target=ctx.plan_md_rel,
        clock_elapsed=stage_timer.elapsed(),
        reason=reason,
    )
    add_targets = ledger_commit_paths(ctx.repo_dir, "executions.jsonl")
    if os.path.exists(os.path.join(ctx.repo_dir, ctx.plan_md_rel)):
        add_targets.append(ctx.plan_md_rel)
    run_cmd_fn(["git", "add", *add_targets], cwd=ctx.repo_dir, check=False)
    commit_msg = f"plan: {ctx.plan_id} stopped by {breach.budget_name} budget ({ctx.agent_name}, {ctx.model_name})"
    run_cmd_fn([*PLANNER_GIT_IDENTITY, "commit", "-m", commit_msg], cwd=ctx.repo_dir, check=False)


def _write_prompt_and_intent_files(
    ctx: PlanContext,
    template: str,
    intent_data: Mapping[str, object],
    feedback: ReplanNotice,
    hooks: PlannerHooks,
) -> tuple[str, str, str, str]:
    # why: unique names so concurrent plans never clobber each other; cleaned up if any write step raises
    prompt_file: str | None = None
    intent_file: str | None = None
    try:
        prompt_file = hooks.unique_temp_file(f"plan_prompt-{ctx.plan_seq}-", ".md")
        intent_file = hooks.unique_temp_file(f"intent-{ctx.plan_seq}-", ".json")
        prompt_parts = [template, "\n\nRepository file structure:\n", hooks.get_file_structure(ctx.repo_dir)]
        if feedback.replan_feedback:
            prompt_parts.append(hooks.build_replan_paragraph(feedback.replan_feedback, ctx.entropy_budget))
        if feedback.merge_notice:
            prompt_parts.append(f"\n\n{feedback.merge_notice}\n")
        prompt_content = "".join(prompt_parts)
        intent_payload = (
            {**intent_data, "replan_feedback": feedback.replan_feedback} if feedback.replan_feedback else intent_data
        )
        intent_content = json.dumps(intent_payload)
        with open(intent_file, "w") as f:
            f.write(intent_content)

        os.makedirs(os.path.dirname(ctx.plan_md_path), exist_ok=True)
        # why: some agents do not support file-based parameters
        context = f"{prompt_content}\n\nIntent metadata:\n{intent_content}"
        full_prompt = f"{context}\n\n{plan_write_protocol(ctx.plan_md_rel)}"
        with open(prompt_file, "w") as f:
            f.write(full_prompt)
    except BaseException:
        for temp_f in (prompt_file, intent_file):
            if temp_f is not None and os.path.exists(temp_f):
                os.remove(temp_f)
        raise
    return prompt_file, intent_file, full_prompt, context


def run_authoring_stage(
    ctx: PlanContext, template: str, intent_data: Mapping[str, object], feedback: ReplanNotice, hooks: PlannerHooks
) -> tuple[AuthoringOutcome | None, str, StageTimer, str]:
    prompt_file, intent_file, full_prompt, context = _write_prompt_and_intent_files(
        ctx, template, intent_data, feedback, hooks
    )
    try:
        runner = hooks.get_runner(ctx.agent_name)

        def build_agent_cmd(prompt_text: str) -> list[str]:
            cmd = runner.build_cmd(ctx.model_name, prompt_file, intent_file, prompt_text)
            print(f"Running command: {format_agent_cmd_for_display(cmd)}")
            return cmd

        budgets = load_budgets(os.environ)
        stage_timer = StageTimer("plan", budgets.stage_seconds("plan"))
        outcome = None
        agent_error = "the planner agent did not run"
        try:
            outcome = supervise_authoring_turn(
                build_agent_cmd,
                full_prompt,
                artefact_path=ctx.plan_md_path,
                artefact_rel=ctx.plan_md_rel,
                spec=PLAN_SPEC,
                stage="plan",
                turn_budgets=budgets.turn,
                stage_timer=stage_timer,
                run=hooks.run_turn,
                context=context,
                cwd=ctx.repo_dir,
                stdin_file=prompt_file if getattr(runner, "uses_stdin", False) else None,
                prompt_file=prompt_file,
            )
        except Exception as e:
            logging.getLogger(__name__).warning("agent run failed (%s)", type(e).__name__)
            agent_error = f"Exception running agent: {e}"
        finally:
            # why: credentials are removed even when a turn breached its budget
            runner.cleanup_ephemeral_credentials()
        return outcome, agent_error, stage_timer, runner.get_version()
    finally:
        # why: temp files are removed even when creating them or anything before the turn raised
        for temp_f in (prompt_file, intent_file):
            if os.path.exists(temp_f):
                os.remove(temp_f)


def _fail_on_outcome_errors(
    ctx: PlanContext,
    outcome: AuthoringOutcome | None,
    agent_error: str,
    stage_timer: StageTimer,
    run_cmd_fn: Callable[..., subprocess.CompletedProcess[str]],
) -> AuthoringOutcome:
    if outcome is None:
        _fail_plan_attempt(ctx.repo_dir, ctx.plan_md_rel, agent_error)

    quota_stop = _quota_stop_of(outcome)
    if quota_stop is not None:
        _fail_plan_attempt(ctx.repo_dir, ctx.plan_md_rel, quota_stop)

    report = outcome.report
    # why: an API failure is reported as such, never as a budget breach or a metrics failure
    api_error = (
        None
        if report is not None and report.usable
        else detect_api_error(*(text for turn in outcome.turns for text in (turn.stdout, turn.stderr)))
    )
    if api_error is not None:
        _fail_plan_attempt(ctx.repo_dir, ctx.plan_md_rel, f"the planner agent's API call failed: {api_error}")

    if outcome.budget_failure is not None:
        # why: the reason names the follow-up that actually ran, or none when no stage time was left
        reason = {
            "resume": "resume did not recover",
            "reprompt": "the re-prompt for missing content did not finish",
        }.get(outcome.follow_up or "", "no stage time was left to resume")
        _record_plan_budget_failure(outcome.budget_failure, ctx, stage_timer, reason=reason, run_cmd_fn=run_cmd_fn)
        record_stall_detail(ctx.repo_dir, outcome.budget_failure, reason)
        print(f"Error: {outcome.budget_failure.describe()}; {reason}; the plan is not usable.", file=sys.stderr)
        print(format_stage_summary(stage_timer.stage, "failed", stage_timer.elapsed(), stage_timer.budget_seconds))
        sys.exit(1)

    return outcome


def _resolve_usable_report(ctx: PlanContext, outcome: AuthoringOutcome) -> ArtefactReport | None:
    result = outcome.last
    report = outcome.report
    if report is not None and report.usable:
        if result.returncode != 0 or result.truncated:
            # why: a cut-off final chat message does not matter once the plan on disk is complete
            print(
                f"Info: agent exited with code {result.returncode} (stop reason: {result.stop_reason or 'unknown'}) "
                f"after writing a valid plan file; treating the exit status as informational."
            )
        return report

    if report is None or not report.exists:
        stdout_text = (result.stdout or "").strip()
        stdout_api_error = detect_api_error(stdout_text)
        if stdout_api_error is not None:
            # why: defensive second guard, an API error is never written to the plan path
            _fail_plan_attempt(
                ctx.repo_dir, ctx.plan_md_rel, f"the planner agent's API call failed: {stdout_api_error}"
            )
        if stdout_text:
            print(
                f"WARNING: agent did not write {ctx.plan_md_rel}; falling back to the plan text captured from stdout.",
                file=sys.stderr,
            )
            with open(ctx.plan_md_path, "w") as f:
                f.write(_strip_markdown_fence(stdout_text))
            return validate_artefact(ctx.plan_md_path, PLAN_SPEC)
        print(f"Error: agent command failed or returned empty. code={result.returncode}", file=sys.stderr)
        print(f"Stdout:\n{redact_agent_secrets(result.stdout)}", file=sys.stderr)
        print(f"Stderr:\n{redact_agent_secrets(result.stderr)}", file=sys.stderr)
    return report


def _validate_report_ready(ctx: PlanContext, report: ArtefactReport | None) -> ArtefactReport:
    # why: validate before any ledger append or commit; missing metrics are never back-filled with defaults
    if report is None or not report.metrics_ok:
        missing = ", ".join(report.missing_metrics) if report is not None else ", ".join(PLAN_REQUIRED_METRICS)
        _fail_plan_attempt(
            ctx.repo_dir,
            ctx.plan_md_rel,
            f"metrics validation failed for {ctx.plan_md_rel}: missing or non-numeric overall metrics: {missing}.",
        )
    if not report.size_ok:
        _fail_plan_attempt(
            ctx.repo_dir,
            ctx.plan_md_rel,
            f"Plan generation produced an empty or invalid plan file ({report.size} bytes, at least "
            f"{PLAN_SPEC.size_floor} expected).",
        )
    if report.missing_sections:
        print(f"WARNING: {report.describe()}", file=sys.stderr)
    return report


def handle_authoring_outcome(
    ctx: PlanContext,
    outcome: AuthoringOutcome | None,
    agent_error: str,
    stage_timer: StageTimer,
    run_cmd_fn: Callable[..., subprocess.CompletedProcess[str]],
) -> ArtefactReport:
    checked_outcome = _fail_on_outcome_errors(ctx, outcome, agent_error, stage_timer, run_cmd_fn)
    report = _resolve_usable_report(ctx, checked_outcome)
    return _validate_report_ready(ctx, report)


def commit_plan_and_ledger(
    ctx: PlanContext,
    runner_version: str,
    report: ArtefactReport,
    intent_data: dict,
    hooks: PlannerHooks,
) -> None:
    plan_entry, ev = build_plan_entry(ctx, runner_version, dict(report.metrics), intent_data)
    write_plan_ev(ctx.plan_md_path, ev, proportional_plan_impact(intent_data))
    plans_ledger_dir = os.path.join(ctx.repo_dir, "holon-knowledge/ledger")
    os.makedirs(plans_ledger_dir, exist_ok=True)
    plans_ledger_path = os.path.join(plans_ledger_dir, "plans.jsonl")
    ledger_before = snapshot_files(plans_ledger_files(plans_ledger_path))
    # why: format before the ledger append so the recorded decision is parsed from the committed file
    try:
        format_plan_markdown(ctx.plan_md_rel, ctx.repo_dir)
    except PlanFormatError as e:
        if not e.environment:
            restore_files(ledger_before, plans_ledger_files(plans_ledger_path))
            _fail_plan_attempt(ctx.repo_dir, ctx.plan_md_rel, str(e))
        warning = f"Warning: {redact_agent_secrets(str(e))}; plan kept as written for the flow markdown repair."
        print(warning, file=sys.stderr)
    plan_entry.update(_plan_decision_fields(plan_entry, ctx.plan_md_path, intent_data))
    # why: the row is written after the re-plan notice left the call chain, so the feedback is read as main reads it
    replan_feedback, _merge_notice = split_replan_feedback(read_replan_feedback(os.environ))
    try:
        plan_entry.update(_touch_set_field(ctx.plan_md_path, intent_data, replan_feedback=replan_feedback))
    except ValueError as e:
        restore_files(ledger_before, plans_ledger_files(plans_ledger_path))
        _fail_plan_attempt(ctx.repo_dir, ctx.plan_md_rel, str(e))

    with atomic_ledger_append(plans_ledger_path) as lf:
        lf.write(json.dumps(plan_entry) + "\n")
    validate_ledger_file_unique_ids(plans_ledger_path, id_key="plan_id", parent_key="intent_branch")
    try:
        hooks.check_plan_ev(ctx.plan_md_path, plans_ledger_path, ctx.plan_id, ctx.intent_branch)
    except PlanEvSyncError as e:
        # why: a refused attempt must not leave its plans row for the next attempt's ledger add to commit
        restore_files(ledger_before, plans_ledger_files(plans_ledger_path))
        _fail_plan_attempt(ctx.repo_dir, ctx.plan_md_rel, str(e))

    # why: no push here, the host pushes the branch after this container returns
    hooks.run_cmd(["git", "add", ctx.plan_md_rel, *ledger_commit_paths(ctx.repo_dir, "plans.jsonl")], cwd=ctx.repo_dir)
    commit_msg = f"plan: {ctx.plan_id} created by {ctx.agent_name} ({ctx.model_name})"
    hooks.run_cmd([*PLANNER_GIT_IDENTITY, "commit", "-m", commit_msg], cwd=ctx.repo_dir)
