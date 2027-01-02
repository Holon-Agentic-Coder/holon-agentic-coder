from __future__ import annotations

import argparse
import json
import logging
import os
from typing import Any

from sandbox_executor import cli
from sandbox_executor.cli.commands._flow_amend import (
    _RUNTIME_METADATA_KEYS,
    apply_intent_amendment,
    reject_stray_amend_intent,
)
from sandbox_executor.cli.commands._flow_checkpoint_revision import refuse_stale_amendment_checkpoint
from sandbox_executor.cli.commands._flow_resume import (
    apply_proxy_switches,
    apply_run_switches,
    discover_resume_checkpoint,
    resolve_resumed_runner,
    resolve_resumed_test_modes,
)
from sandbox_executor.cli.commands._flow_resume_guard import judge_review_done_children
from sandbox_executor.exit_errors import CliRefusal, HolonExitError
from sandbox_executor.flow import FlowContext, FlowStage
from sandbox_executor.flow.checkpoint_discovery import _checkpoint_names
from sandbox_executor.flow.github.issues import GitHubIssues, load_open_issue
from sandbox_executor.flow.github.pr_links import IssueReference, qualify_issue_reference
from sandbox_executor.flow.github.watch_merges import MergeWatchError, repo_from_remote
from sandbox_executor.flow.stages.split_resume_stage import _amended_split_resume_stage, _is_amended_split_parent
from sandbox_executor.issue_assumptions import issue_assumption_fields
from sandbox_executor.issue_blockers import blockers_refusal, load_open_blockers
from sandbox_executor.issue_intent import IssueIntentError, intent_from_issue
from sandbox_executor.issue_overlap import overlap_refusal
from sandbox_executor.issue_scope import infer_scope, scope_fields, tracked_paths
from sandbox_executor.launcher import coherence
from sandbox_executor.ref_names import recorded_intent_id, root_intent_slug
from sandbox_executor.review_ensemble import DEFAULT_ENSEMBLE_SIZE

logger = logging.getLogger(__name__)

_PLACEHOLDER_SLUGS = ("unknown", "default")


def _restore_checkpoint_slug(checkpoint: Any, context: Any) -> None:
    intent_data = getattr(context, "intent_data", None)
    if not isinstance(intent_data, dict) or intent_data.get("slug"):
        return
    checkpoint_slug = getattr(checkpoint, "intent_slug", None)
    if isinstance(checkpoint_slug, str):
        stripped = checkpoint_slug.strip()
        if stripped and stripped not in _PLACEHOLDER_SLUGS:
            intent_data["slug"] = stripped
            return
    if recorded_intent_id(intent_data):
        derived_slug, _ = _checkpoint_names(intent_data)
        if derived_slug and derived_slug != "default":
            intent_data["slug"] = derived_slug


def _load_resume_checkpoint(checkpoint_path: str) -> Any:
    if not os.path.exists(checkpoint_path):
        raise CliRefusal(f"Error: Checkpoint file '{checkpoint_path}' does not exist.")
    return cli.load_checkpoint(checkpoint_path)


def _resolve_checkpoint_and_intent(
    args: argparse.Namespace,
) -> tuple[Any | None, dict[str, Any], str, str]:
    context = None
    discovered = discover_resume_checkpoint(args)
    if discovered is not None:
        logger.info("Resuming from checkpoint %s (found for --from-stage %s).", discovered, args.from_stage)
        args.checkpoint = discovered
    reject_stray_amend_intent(args)
    if args.checkpoint:
        checkpoint = _load_resume_checkpoint(args.checkpoint)
        context = checkpoint.context
        _restore_checkpoint_slug(checkpoint, context)
        refuse_stale_amendment_checkpoint(args, context, args.checkpoint, _RUNTIME_METADATA_KEYS)
        # why: a dry run of an amended split flow ends here, so it writes no file and runs no stage
        if (decision := apply_intent_amendment(args, context, args.checkpoint)) is not None:
            raise HolonExitError(decision, exit_code=0)
        judge_review_done_children(args, context)
        if _is_amended_split_parent(context):
            args.from_stage = _amended_split_resume_stage(context, checkpoint.current_stage.value, args.from_stage)
        elif not args.from_stage and checkpoint.current_stage != FlowStage.COMPLETED:
            args.from_stage = checkpoint.current_stage.value

    if context is None:
        intent_data = {}
        if args.intent_file:
            if not os.path.exists(args.intent_file):
                raise CliRefusal(f"Error: Intent file '{args.intent_file}' does not exist.")
            with open(args.intent_file, encoding="utf-8") as f:
                intent_data = json.load(f)
        elif getattr(args, "issue", None) is not None:
            intent_data = _intent_from_issue(args)
        agent_res, model_res = cli.resolve_runner_and_model(args.agent, args.model)
        flow_agent, flow_model = agent_res.value, model_res.value
    else:
        flow_agent, flow_model = resolve_resumed_runner(args, context, args.checkpoint)
        apply_run_switches(context, args)
        intent_data = {}

    return context, intent_data, flow_agent, flow_model


