from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import NoReturn

from sandbox_executor.decomposition_rule import should_decompose
from sandbox_executor.entrypoint.planner_touch_set_guard import reject_broad_entries_for_file_scope
from sandbox_executor.ledger.order import utc_now_z
from sandbox_executor.module_budget_guard import module_budget_change_authorised, refusal_message, without_budget_config
from sandbox_executor.plan_attempt import discard_untracked_plan_file, write_failure_detail
from sandbox_executor.plan_ev_calibration import EvBiasCorrection, ev_bias_correction
from sandbox_executor.plan_ev_sync import PlanMetrics, rounded_plan_ev
from sandbox_executor.proportional_metric import proportional_plan_impact
from sandbox_executor.quota_park import rendered_quota_cause
from sandbox_executor.redaction import redact_agent_secrets, redact_command, redact_command_args
from sandbox_executor.replan_touch_set import scope_files_to_keep
from sandbox_executor.touch_set import TouchSet, TouchSetEntry, entry_matches, parse_touch_set_section
from sandbox_executor.touch_set_overlap import broad_entries
from sandbox_executor.turns import AuthoringOutcome

# why: the mounted host worktree's repository config is shared and read-only, so the identity goes on the command line
PLANNER_GIT_IDENTITY = (
    "git",
    "-c",
    "user.email=planner-agent@holon-agentic-coder.com",
    "-c",
    "user.name=Holon Planner Agent",
)

_AGENT_ARG_DISPLAY_LEN = 100

_FALLBACK_PLANNER_TEMPLATE = """Based on the following intent JSON:
{intent_json}
Generate a detailed markdown implementation plan.
Include metrics in this format:
| metric | value |
| p_success_pred | {p_success_pred} |
| entropy_pred | {entropy_pred} |
| impact_pred | {impact_pred} |
| cost_pred | {cost_pred} |
| learning_value_pred | {learning_value_pred} |
| ev_pred | {ev_pred} |
"""


@dataclass(frozen=True)
class PlanContext:
    repo_dir: str
    intent_branch: str
    intent_branch_prefix: str
    plan_id: str
    plan_branch: str
    plan_seq: int
    agent_name: str
    model_name: str
    safe_model: str
    entropy_budget: float
    plan_md_rel: str
    plan_md_path: str
    ledger_revision: int = 1


# why: one pass, so a value is never rescanned and braces inside it are never re-expanded
def render_placeholders(template: str, values: Mapping[str, str]) -> str:
    if not values:
        return template
    names = "|".join(re.escape(name) for name in sorted(values, key=len, reverse=True))
    pattern = re.compile(r"\{(" + names + r")(?![A-Za-z0-9_])\}?")
    return pattern.sub(lambda match: values[match.group(1)], template)


# why: git's own error messages can carry the GitHub token when a remote URL embeds it
def run_cmd(
    args: list[str], cwd: str | None = None, env: dict[str, str] | None = None, check: bool = True
) -> subprocess.CompletedProcess[str]:
    print(f"Running: {redact_command(args)}")
    result = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True)
    if result.returncode != 0 and check:
        print(f"Command failed with code {result.returncode}")
        print(f"Stdout:\n{redact_agent_secrets(result.stdout)}")
        print(f"Stderr:\n{redact_agent_secrets(result.stderr)}")
        sys.exit(result.returncode)
    return result


def get_file_structure(root_dir: str, max_depth: int = 3) -> str:
    lines = []
    root_dir = os.path.abspath(root_dir)
    prefix_len = len(root_dir) + 1

    for root, dirs, files in os.walk(root_dir):
        # why: os.walk only skips the directories removed from its list in place
        dirs[:] = [d for d in dirs if not d.startswith(".")]

        rel_path = root[prefix_len:]
        depth = rel_path.count(os.sep) + 1 if rel_path else 0
        if depth >= max_depth:
            dirs[:] = []

        indent = "  " * depth
        if rel_path:
            lines.append(f"{indent}{os.path.basename(root)}/")
        else:
            lines.append("./")

        for f in files:
            if not f.startswith("."):
                lines.append(f"{indent}  {f}")

    return "\n".join(lines)


