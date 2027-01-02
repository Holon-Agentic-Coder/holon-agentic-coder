from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from sandbox_executor.artefacts import plan_write_protocol
from sandbox_executor.criterion_owners import numbered_criteria_section
from sandbox_executor.entrypoint.planner_helpers import PlanContext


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


def write_prompt_and_intent_files(
    ctx: PlanContext,
    template: str,
    intent_data: Mapping[str, object],
    feedback: ReplanNotice,
    hooks: PlannerHooks,
) -> tuple[str, str, str, str]:
    # why: unique names so concurrent plans never clobber each other; cleaned up if any write step raises
    prompt_file: str | None = None
    intent_file: str | None = None
    written = False
    try:
        prompt_file = hooks.unique_temp_file(f"plan_prompt-{ctx.plan_seq}-", ".md")
        intent_file = hooks.unique_temp_file(f"intent-{ctx.plan_seq}-", ".json")
        prompt_parts = [
            template,
            numbered_criteria_section(intent_data),
            "\n\nRepository file structure:\n",
            hooks.get_file_structure(ctx.repo_dir),
        ]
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
        written = True
    finally:
        if not written:
            for temp_f in (prompt_file, intent_file):
                if temp_f is not None and os.path.exists(temp_f):
                    os.remove(temp_f)
    return prompt_file, intent_file, full_prompt, context
