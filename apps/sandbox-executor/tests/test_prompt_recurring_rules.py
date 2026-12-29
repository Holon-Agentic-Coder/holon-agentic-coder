import pathlib

import pytest
from sandbox_executor.scaffold_prompts import EXECUTOR_TEMPLATE, PLANNER_TEMPLATE

from tests.test_prompt_templates import missing_phrases

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
PROMPTS_DIR = REPO_ROOT / "holon-config" / "prompts"
RECURRING_RULE_LABELS = (
    "file_growth",
    "allow_list",
    "reuse_helper",
    "drift_tested_docs",
    "stated_outcome",
    "lint_and_touched_tests",
)
RECURRING_RULE_PHRASES = (
    "Never grow a file over 1,000 lines; put new code and new tests in a new focused module.",
    "Check inputs a repository controls against an allow-list, never a deny-list.",
    "Reuse an existing helper; never copy one.",
    "Documentation that lists code items (keys, modules, commands) is generated or drift-tested, "
    "never hand-maintained.",
    "When the intent asks for a stated outcome (a cause, a seed, a measurement), "
    "the pull request description states it.",
    "Run lint and the tests of the touched area before ending the turn.",
)
PROMPT_TEXTS = {
    "shipped_planner": (PROMPTS_DIR / "planner.template.md").read_text(encoding="utf-8"),
    "shipped_executor": (PROMPTS_DIR / "executor.template.md").read_text(encoding="utf-8"),
    "scaffold_planner": PLANNER_TEMPLATE,
    "scaffold_executor": EXECUTOR_TEMPLATE,
}
PROMPT_RULE_CASES = [
    (template_name, rule_label, phrase)
    for template_name in PROMPT_TEXTS
    for rule_label, phrase in zip(RECURRING_RULE_LABELS, RECURRING_RULE_PHRASES, strict=True)
]


@pytest.mark.parametrize(
    ("template_name", "rule_label", "phrase"),
    PROMPT_RULE_CASES,
    ids=[f"{template_name}-{rule_label}" for template_name, rule_label, _ in PROMPT_RULE_CASES],
)
def test_prompt_text_carries_recurring_rule(template_name: str, rule_label: str, phrase: str) -> None:
    assert missing_phrases(PROMPT_TEXTS[template_name], phrase.lower()) == [], (
        f"{template_name} rule {rule_label} misses required phrases"
    )
