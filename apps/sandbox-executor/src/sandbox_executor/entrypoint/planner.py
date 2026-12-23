#!/usr/bin/env python3
from __future__ import annotations

import os
import sys
import tempfile
import time

from sandbox_executor.agent_runner import get_runner, get_workspace_dir
from sandbox_executor.artefacts import plan_metrics
from sandbox_executor.budgets import format_stage_summary, read_replan_feedback, resolve_entropy_budget
from sandbox_executor.entrypoint.execution_workspace import start_branch_from_host_fetch
from sandbox_executor.entrypoint.plan_id_unique import mint_plan_id
from sandbox_executor.entrypoint.planner_helpers import (
    PLANNER_GIT_IDENTITY as PLANNER_GIT_IDENTITY,
)
from sandbox_executor.entrypoint.planner_helpers import (
    PlanContext,
    build_template_values,
    load_planner_template,
    split_replan_feedback,
)
from sandbox_executor.entrypoint.planner_helpers import (
    _fail_plan_attempt as _fail_plan_attempt,
)
from sandbox_executor.entrypoint.planner_helpers import (
    _plan_decision_fields as _plan_decision_fields,
)
from sandbox_executor.entrypoint.planner_helpers import (
    _quota_stop_of as _quota_stop_of,
)
from sandbox_executor.entrypoint.planner_helpers import (
    _strip_markdown_fence as _strip_markdown_fence,
)
from sandbox_executor.entrypoint.planner_helpers import (
    _touch_set_field as _touch_set_field,
)
from sandbox_executor.entrypoint.planner_helpers import (
    build_plan_entry as build_plan_entry,
)
from sandbox_executor.entrypoint.planner_helpers import (
    build_replan_paragraph as build_replan_paragraph,
)
from sandbox_executor.entrypoint.planner_helpers import (
    format_agent_cmd_for_display as format_agent_cmd_for_display,
)
from sandbox_executor.entrypoint.planner_helpers import (
    get_file_structure as get_file_structure,
)
from sandbox_executor.entrypoint.planner_helpers import (
    load_metrics_config as load_metrics_config,
)
from sandbox_executor.entrypoint.planner_helpers import (
    render_placeholders as render_placeholders,
)
from sandbox_executor.entrypoint.planner_helpers import (
    run_cmd as run_cmd,
)
from sandbox_executor.entrypoint.planner_run import (
    PlannerHooks,
    ReplanNotice,
    commit_plan_and_ledger,
    handle_authoring_outcome,
    load_intent_data,
    run_authoring_stage,
)
from sandbox_executor.entrypoint.planner_run import (
    _record_plan_budget_failure as _record_plan_budget_failure,
)
from sandbox_executor.git import GitRepository
from sandbox_executor.ledger import _sanitize_string
from sandbox_executor.plan_attempt import clear_failure_detail
from sandbox_executor.plan_ev_sync import check_plan_ev
from sandbox_executor.plan_paths import plan_file_rel
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.ref_names import from_branch_ref, to_branch_ref
from sandbox_executor.turns import run_turn

# why: the plan validator's parser, so plans.jsonl and holon flow never read different numbers from one plan
parse_metrics = plan_metrics


def _unique_temp_file(prefix: str, suffix: str) -> str:
    fd, path = tempfile.mkstemp(prefix=prefix, suffix=suffix)
    os.close(fd)
    return path


def main() -> None:
    if len(sys.argv) < 4:
        print("Usage: planner.py <intent_branch> <agent_name> <model_name>")
        sys.exit(1)

    intent_branch = sys.argv[1]
    agent_name = sys.argv[2]
    model_name = sys.argv[3]

    runner = get_runner(agent_name)
    runner.validate()

    intent_branch_prefix = from_branch_ref(intent_branch)
    repo_dir = get_workspace_dir()
    clear_failure_detail(repo_dir)

    plan_seq = int(time.time())
    safe_model = _sanitize_string(model_name, fallback="unknown-model")
    repo = GitRepository(repo_dir, runner=run_cmd)
    try:
        plan_id = mint_plan_id(repo, repo_dir, intent_branch_prefix, plan_seq, (agent_name, model_name))
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    plan_branch = to_branch_ref(f"{intent_branch_prefix}/{plan_id}")

    # why: the host already fetched the intent branch into the mounted worktree
    try:
        start_branch_from_host_fetch(repo, repo_dir, intent_branch, plan_branch)
    except RuntimeError as exc:
        print(f"Error: {redact_agent_secrets(str(exc))}")
        sys.exit(1)

    from sandbox_executor.flow.stage_conflicts import check_and_resolve_stage_conflicts

    check_and_resolve_stage_conflicts(repo_dir=repo_dir, target_branch="main", stage_name="plan")

    intent_data = load_intent_data(repo_dir, intent_branch_prefix)
    # why: one budget for the whole handoff, shared by the prompt, the plans.jsonl row and the executor
    entropy_budget = resolve_entropy_budget({}, intent_data)
    # why: re-plan feedback reaches the agent only via prompt and temp intent file, never a ledger or a merge notice
    replan_feedback, merge_notice = split_replan_feedback(read_replan_feedback(os.environ))

    plan_md_rel = plan_file_rel(intent_branch_prefix, plan_id)
    ctx = PlanContext(
        repo_dir=repo_dir,
        intent_branch=intent_branch,
        intent_branch_prefix=intent_branch_prefix,
        plan_id=plan_id,
        plan_branch=plan_branch,
        plan_seq=plan_seq,
        agent_name=agent_name,
        model_name=model_name,
        safe_model=safe_model,
        entropy_budget=entropy_budget,
        plan_md_rel=plan_md_rel,
        plan_md_path=os.path.join(repo_dir, plan_md_rel),
    )
    hooks = PlannerHooks(
        run_cmd=run_cmd,
        run_turn=run_turn,
        get_runner=get_runner,
        unique_temp_file=_unique_temp_file,
        get_file_structure=get_file_structure,
        build_replan_paragraph=build_replan_paragraph,
        check_plan_ev=check_plan_ev,
    )

    template = render_placeholders(
        load_planner_template(repo_dir),
        build_template_values(ctx, runner.get_version(), intent_data),
    )
    outcome, agent_error, stage_timer, runner_version = run_authoring_stage(
        ctx,
        template,
        intent_data,
        ReplanNotice(replan_feedback, merge_notice),
        hooks,
    )
    report = handle_authoring_outcome(ctx, outcome, agent_error, stage_timer, hooks.run_cmd)
    commit_plan_and_ledger(ctx, runner_version, report, intent_data, hooks)

    print(f"Plan branch '{plan_branch}' successfully created and committed.")
    print(format_stage_summary(stage_timer.stage, "ok", stage_timer.elapsed(), stage_timer.budget_seconds))


if __name__ == "__main__":
    main()
