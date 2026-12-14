from __future__ import annotations

import json
import os
import time
from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.git_refs import _resolve_branch_ref
from sandbox_executor.flow.git_refs_branches import BRANCH_TIP_SUFFIX
from sandbox_executor.flow.host_remote import remote_error
from sandbox_executor.flow.stages.plan_resume import publish_planned_branches
from sandbox_executor.git import run_git
from sandbox_executor.intent_payload_rules import scope_path
from sandbox_executor.ledger.fragments import ledger_commit_paths
from sandbox_executor.ledger.order import utc_now_z
from sandbox_executor.ledger.route import atomic_ledger_append
from sandbox_executor.ledger.rows import build_plan_id
from sandbox_executor.plan_paths import plan_file_rel, split_plan_branch
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.touch_set import normalise_touch_path

_FAST_PATH_GIT_ENV = {
    "GIT_AUTHOR_NAME": "Holon Fast-Path Agent",
    "GIT_AUTHOR_EMAIL": "fast-path-agent@holon-agentic-coder.com",
    "GIT_COMMITTER_NAME": "Holon Fast-Path Agent",
    "GIT_COMMITTER_EMAIL": "fast-path-agent@holon-agentic-coder.com",
}
_GLOB_CHARACTERS = frozenset("*?[]{}")
_FAST_PATH_METRICS = (
    ("p_success", 0.8),
    ("entropy", 1.0),
    ("impact", 50.0),
    ("cost", 4.0),
    ("learning_value", 1.0),
)
# why: mu=0.5 and lambda=0.3 mirror holon-config/metrics/ev_config.json defaults; the host path stays free of
# why: entrypoint config-loader imports.
_EV_MU = 0.5
_EV_LAMBDA = 0.3
_PLANS_LEDGER_REL = "holon-knowledge/ledger/plans.jsonl"


class _FastPathSynthesisError(RuntimeError):
    pass


def _is_concrete_file_entry(entry: Any) -> bool:
    if not isinstance(entry, str):
        return False
    path = entry.strip()
    # why: glob characters and a trailing slash mark directory or pattern scope, which Stage 3 admission refuses.
    return bool(path) and not path.endswith("/") and not _GLOB_CHARACTERS.intersection(path)


def _carries_replan_feedback(intent_data: Mapping[str, Any]) -> bool:
    return bool(str(intent_data.get("replan_feedback") or "").strip())


def _is_decomposable(intent_data: Mapping[str, Any]) -> bool:
    sub_intents = intent_data.get("sub_intents")
    if isinstance(sub_intents, Sequence) and not isinstance(sub_intents, str | bytes) and sub_intents:
        return True
    return bool(intent_data.get("decomposition"))


def _fast_path_opted_in(intent_data: Mapping[str, Any]) -> bool:
    if intent_data.get("fast_plan"):
        return True
    return "decomposition" in intent_data and not intent_data["decomposition"]


def _fast_path_is_eligible(intent_data: Mapping[str, Any]) -> bool:
    scope = intent_data.get("scope")
    if not isinstance(scope, Sequence) or isinstance(scope, str) or not scope:
        return False
    if not all(_is_concrete_file_entry(entry) for entry in scope):
        return False
    if _carries_replan_feedback(intent_data) or _is_decomposable(intent_data):
        return False
    return _fast_path_opted_in(intent_data)


def _scope_paths(intent_data: Mapping[str, Any]) -> list[str]:
    paths: list[str] = []
    for entry in intent_data.get("scope") or ():
        clean = normalise_touch_path(scope_path(str(entry)))
        if clean and clean not in paths:
            paths.append(clean)
    return paths


def _intent_title(intent_data: Mapping[str, Any]) -> str:
    return str(intent_data.get("title") or intent_data.get("slug") or "intent")


def _intent_goal(intent_data: Mapping[str, Any]) -> str:
    return str(intent_data.get("goal") or intent_data.get("description") or _intent_title(intent_data))


def _acceptance_bullets(intent_data: Mapping[str, Any]) -> list[str]:
    criteria = [str(item).strip() for item in intent_data.get("acceptance_criteria") or () if str(item).strip()]
    return [f"- {criterion}" for criterion in criteria] or [f"- {_intent_goal(intent_data)}"]


def _fast_path_ev() -> float:
    values = dict(_FAST_PATH_METRICS)
    return (
        values["p_success"] * values["impact"]
        + _EV_MU * values["learning_value"]
        - _EV_LAMBDA * values["entropy"]
        - values["cost"]
    )


def _metric_row_fields() -> dict[str, float]:
    values = dict(_FAST_PATH_METRICS)
    values["ev"] = _fast_path_ev()
    return values


def _metrics_table_lines() -> list[str]:
    lines = ["| metric | value |", "| --- | --- |"]
    lines += [f"| {name}_pred | {value:g} |" for name, value in _FAST_PATH_METRICS]
    lines.append(f"| ev_pred | {_fast_path_ev():g} |")
    return lines