def _check_skip_push(args: argparse.Namespace, context: Any | None) -> None:
    # why: a resumed context already carries this run's switches (a stored skip was dropped), so it decides
    effective_dry_run = bool(context.dry_run if context is not None else args.dry_run)
    effective_skip_push = bool(context.skip_push if context is not None else args.skip_push)
    if effective_skip_push and not effective_dry_run:
        raise CliRefusal(f"Error: {cli.SKIP_PUSH_DISPATCH_ERROR}")


def _check_dry_run_and_preflight(
    args: argparse.Namespace,
    context: Any | None,
    flow_agent: str,
    flow_model: str,
) -> None:
    effective_dry_run = bool(context.dry_run if context is not None else args.dry_run)
    if effective_dry_run:
        logger.info("Pre-flight probe skipped for a dry-run flow (no agent is called).")
    elif not cli.flow_dispatches_agent(args.from_stage):
        logger.info(
            "Pre-flight probe skipped: no remaining stage from '%s' dispatches an agent runner.",
            args.from_stage,
        )
    else:
        preflight = cli.preflight_gate(flow_agent, flow_model, skip=args.skip_preflight)
        if preflight is not None and not preflight.ok:
            raise CliRefusal()


def _origin_slug(target_worktree: str | None) -> str | None:
    try:
        return repo_from_remote(target_worktree)
    except MergeWatchError:
        return None


def _closing_issue(args: argparse.Namespace, target_worktree: str | None) -> str | None:
    reference: IssueReference | None = getattr(args, "issue", None)
    if reference is None:
        return None
    origin = None if reference.owner is not None else _origin_slug(target_worktree)
    try:
        return qualify_issue_reference(reference, origin)
    except ValueError as exc:
        raise CliRefusal(f"Error: --issue {exc}.") from None


def _qualified_issue(args: argparse.Namespace) -> str:
    qualified = _closing_issue(args, args.target_worktree)
    if qualified is None:
        raise CliRefusal("Error: --issue names no issue to seed the intent from.")
    origin = _origin_slug(args.target_worktree)
    repository = qualified.partition("#")[0]
    if origin is not None and repository.casefold() != origin.casefold():
        raise CliRefusal(f"Error: --issue names {qualified} but the target repository's origin is {origin}.")
    return qualified


def _intent_from_issue(args: argparse.Namespace) -> dict[str, Any]:
    qualified = _qualified_issue(args)
    issues = GitHubIssues(args.target_worktree)
    context, failure = load_open_issue(issues, args.issue.number)
    if failure is not None:
        raise CliRefusal(f"Error: --issue {failure}")
    if context is None:
        raise CliRefusal(
            f"Error: --issue {qualified} could not be read from the target repository; "
            "pass an intent file or retry when GitHub is reachable."
        )
    refusal = blockers_refusal(qualified, load_open_blockers(issues, args.issue.number))
    if refusal is not None:
        raise CliRefusal(refusal)
    try:
        intent = intent_from_issue(context)
    except IssueIntentError as exc:
        raise CliRefusal(f"Error: --issue {exc}") from None
    body = str(context.get("body") or "")
    inferred_files = infer_scope(body, tracked_paths(args.target_worktree))
    inferred_scope = scope_fields(inferred_files)
    seeded = {
        **intent,
        "slug": root_intent_slug(intent, intent["goal"] or "task") or f"issue-{args.issue.number}",
        **inferred_scope,
        **issue_assumption_fields(inferred_files, intent["acceptance_criteria"]),
    }
    overlap = overlap_refusal(
        qualified,
        seeded,
        args.target_worktree,
        allow_overlap=bool(getattr(args, "allow_overlap", False)),
        supersedes=getattr(args, "supersedes", None) or (),
    )
    if overlap is not None:
        raise CliRefusal(overlap)
    return seeded


