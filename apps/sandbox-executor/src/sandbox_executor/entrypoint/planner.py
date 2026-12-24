#!/usr/bin/env python3
from __future__ import annotations

import os
import sys
import tempfile
import time
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from sandbox_executor.agent_runner import get_runner, get_workspace_dir
from sandbox_executor.artefacts import plan_metrics
from sandbox_executor.budgets import format_stage_summary, read_replan_feedback, resolve_entropy_budget
from sandbox_executor.calibration_predicted import plans_row_revision
from sandbox_executor.entrypoint.execution_args import amended_intent_fields
from sandbox_executor.entrypoint.execution_workspace import start_branch_from_host_fetch
from sandbox_executor.entrypoint.plan_id_unique import _is_plan_id, mint_plan_id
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
from sandbox_executor.ledger import _sanitize_string, read_merged_rows
from sandbox_executor.plan_attempt import clear_failure_detail
from sandbox_executor.plan_ev_sync import check_plan_ev
from sandbox_executor.plan_paths import is_child_plan_branch, is_row_of_plan, plan_file_rel, split_plan_branch
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.ref_names import from_branch_ref, to_branch_ref
from sandbox_executor.turns import run_turn

# why: the plan validator's parser, so plans.jsonl and holon flow never read different numbers from one plan
parse_metrics = plan_metrics
_REVISE_PLAN_TOKEN = "--revise-plan="


def _unique_temp_file(prefix: str, suffix: str) -> str:
    fd, path = tempfile.mkstemp(prefix=prefix, suffix=suffix)
    os.close(fd)
    return path


@dataclass(frozen=True)
class PlanPlacement:
    parent_branch: str
    plan_id: str
    plan_branch: str


def _place_plan(
    repo: GitRepository, repo_dir: str, intent_branch: str, plan_seq: int, agent_model: tuple[str, str]
) -> PlanPlacement:
    # why: a sub-intent's branch is already its plan branch, so the plan lands there and no second P- branch is cut
    if is_child_plan_branch(intent_branch):
        parent, plan_id = split_plan_branch(intent_branch)
        return PlanPlacement(to_branch_ref(parent), plan_id, to_branch_ref(intent_branch))
    prefix = from_branch_ref(intent_branch)
    plan_id = mint_plan_id(repo, repo_dir, prefix, plan_seq, agent_model)
    return PlanPlacement(intent_branch, plan_id, to_branch_ref(f"{prefix}/{plan_id}"))


def _split_revise_token(argv: list[str]) -> tuple[list[str], str | None]:
    revised = [arg.removeprefix(_REVISE_PLAN_TOKEN) for arg in argv if arg.startswith(_REVISE_PLAN_TOKEN)]
    return [arg for arg in argv if not arg.startswith(_REVISE_PLAN_TOKEN)], revised[-1] if revised else None


def _place_revised_plan(intent_branch: str, revised_branch: str) -> PlanPlacement:
    prefix = from_branch_ref(intent_branch)
    plan_id = from_branch_ref(revised_branch).rpartition("/")[2]
    is_plan_of_intent = _is_plan_id(plan_id) and revised_branch == to_branch_ref(f"{prefix}/{plan_id}")
    # why: the token is repository-controlled input, so only the branch form of a plan of this root intent passes
    if is_child_plan_branch(intent_branch) or not is_plan_of_intent:
        raise ValueError(
            f"'{revised_branch}' is not a plan branch of the intent '{intent_branch}'; "
            f"{_REVISE_PLAN_TOKEN}<plan branch> names the existing plan branch whose plan is revised in place"
        )
    return PlanPlacement(intent_branch, plan_id, revised_branch)