def load_metrics_config(repo_dir: str) -> dict:
    config = {"lambda": 0.3, "mu": 0.5}
    ev_config_path = os.path.join(repo_dir, "holon-config/metrics/ev_config.json")
    if os.path.exists(ev_config_path):
        try:
            with open(ev_config_path) as f:
                data = json.load(f)
                raw_lambda = float(data["lambda"]) if "lambda" in data else config["lambda"]
                raw_mu = float(data["mu"]) if "mu" in data else config["mu"]
                # why: out-of-range values fall back to the docs/metrics.md defaults
                if 0 < raw_lambda <= 1.0:
                    config["lambda"] = raw_lambda
                else:
                    print(
                        f"Warning: 'lambda' value {raw_lambda} out of range (0, 1]. Using default.",
                        file=sys.stderr,
                    )
                if 0 < raw_mu <= 1.0:
                    config["mu"] = raw_mu
                else:
                    print(
                        f"Warning: 'mu' value {raw_mu} out of range (0, 1]. Using default.",
                        file=sys.stderr,
                    )
        except Exception as e:
            print(f"Warning: Failed to load {ev_config_path}: {e}. Using defaults.", file=sys.stderr)
    return config


def build_replan_paragraph(feedback: str, entropy_budget: float) -> str:
    return (
        "\n\n## Re-plan request\n\n"
        f"{feedback}\n\n"
        f"Write a smaller plan whose overall entropy_pred is at or below the entropy budget of {entropy_budget}. "
        "Only if the request above offers a sub-intent list and the work cannot fit, add a level-2 heading "
        "'## Sub-intent list' followed by one bullet per concrete child intent.\n"
    )


# why: redaction runs before the clamp so truncating an argument never splits a credential
def format_agent_cmd_for_display(cmd: list[str]) -> str:
    print_cmd = []
    for arg in redact_command_args(cmd):
        if len(arg) > _AGENT_ARG_DISPLAY_LEN:
            print_cmd.append(arg[:_AGENT_ARG_DISPLAY_LEN] + "...")
        else:
            print_cmd.append(arg)
    return " ".join(print_cmd)


# why: the rule runs on the plan as committed (after prettier), so sub_intents match what readers parse
def _plan_decision_fields(plan_entry: dict, plan_md_path: str, intent_data: dict | None) -> dict:
    with open(plan_md_path, encoding="utf-8") as f:
        plan_content = f.read()
    return should_decompose(plan_entry, plan_content, intent_data).to_plan_fields()


# why: a file the intent scope names is already authorised, so the row keeps it when the re-plan's section omits it
def _with_violated_scope_files(touch_set: TouchSet, intent_data: Mapping | None, replan_feedback: str) -> TouchSet:
    intent_scope = intent_data.get("scope") if intent_data else None
    uncovered_scope_files = TouchSet(
        tuple(
            TouchSetEntry(path)
            for path in scope_files_to_keep(intent_scope, replan_feedback)
            if not any(entry_matches(entry, path) for entry in touch_set.entries)
        )
    )
    if not module_budget_change_authorised(intent_data):
        uncovered_scope_files, _removed = without_budget_config(uncovered_scope_files)
    if not uncovered_scope_files.entries:
        return touch_set
    added_paths = ", ".join(entry.path for entry in uncovered_scope_files.entries)
    print(f"Note: recorded in the touch set the violated files the intent scope names: {added_paths}", file=sys.stderr)
    return TouchSet(touch_set.entries + uncovered_scope_files.entries)


# why: advisory only; the frozen budget config is dropped so it never serialises Stage 3 admission
def _touch_set_field(plan_md_path: str, intent_data: Mapping | None = None, *, replan_feedback: str = "") -> dict:
    try:
        with open(plan_md_path, encoding="utf-8") as f:
            touch_set = parse_touch_set_section(f.read())
    except (OSError, ValueError) as e:
        print(f"Warning: could not parse the plan's touch set: {e}", file=sys.stderr)
        return {"touch_set": None}
    if touch_set is None:
        print("Warning: the plan has no '## Touch Set' section; recording touch_set as null.", file=sys.stderr)
        return {"touch_set": None}
    if not module_budget_change_authorised(intent_data):
        touch_set, removed = without_budget_config(touch_set)
        if removed:
            print(f"Warning: dropped from the touch set. {refusal_message(removed)}", file=sys.stderr)
    touch_set = _with_violated_scope_files(touch_set, intent_data, replan_feedback)
    reject_broad_entries_for_file_scope(touch_set, intent_data)
    if broad := broad_entries(touch_set):
        print(
            f"Warning: the touch set has folder or wildcard entries ({', '.join(broad)}); they match every existing "
            "file below them at Stage 3 admission, so prefer module paths.",
            file=sys.stderr,
        )
    return {"touch_set": touch_set.to_row()}