def _update_flow_context(
    context: Any,
    args: argparse.Namespace,
    flow_agent: str,
    flow_model: str,
    proxy_choice: coherence.FlowProxyChoice,
) -> None:
    # why: an opt-out wins over a stale checkpointed token_reduce or mitm_web, so a resume must repeat the flag
    target_worktree = getattr(args, "target_worktree", None)
    if target_worktree and target_worktree != ".":
        context.target_worktree = target_worktree
    context.agent = flow_agent
    context.model = flow_model
    apply_run_switches(context, args)
    context.superseded_pull_requests = sorted(
        set(context.superseded_pull_requests) | set(getattr(args, "supersedes", None) or [])
    )
    if (closing_issue := _closing_issue(args, context.target_worktree)) is not None:
        context.closing_issue = closing_issue
    if args.max_review_iterations is not None:
        context.max_review_iterations = args.max_review_iterations
    if args.ensemble_size is not None:
        context.review_ensemble_size = args.ensemble_size
    apply_proxy_switches(
        context,
        proxy_choice.spawn_sidecar,
        proxy_choice.attach_running_proxy,
        bool(args.mitm_web) and proxy_choice.spawn_sidecar,
        (bool(args.token_reduce or args.mitm_web), bool(args.mitm_web)),
    )


def _resolve_new_test_mode(args: argparse.Namespace, attr: str) -> tuple[bool, str]:
    given = getattr(args, attr, None)
    if given is None:
        return True, "default"
    return bool(given), "switch"


def _log_test_modes(context: Any, modes: dict[str, tuple[bool, str]]) -> None:
    for stage in ("execute", "review"):
        is_targeted, source = modes[stage]
        mode_label = "targeted" if is_targeted else "full"
        context.log(f"Test mode ({stage}): {mode_label} (source: {source}).")
    if context.background_test_measurement and (context.targeted_execute_tests or context.targeted_review_tests):
        context.log(
            "Background test measurement stays inactive in targeted mode; pass both "
            "--full-execute-tests and --full-review-tests to enable it."
        )


def _build_flow_context(
    args: argparse.Namespace,
    context: Any | None,
    intent_data: dict[str, Any],
    flow_agent: str,
    flow_model: str,
) -> Any:
    proxy_choice = coherence.resolve_flow_proxy_choice(bool(args.token_reduce or args.mitm_web))
    target_worktree = getattr(args, "target_worktree", ".")
    kw = {"target_worktree": target_worktree}
    if context is None:
        execute_targeted, execute_source = _resolve_new_test_mode(args, "targeted_execute_tests")
        review_targeted, review_source = _resolve_new_test_mode(args, "targeted_review_tests")
        new_context = FlowContext(
            intent_data=intent_data,
            agent=flow_agent,
            model=flow_model,
            dry_run=args.dry_run,
            skip_push=args.skip_push,
            skip_calibrate=args.skip_calibrate,
            auto_calibrate=not args.skip_calibrate,
            max_review_iterations=args.max_review_iterations,
            review_ensemble_size=args.ensemble_size or DEFAULT_ENSEMBLE_SIZE,
            token_reduce=proxy_choice.spawn_sidecar,
            proxy_attach=proxy_choice.attach_running_proxy,
            mitm_web=bool(args.mitm_web) and proxy_choice.spawn_sidecar,
            allow_overlap=bool(getattr(args, "allow_overlap", False)),
            targeted_execute_tests=execute_targeted,
            targeted_review_tests=review_targeted,
            background_test_measurement=bool(getattr(args, "background_test_measurement", False)),
            superseded_pull_requests=sorted(set(getattr(args, "supersedes", None) or [])),
            closing_issue=_closing_issue(args, target_worktree),
            **kw,
        )
        _log_test_modes(
            new_context,
            {"execute": (execute_targeted, execute_source), "review": (review_targeted, review_source)},
        )
        return new_context
    _update_flow_context(context, args, flow_agent, flow_model, proxy_choice)
    _log_test_modes(context, resolve_resumed_test_modes(context, args))
    return context