def _build_fast_path_plan_markdown(intent_data: Mapping[str, Any], plan_id: str) -> str:
    return "\n".join(
        (
            f"# Plan for {_intent_title(intent_data)}",
            "",
            f"- **Plan ID:** {plan_id}",
            "",
            "## Goal",
            "",
            _intent_goal(intent_data),
            "",
            "## Acceptance Criteria",
            "",
            *_acceptance_bullets(intent_data),
            "",
            "## Overall Plan Metrics",
            "",
            *_metrics_table_lines(),
            "",
            "## Touch Set",
            "",
            *(f"- `{path}`" for path in _scope_paths(intent_data)),
            "",
        )
    )


def _build_fast_path_plan_row(context: FlowContext, intent_prefix: str, plan_id: str) -> dict[str, Any]:
    return {
        "plan_id": plan_id,
        "intent_branch": str(context.intent_branch),
        "agent": context.agent,
        "model": context.model,
        **_metric_row_fields(),
        "created_at": utc_now_z(),
        "plan_file": plan_file_rel(intent_prefix, plan_id),
        "touch_set": [{"path": path} for path in _scope_paths(context.intent_data)],
        "status": "proposed",
    }


def _git_failure_detail(args: list[str], result: Any) -> str:
    detail = result.stderr.strip() if isinstance(result.stderr, str) else ""
    return redact_agent_secrets(f"git {' '.join(args[:2])} failed: {detail or f'exit {result.returncode}'}")


def _run_git_or_raise(repo_dir: str, args: list[str], env: dict[str, str] | None = None) -> None:
    result = run_git(args, cwd=repo_dir, check=False, env=env)
    if result.returncode != 0:
        raise _FastPathSynthesisError(_git_failure_detail(args, result))


def _taken_plan_ids(existing_plans: set[str]) -> set[str]:
    return {plan_id for _, plan_id in (split_plan_branch(branch) for branch in existing_plans) if plan_id}


def _write_plan_file(repo_dir: str, plan_rel: str, markdown: str) -> None:
    plan_path = os.path.join(repo_dir, *plan_rel.split("/"))
    os.makedirs(os.path.dirname(plan_path), exist_ok=True)
    with open(plan_path, "w", encoding="utf-8") as handle:
        handle.write(markdown)


def _append_plan_row(repo_dir: str, row: dict[str, Any]) -> None:
    ledger_path = os.path.join(repo_dir, *_PLANS_LEDGER_REL.split("/"))
    os.makedirs(os.path.dirname(ledger_path), exist_ok=True)
    # why: atomic_ledger_append routes the row into the pending fragment directory, never the canonical ledger.
    with atomic_ledger_append(ledger_path) as handle:
        handle.write(json.dumps(row) + "\n")


def _commit_plan(repo_dir: str, plan_rel: str, message: str) -> None:
    _run_git_or_raise(repo_dir, ["add", plan_rel, *ledger_commit_paths(repo_dir, "plans.jsonl")])
    _run_git_or_raise(repo_dir, ["commit", "-m", message], env={**os.environ, **_FAST_PATH_GIT_ENV})


def _publish(context: FlowContext, intent_prefix: str, existing_plans: set[str], preferred_suffix: str) -> None:
    publish_error = publish_planned_branches(context, intent_prefix, existing_plans, preferred_suffix, remote_error)
    if publish_error is not None:
        raise _FastPathSynthesisError(publish_error)


def _synthesize_and_publish(context: FlowContext, intent_prefix: str, existing_plans: set[str], suffix: str) -> str:
    repo_dir = context.target_worktree
    intent_branch = str(context.intent_branch or "")
    base_ref = _resolve_branch_ref(repo_dir, intent_branch)
    if base_ref is None:
        raise _FastPathSynthesisError(f"could not resolve the intent branch '{intent_branch}' to base the fast path on")
    taken_ids = _taken_plan_ids(existing_plans)
    plan_id = build_plan_id(int(time.time()), intent_prefix, context.agent, context.model, taken_ids)
    plan_branch = f"{intent_prefix}/{plan_id}{BRANCH_TIP_SUFFIX}"
    plan_rel = plan_file_rel(intent_prefix, plan_id)
    _run_git_or_raise(repo_dir, ["checkout", "-q", "-B", plan_branch, base_ref])
    _write_plan_file(repo_dir, plan_rel, _build_fast_path_plan_markdown(context.intent_data, plan_id))
    _append_plan_row(repo_dir, _build_fast_path_plan_row(context, intent_prefix, plan_id))
    _commit_plan(repo_dir, plan_rel, f"plan: {plan_id} synthesized by the Stage 2 fast path")
    context.log(f"Stage 2: fast-path plan '{plan_rel}' synthesized on '{plan_branch}' without a planner dispatch.")
    _publish(context, intent_prefix, existing_plans, suffix)
    return plan_branch


def _synthesize_fast_path_plan(
    context: FlowContext, intent_prefix: str, existing_plans: set[str], preferred_suffix: str
) -> tuple[str, str | None]:
    try:
        return _synthesize_and_publish(context, intent_prefix, existing_plans, preferred_suffix), None
    except (_FastPathSynthesisError, OSError, ValueError) as exc:
        return "", redact_agent_secrets(str(exc)) or type(exc).__name__
