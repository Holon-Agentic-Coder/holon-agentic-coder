from __future__ import annotations

import json
from pathlib import Path

import pytest
from sandbox_executor.entrypoint import conflict_resolver
from sandbox_executor.entrypoint.conflict_resolver import TEMPLATE_PATH, ResolverInput
from sandbox_executor.entrypoint.conflict_resolver_verify import targeted_verification_step
from sandbox_executor.entrypoint.executor.prompt import ExecutionPromptInputs, build_execution_prompt
from sandbox_executor.entrypoint.executor.targeted import FULL_VERIFICATION_STEP, TARGETED_VERIFICATION_STEP
from sandbox_executor.entrypoint.planner_test_mode import TARGETED_PLANNER_TEST_RULE, apply_planner_test_mode
from sandbox_executor.entrypoint.targeted_test_mode import (
    OLDER_TEMPLATE_TARGETED_OVERRIDE_HEADER,
    apply_test_mode_rule,
)
from sandbox_executor.scaffold_prompts import REVIEW_LOOP_TEMPLATE

EXECUTOR_TEMPLATE_PATH = Path("holon-config") / "prompts" / "executor.template.md"
PLAN_TEXT = (
    "# Plan\n\n1. Change `src/a.py`.\n2. Run uv run task test and the full suite.\n"
    "3. Keep the literal {test_verification_step} and {test_run_rule} in the notes.\n"
)
OLDER_PLANNER_TEMPLATE = "Write the plan.\n\nEnd every plan with a step that runs `uv run task test`.\n"
OLDER_EXECUTOR_TEMPLATE = (
    "Execute plan {plan_id} in {repo_dir}.\n\nWhen done, run the full suite with `uv run task test`.\n\n"
    "## Plan\n\n{plan_content}\n"
)
OLDER_RESOLVER_TEMPLATE = (
    "Resolve the conflicts in:\n\n{conflict_paths}\n\nThen run `uv run task test`.\n\n"
    "## The plan of the flow branch\n\n{plan_content}\n"
)


def _appended_rule(rule: str) -> str:
    return f"\n\n{OLDER_TEMPLATE_TARGETED_OVERRIDE_HEADER}\n\n{rule}"


def _executor_prompt(repo: Path, *, targeted_tests: bool) -> str:
    template = repo / EXECUTOR_TEMPLATE_PATH
    template.parent.mkdir(parents=True, exist_ok=True)
    template.write_text(OLDER_EXECUTOR_TEMPLATE, encoding="utf-8")
    inputs = ExecutionPromptInputs({"plan_id": "P-1"}, PLAN_TEXT, {"intent_id": "I-1"}, targeted_tests=targeted_tests)
    return build_execution_prompt(str(repo), "I-1/P-1/_", inputs, "E-1")


def _resolver_prompt(repo: Path, *, targeted_tests: bool) -> str:
    template = repo / TEMPLATE_PATH
    template.parent.mkdir(parents=True, exist_ok=True)
    template.write_text(OLDER_RESOLVER_TEMPLATE, encoding="utf-8")
    plan = repo / "plans" / "P-1.md"
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(PLAN_TEXT, encoding="utf-8")
    request = ResolverInput(
        ("a.py",), "", "HEAD", "MERGE_HEAD", "origin/main", {}, "plans/P-1.md", "tier", targeted_tests=targeted_tests
    )
    return conflict_resolver.build_prompt(str(repo), request, "/tmp/decision.txt")


def test_the_override_header_names_what_the_appended_rule_replaces() -> None:
    assert "replaces every instruction above" in OLDER_TEMPLATE_TARGETED_OVERRIDE_HEADER
    assert "full test suite" in OLDER_TEMPLATE_TARGETED_OVERRIDE_HEADER
    assert "`uv run task test`" in OLDER_TEMPLATE_TARGETED_OVERRIDE_HEADER