# why: the failure detail file lets the host's plan stage name the real cause
def _fail_plan_attempt(repo_dir: str, plan_md_rel: str, message: str) -> NoReturn:
    message = redact_agent_secrets(message)
    print(f"Error: {message}", file=sys.stderr)
    discard_untracked_plan_file(repo_dir, plan_md_rel)
    write_failure_detail(repo_dir, message)
    sys.exit(1)


def _strip_markdown_fence(text: str) -> str:
    match = re.search(r"```(?:markdown|md)?\s*\n(.*?)\n```", text, re.DOTALL)
    return match.group(1).strip() if match else text


def _quota_stop_of(outcome: AuthoringOutcome) -> str | None:
    result = outcome.last
    if result.returncode == 0 or (outcome.report is not None and outcome.report.usable):
        return None
    cause = getattr(result, "start_error", None) or rendered_quota_cause(result, datetime.now(UTC))
    return f"the planner agent exited with code {result.returncode} ({cause})" if cause else None


def split_replan_feedback(raw_feedback: str) -> tuple[str, str]:
    if "## Target branch merged" in raw_feedback:
        head_part, tail_part = raw_feedback.split("## Target branch merged", 1)
        return head_part.strip(), f"## Target branch merged{tail_part}".strip()
    return raw_feedback, ""


def load_planner_template(repo_dir: str) -> str:
    template_path = os.path.join(repo_dir, "holon-config/prompts/planner.template.md")
    if os.path.exists(template_path):
        with open(template_path) as f:
            return f.read()
    return _FALLBACK_PLANNER_TEMPLATE


def build_template_values(ctx: PlanContext, runner_version: str, intent_data: Mapping[str, object]) -> dict[str, str]:
    return {
        "timestamp": str(ctx.plan_seq),
        "agent": ctx.agent_name,
        "agent_version": runner_version,
        "model": ctx.model_name,
        "intent_id": str(intent_data.get("intent_id", intent_data.get("branch", ctx.intent_branch_prefix))),
        "parent_intent_id": str(intent_data.get("parent_intent_id", "NONE")),
        "description": str(intent_data.get("description", "")),
        "plan_id": ctx.plan_id,
        "plan_file": ctx.plan_md_rel,
        "date": utc_now_z(),
        "intent_json": json.dumps(intent_data, indent=2),
        "safe_model": ctx.safe_model,
        "budget_from_intent": str(ctx.entropy_budget),
    }


def build_plan_entry(
    ctx: PlanContext,
    runner_version: str,
    metrics: Mapping[str, float],
    intent_data: Mapping[str, object] | None = None,
) -> tuple[dict[str, object], float]:
    ev_config = load_metrics_config(ctx.repo_dir)
    p_success = metrics["p_success"]
    entropy = metrics["entropy"]
    metric_impact = proportional_plan_impact(intent_data)
    impact = metrics["impact"] if metric_impact is None else metric_impact
    cost = metrics["cost"]
    learning_value = metrics["learning_value"]
    bias = EvBiasCorrection(0.0, 0)
    if metric_impact is None:
        bias = ev_bias_correction(ctx.repo_dir, ev_config["lambda"], ev_config["mu"])
    ev_uncorrected = rounded_plan_ev(
        PlanMetrics(p_success, impact, learning_value, entropy, cost),
        ev_config["lambda"],
        ev_config["mu"],
    )
    ev = round(ev_uncorrected + bias.correction, 4)
    timestamp_str = utc_now_z()
    plan_entry: dict[str, object] = {
        "plan_id": ctx.plan_id,
        "intent_branch": ctx.intent_branch,
        "agent": ctx.agent_name,
        "agent_version": runner_version,
        "model": ctx.model_name,
        "p_success": p_success,
        "entropy": entropy,
        "impact": impact,
        "cost": cost,
        "learning_value": learning_value,
        "ev": ev,
        "ev_uncorrected": ev_uncorrected,
        "ev_bias_correction": bias.correction,
        "ev_bias_rows": bias.rows_used,
        "created_at": timestamp_str,
        "plan_file": ctx.plan_md_rel,
        "status": "proposed",
        "entropy_budget": ctx.entropy_budget,
    }
    if ctx.ledger_revision > 1:
        plan_entry["ledger_revision"] = ctx.ledger_revision
    return plan_entry, ev
