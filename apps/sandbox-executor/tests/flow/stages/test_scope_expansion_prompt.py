from __future__ import annotations

import re
from pathlib import Path

import pytest
from sandbox_executor.flow.stages.plan_scope_guard import _EXPANSION_HEADING_RE, _out_of_scope_touch_set_paths
from sandbox_executor.flow.stages.touch_set_guard import SCOPE_EXPANSION_HEADING, touch_set_replan_feedback
from sandbox_executor.scaffold_prompts import PLANNER_TEMPLATE

REPO_ROOT = Path(__file__).resolve().parents[5]
SHIPPED_PLANNER_TEMPLATE = (REPO_ROOT / "holon-config" / "prompts" / "planner.template.md").read_text(encoding="utf-8")
TEMPLATES = {"shipped": SHIPPED_PLANNER_TEMPLATE, "scaffold": PLANNER_TEMPLATE}
IN_SCOPE_PATH = "src/in_scope.py"
EXPANDED_PATH = "docs/extra.md"
INTENT = {"scope": [IN_SCOPE_PATH]}
TOUCH_SET_SECTION = f"## Touch Set\n\n- `{IN_SCOPE_PATH}`\n- `{EXPANDED_PATH}`\n"
_FIRST_BACKTICKED_SPAN = re.compile(r"`[^`]+`")


def _example_expansion_bullet(template: str, path: str) -> str:
    lines = template.splitlines()
    heading_index = lines.index(SCOPE_EXPANSION_HEADING)
    bullet = next(line for line in lines[heading_index + 1 :] if line.startswith("- `"))
    return _FIRST_BACKTICKED_SPAN.sub(f"`{path}`", bullet, count=1)


def _scope_expansion_section(template: str, path: str) -> str:
    return f"{SCOPE_EXPANSION_HEADING}\n\n{_example_expansion_bullet(template, path)}\n"


def _plan_with(*sections: str) -> str:
    return "# Plan for I-1\n\n" + "\n".join(sections) + "\n---\n\n## Step 1: Do it\n"


@pytest.mark.parametrize("template", TEMPLATES.values(), ids=TEMPLATES.keys())
def test_template_names_the_heading_the_guard_accepts(template: str) -> None:
    assert SCOPE_EXPANSION_HEADING in template.splitlines()
    assert _EXPANSION_HEADING_RE.match(SCOPE_EXPANSION_HEADING)


@pytest.mark.parametrize("template", TEMPLATES.values(), ids=TEMPLATES.keys())
def test_template_example_section_makes_the_guard_accept_the_expanded_path(template: str) -> None:
    with_expansion = _plan_with(TOUCH_SET_SECTION, _scope_expansion_section(template, EXPANDED_PATH))
    without_expansion = _plan_with(TOUCH_SET_SECTION)

    assert _out_of_scope_touch_set_paths(INTENT, with_expansion) == []
    assert _out_of_scope_touch_set_paths(INTENT, without_expansion) == [EXPANDED_PATH]


@pytest.mark.parametrize("template", TEMPLATES.values(), ids=TEMPLATES.keys())
def test_fenced_example_section_is_still_refused(template: str) -> None:
    fenced_section = f"```markdown\n{_scope_expansion_section(template, EXPANDED_PATH)}```\n"

    assert _out_of_scope_touch_set_paths(INTENT, _plan_with(TOUCH_SET_SECTION, fenced_section)) == [EXPANDED_PATH]


def test_replan_feedback_names_the_engine_recorded_expansion_and_its_plan_passes_the_guard() -> None:
    feedback = touch_set_replan_feedback("I-1-x/P-1-a-b/_", [EXPANDED_PATH], 1)
    recorded = {"path": EXPANDED_PATH, "reason": "execution changed the file", "stage": "execute"}

    assert "the engine added these files to the intent's scope expansion" in feedback
    assert "list them in the '## Touch Set' section of the new plan" in feedback
    assert f"They need no entry under the '{SCOPE_EXPANSION_HEADING}' heading" in feedback
    assert "A file on the intent's out_of_scope or reserved list is still refused." in feedback
    assert _out_of_scope_touch_set_paths({**INTENT, "scope_expansion": [recorded]}, _plan_with(TOUCH_SET_SECTION)) == []
    assert _out_of_scope_touch_set_paths(INTENT, _plan_with(TOUCH_SET_SECTION)) == [EXPANDED_PATH]