def _amendment_notice(ctx: PlanContext, amended_fields: Sequence[str]) -> str:
    named = ", ".join(amended_fields) or "not recorded; compare the intent metadata with the earlier plan"
    return (
        f"The intent was amended after the plan on '{ctx.plan_branch}' was written. "
        f"Amended intent field(s): {named}. "
        "The earlier revision of the plan is committed at the branch tip: read it with "
        f"`git show HEAD:{ctx.plan_md_rel}`. Write revision {ctx.ledger_revision} of the same plan to the same file. "
        "Revise the plan so that the execution changes only what the amendment needs, and mark every step that the "
        "earlier execution already delivered as done. "
        "Keep every path of the earlier Touch Set and add only the paths the amendment needs: the host checks the "
        "whole diff of the execution branch against the Touch Set. "
        "Do not add a sub-intent list: an amended plan is applied on the existing execution branch and cannot be split."
    )


# why: the host can add a revision of its own when it backfills a plan decision, so the rows are not counted
def _next_plan_revision(repo_dir: str, plan_branch: str) -> int:
    rows = read_merged_rows(os.path.join(repo_dir, "holon-knowledge/ledger/plans.jsonl"))
    return max((plans_row_revision(row) for row in rows if is_row_of_plan(row, plan_branch)), default=0) + 1


# why: the earlier plan is valid, so an attempt that writes nothing would pass validation with the old text
@contextmanager
def _earlier_plan_set_aside(ctx: PlanContext) -> Generator[None]:
    if ctx.ledger_revision == 1:
        yield
        return
    start_commit = run_cmd(["git", "rev-parse", "HEAD"], cwd=ctx.repo_dir).stdout.strip()
    Path(ctx.plan_md_path).unlink(missing_ok=True)
    try:
        yield
    except BaseException:
        restore_cmd = ["git", "restore", f"--source={start_commit}", "--staged", "--worktree", "--", ctx.plan_md_rel]
        run_cmd(restore_cmd, cwd=ctx.repo_dir, check=False)
        # why: a budget stop commits the partial plan with its failure row, and that text must not replace the plan
        restore_msg = f"plan: {ctx.plan_id} restored after a failed re-plan"
        commit_cmd = [*PLANNER_GIT_IDENTITY, "commit", "-m", restore_msg, "--", ctx.plan_md_rel]
        run_cmd(commit_cmd, cwd=ctx.repo_dir, check=False)
        raise


def main() -> None:
    argv, revised_branch = _split_revise_token(sys.argv)
    if len(argv) < 4:
        print("Usage: planner.py <intent_branch> <agent_name> <model_name>")
        sys.exit(1)

    intent_branch = argv[1]
    agent_name = argv[2]
    model_name = argv[3]

    runner = get_runner(agent_name)
    runner.validate()

    intent_branch_prefix = from_branch_ref(intent_branch)
    repo_dir = get_workspace_dir()
    clear_failure_detail(repo_dir)

    plan_seq = int(time.time())
    safe_model = _sanitize_string(model_name, fallback="unknown-model")
    repo = GitRepository(repo_dir, runner=run_cmd)
    try:
        if revised_branch is None:
            placement = _place_plan(repo, repo_dir, intent_branch, plan_seq, (agent_name, model_name))
        else:
            placement = _place_revised_plan(intent_branch, revised_branch)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    plan_id, plan_branch = placement.plan_id, placement.plan_branch

    # why: the host already fetched the intent branch into the mounted worktree
    try:
        # why: a plan revised in place starts from its own tip, so the earlier revisions stay below the new one
        base_branch = intent_branch if revised_branch is None else plan_branch
        start_branch_from_host_fetch(repo, repo_dir, base_branch, plan_branch)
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

    plan_md_rel = plan_file_rel(placement.parent_branch, plan_id)
    ctx = PlanContext(
        repo_dir=repo_dir,
        intent_branch=placement.parent_branch,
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
        ledger_revision=_next_plan_revision(repo_dir, plan_branch),
    )
    if revised_branch is not None:
        notice = _amendment_notice(ctx, amended_intent_fields(repo_dir, intent_branch))
        replan_feedback = "\n\n".join(part for part in (notice, replan_feedback) if part)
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
    with _earlier_plan_set_aside(ctx):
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
