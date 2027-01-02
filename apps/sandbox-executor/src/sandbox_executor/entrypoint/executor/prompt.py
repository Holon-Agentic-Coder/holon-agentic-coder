import json
import os
import sys
from dataclasses import dataclass
from typing import Any

from sandbox_executor.entrypoint.executor.criterion_proof_notes import criterion_proof_prompt_section
from sandbox_executor.entrypoint.executor.impacted_tests import (
    FULL_SUITE_COMMAND,
    resolve_impacted_tests,
    touch_set_from_plan,
)
from sandbox_executor.entrypoint.executor.targeted import (
    FULL_VERIFICATION_STEP,
    TARGETED_VERIFICATION_STEP,
    targeted_test_guidance,
)
from sandbox_executor.entrypoint.targeted_test_mode import with_targeted_rule_appended

_VERIFICATION_STEP_PLACEHOLDER = "{test_verification_step}"


@dataclass(frozen=True)
class ExecutionPromptInputs:
    plan_data: dict[str, Any]
    plan_content: str
    intent_data: dict[str, Any]
    targeted_tests: bool = False


def _impacted_test_guidance(repo_dir: str, plan_content: str) -> str:
    selection = resolve_impacted_tests(repo_dir, touch_set_from_plan(plan_content))
    if selection.runs_full_suite:
        return ""
    listed = "\n".join(f"- {path}" for path in selection.files)
    return (
        f"\n\nImpacted tests for this plan's touch set: run the targeted pre-check first and then "
        f"`{' '.join(FULL_SUITE_COMMAND)}` once it passes:\n{listed}\n\n"
        f"Pre-check command: `{' '.join(selection.command)}`"
    )


def build_execution_prompt(repo_dir: str, plan_branch: str, inputs: ExecutionPromptInputs, exec_id: str) -> str:
    plan_data, plan_content, intent_data = inputs.plan_data, inputs.plan_content, inputs.intent_data
    intent_json = json.dumps(intent_data, indent=2)
    guidance_for = targeted_test_guidance if inputs.targeted_tests else _impacted_test_guidance
    guidance = guidance_for(repo_dir, plan_content)
    notes_rel = f"executions/{exec_id}.md"
    proof_section = criterion_proof_prompt_section(repo_dir, intent_data, notes_rel)
    template_path = os.path.join(repo_dir, "holon-config/prompts/executor.template.md")
    template = None
    if os.path.isfile(template_path):
        try:
            with open(template_path, encoding="utf-8") as f:
                template = f.read()
        except OSError as e:
            print(f"Warning: Failed to read {template_path}: {e}; using the built-in prompt.", file=sys.stderr)
    if not template:
        return (
            f"Execute plan {plan_branch}.\n\nPlan content:\n{plan_content}\n\n"
            f"Intent data:\n{intent_json}{guidance}{proof_section}"
        )
    verification_step = TARGETED_VERIFICATION_STEP if inputs.targeted_tests else FULL_VERIFICATION_STEP
    # why: decided on the raw template so placeholder-like text inside the plan never counts as the placeholder
    older_template = _VERIFICATION_STEP_PLACEHOLDER not in template
    replacements = {
        "{repo_dir}": repo_dir,
        "{plan_id}": str(plan_data.get("plan_id", plan_branch)),
        "{plan_branch}": plan_branch,
        "{intent_id}": str(intent_data.get("intent_id") or intent_data.get("branch") or "unknown"),
        "{exec_id}": exec_id,
        "{notes_path}": notes_rel,
        # why: filled before the intent so placeholder-like text inside the intent is never expanded
        _VERIFICATION_STEP_PLACEHOLDER: verification_step,
        "{intent_json}": intent_json,
    }
    for key, value in replacements.items():
        template = template.replace(key, value)
    # why: substituted last so placeholder-like text inside the plan itself is never expanded
    rendered = template.replace("{plan_content}", plan_content)
    if older_template and inputs.targeted_tests:
        rendered = with_targeted_rule_appended(rendered, verification_step)
    return rendered + guidance + proof_section
