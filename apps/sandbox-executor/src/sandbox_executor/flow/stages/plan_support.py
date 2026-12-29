from __future__ import annotations

import contextlib
import os
from collections.abc import Generator, Mapping
from datetime import UTC, datetime
from typing import Any

from sandbox_executor.budgets import (
    ENV_REPLAN_FEEDBACK,
    ENV_REPLAN_FEEDBACK_FILE,
    REPLAN_FEEDBACK_INLINE_MAX_BYTES,
)
from sandbox_executor.entrypoint.planner import load_metrics_config, parse_metrics
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult
from sandbox_executor.flow.stages.stage_support import stage_success
from sandbox_executor.launcher import env_files
from sandbox_executor.plan_paths import plan_file_rel
from sandbox_executor.quota_park import RECORD_TIME_FORMAT, ExhaustedRunner, park_plan, read_quota_stop
from sandbox_executor.quota_step_down import is_stall_text, step_down_for_quota, step_down_for_stall

_ROW_METRIC_KEYS = ("p_success", "entropy", "impact", "cost", "learning_value", "ev")
_EV_INPUT_KEYS = ("p_success", "impact", "learning_value", "entropy", "cost")


def plan_stage_payload(
    context: FlowContext,
    plan_branch: str,
    plan_file: str,
    metrics: dict[str, Any],
    consulted_ids: list[str],
) -> dict[str, Any]:
    ev_text = f"{metrics['ev']:.2f}" if isinstance(metrics.get("ev"), int | float) else "n/a"
    # why: the producer-accurate completion line is logged by the caller; this line stays producer-neutral.
    context.log(f"Stage 2 plan recorded: '{plan_file}' on '{plan_branch}' (EV={ev_text}).")
    return {
        "plan_id": plan_branch.removesuffix("/_").rsplit("/", 1)[-1],
        "plan_branch": plan_branch,
        "plan_file": plan_file,
        "metrics": metrics,
        "consulted_knowledge_ids": consulted_ids,
    }


def dry_run_plan_result(
    context: FlowContext, start_time: str, plan_branch: str, consulted_ids: list[str]
) -> StageResult:
    plan_id = plan_branch.removesuffix("/_").rsplit("/", 1)[-1]
    intent_prefix = plan_branch.removesuffix("/_").rsplit("/", 1)[0]
    context.plan_branch = plan_branch
    context.log(f"Stage 2 (dry run): planner dispatch skipped; plan branch would be '{plan_branch}'.")
    payload = {
        "plan_id": plan_id,
        "plan_branch": plan_branch,
        "plan_file": plan_file_rel(intent_prefix, plan_id),
        "metrics": {},
        "consulted_knowledge_ids": consulted_ids,
        "dry_run": True,
    }
    return stage_success(context, FlowStage.PLAN, "plan", start_time, payload)


def _next_model_rung(context: FlowContext, failure: StageResult) -> dict[str, Any] | None:
    exhausted = ExhaustedRunner(context.agent, context.model)
    stop = read_quota_stop(failure.error)
    if stop is None:
        return step_down_for_stall(context, exhausted) if is_stall_text(failure.error) else None
    record = step_down_for_quota(context, exhausted, stop)
    if record is None:
        recorded_at = datetime.now(UTC).strftime(RECORD_TIME_FORMAT)
        park_plan(failure.payload, exhausted, stop, recorded_at, context.log)
    return record


def _synthesize_fast_path_metrics(repo_dir: str, inputs: Mapping[str, float]) -> dict[str, float]:
    ev_config = load_metrics_config(repo_dir)
    ev = (
        inputs["p_success"] * inputs["impact"]
        + ev_config.get("mu", 0.5) * inputs["learning_value"]
        - ev_config.get("lambda", 0.3) * inputs["entropy"]
        - inputs["cost"]
    )
    return {
        "p_success": inputs["p_success"],
        "entropy": inputs["entropy"],
        "impact": inputs["impact"],
        "cost": inputs["cost"],
        "learning_value": inputs["learning_value"],
        "ev": ev,
    }


def plan_metrics(repo_dir: str, plan_content: str, plan_row: dict[str, Any]) -> dict[str, Any]:
    metrics: dict[str, Any] = dict(parse_metrics(plan_content))
    for key in _ROW_METRIC_KEYS:
        if isinstance(plan_row.get(key), int | float):
            metrics[key] = float(plan_row[key])
    if "ev" not in metrics and all(k in metrics for k in _EV_INPUT_KEYS):
        ev_cfg = load_metrics_config(repo_dir)
        metrics["ev"] = (
            metrics["p_success"] * metrics["impact"]
            + ev_cfg.get("mu", 0.5) * metrics["learning_value"]
            - ev_cfg.get("lambda", 0.3) * metrics["entropy"]
            - metrics["cost"]
        )
    return metrics


def _restore_env_var(key: str, previous: str | None) -> None:
    if previous is None:
        os.environ.pop(key, None)
    else:
        os.environ[key] = previous


@contextlib.contextmanager
def replan_feedback_env(feedback: str, target_merged_notice: str = "") -> Generator[None]:
    # why: reaches docker run and planner/executor container via env or file, never a ledger; restored on exit.
    combined = "\n\n".join(part for part in (feedback, target_merged_notice) if part)
    if not combined:
        yield
        return
    previous_inline = os.environ.get(ENV_REPLAN_FEEDBACK)
    previous_file = os.environ.get(ENV_REPLAN_FEEDBACK_FILE)
    temp_path: str | None = None
    if len(combined.encode("utf-8")) > REPLAN_FEEDBACK_INLINE_MAX_BYTES:
        temp_path = env_files.write_replan_feedback_file(combined)
        os.environ[ENV_REPLAN_FEEDBACK_FILE] = temp_path
        os.environ.pop(ENV_REPLAN_FEEDBACK, None)
    else:
        os.environ[ENV_REPLAN_FEEDBACK] = combined
        os.environ.pop(ENV_REPLAN_FEEDBACK_FILE, None)
    try:
        yield
    finally:
        _restore_env_var(ENV_REPLAN_FEEDBACK, previous_inline)
        _restore_env_var(ENV_REPLAN_FEEDBACK_FILE, previous_file)
        if temp_path is not None:
            with contextlib.suppress(FileNotFoundError):
                os.remove(temp_path)