@pytest.mark.parametrize(
    ("template", "targeted_tests", "expected"),
    [
        pytest.param("Before [rule] after.\n", True, "Before RULE after.\n", id="placeholder-targeted"),
        pytest.param("Before [rule] after.\n", False, "Before RULE after.\n", id="placeholder-full"),
        pytest.param("No placeholder.\n\n", True, "No placeholder." + _appended_rule("RULE"), id="older-targeted"),
        pytest.param("No placeholder.\n\n", False, "No placeholder.\n\n", id="older-full"),
    ],
)
def test_the_rule_fills_its_placeholder_or_follows_an_older_template_in_targeted_mode(
    template: str, targeted_tests: bool, expected: str
) -> None:
    assert apply_test_mode_rule(template, "[rule]", "RULE", targeted_tests=targeted_tests) == expected


def test_older_planner_template_keeps_its_text_and_gets_the_targeted_rule_appended() -> None:
    targeted = apply_planner_test_mode(OLDER_PLANNER_TEMPLATE, targeted_tests=True)

    assert targeted == OLDER_PLANNER_TEMPLATE.rstrip() + _appended_rule(TARGETED_PLANNER_TEST_RULE)
    assert apply_planner_test_mode(OLDER_PLANNER_TEMPLATE, targeted_tests=False) == OLDER_PLANNER_TEMPLATE


def test_older_executor_template_keeps_template_and_plan_text_and_gets_the_targeted_rule_appended(
    tmp_path: Path,
) -> None:
    rendered_template = (
        f"Execute plan P-1 in {tmp_path}.\n\nWhen done, run the full suite with `uv run task test`.\n\n"
        f"## Plan\n\n{PLAN_TEXT}"
    )

    targeted = _executor_prompt(tmp_path, targeted_tests=True)
    full = _executor_prompt(tmp_path, targeted_tests=False)

    assert targeted.startswith(rendered_template.rstrip() + _appended_rule(TARGETED_VERIFICATION_STEP) + "\n\n")
    assert targeted.count(OLDER_TEMPLATE_TARGETED_OVERRIDE_HEADER) == 1
    assert full.startswith(rendered_template)
    assert OLDER_TEMPLATE_TARGETED_OVERRIDE_HEADER not in full
    assert TARGETED_VERIFICATION_STEP not in full


@pytest.mark.parametrize(
    ("targeted_tests", "step"),
    [(True, TARGETED_VERIFICATION_STEP), (False, FULL_VERIFICATION_STEP)],
    ids=["targeted", "full"],
)
def test_the_verification_placeholder_inside_the_intent_is_never_expanded(
    tmp_path: Path, targeted_tests: bool, step: str
) -> None:
    template = tmp_path / EXECUTOR_TEMPLATE_PATH
    template.parent.mkdir(parents=True)
    template.write_text("Verify: {test_verification_step}\n\nIntent: {intent_json}\n", encoding="utf-8")
    intent = {"intent_id": "I-1", "goal": "Fill {test_verification_step} in the template."}
    inputs = ExecutionPromptInputs({"plan_id": "P-1"}, "# Plan\n", intent, targeted_tests=targeted_tests)

    prompt = build_execution_prompt(str(tmp_path), "I-1/P-1/_", inputs, "E-1")

    assert prompt.startswith(f"Verify: {step}\n\nIntent: {json.dumps(intent, indent=2)}\n")


def test_older_conflict_resolver_template_keeps_template_and_plan_text_and_gets_the_targeted_rule_appended(
    tmp_path: Path,
) -> None:
    rendered_template = (
        "Resolve the conflicts in:\n\n- `a.py`\n\nThen run `uv run task test`.\n\n"
        f"## The plan of the flow branch\n\n{PLAN_TEXT}"
    )
    rule = targeted_verification_step(str(tmp_path), ("a.py",))

    targeted = _resolver_prompt(tmp_path, targeted_tests=True)
    full = _resolver_prompt(tmp_path, targeted_tests=False)

    assert targeted == rendered_template.rstrip() + _appended_rule(rule)
    assert full == rendered_template + "\n"


def test_the_scaffold_review_loop_template_does_not_order_the_full_suite() -> None:
    flat = " ".join(REVIEW_LOOP_TEMPLATE.split())

    assert "`uv run task lint` and `uv run task test`" not in flat
    assert "targeted tests (`uv run pytest <paths>`) by default" in flat
    assert flat.count("`uv run task test`") == flat.count(
        "`uv run task test` only when full review tests are requested"
    )
