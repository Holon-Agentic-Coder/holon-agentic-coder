import json
import os
import sys
from dataclasses import dataclass
from typing import Any

from sandbox_executor.entrypoint.impacted_tests import discover_impacted_tests


@dataclass(frozen=True)
class ExecutionPromptInputs:
    plan_data: dict[str, Any]
    plan_content: str
    intent_data: dict[str, Any]


def impacted_test_guidance(repo_dir: str, plan_data: dict[str, Any], intent_data: dict[str, Any]) -> str:
    impacted = discover_impacted_tests(repo_dir, plan_data, intent_data)
    if not impacted.has_targeted_tests():
        return ""
    targeted = " ".join(impacted.test_paths)
    return (
        "\n\nImpacted-test fast iteration:\n"
        f"- Impacted tests for this touch set: {' '.join(impacted.test_paths)}\n"
        f"- During inner coding turns iterate with `uv run pytest {targeted}` plus `uv run task lint`, "
        "not the full 15,000-test suite.\n"
        "- Run `uv run task test` once at the end so full-suite verification stays intact."
    )


def build_execution_prompt(repo_dir: str, plan_branch: str, inputs: ExecutionPromptInputs, exec_id: str) -> str:
    plan_data, plan_content, intent_data = inputs.plan_data, inputs.plan_content, inputs.intent_data
    intent_json = json.dumps(intent_data, indent=2)
    template_path = os.path.join(repo_dir, "holon-config/prompts/executor.template.md")
    template = None
    if os.path.isfile(template_path):
        try:
            with open(template_path, encoding="utf-8") as f:
                template = f.read()
        except OSError as e:
            print(f"Warning: Failed to read {template_path}: {e}; using the built-in prompt.", file=sys.stderr)
    guidance = impacted_test_guidance(repo_dir, plan_data, intent_data)
    if not template:
        return f"Execute plan {plan_branch}.\n\nPlan content:\n{plan_content}\n\nIntent data:\n{intent_json}{guidance}"
    replacements = {
        "{repo_dir}": repo_dir,
        "{plan_id}": str(plan_data.get("plan_id", plan_branch)),
        "{plan_branch}": plan_branch,
        "{intent_id}": str(intent_data.get("intent_id") or intent_data.get("branch") or "unknown"),
        "{exec_id}": exec_id,
        "{notes_path}": f"executions/{exec_id}.md",
        "{intent_json}": intent_json,
    }
    for key, value in replacements.items():
        template = template.replace(key, value)
    # why: substituted last so placeholder-like text inside the plan itself is never expanded
    return template.replace("{plan_content}", plan_content) + guidance
