import json
import pathlib
import re
from collections.abc import Callable
from types import SimpleNamespace

import pytest
from sandbox_executor.entrypoint.execution_args import (
    CONTINUE_EXECUTION_TOKEN,
    TARGETED_EXECUTE_TESTS_FLAG,
    ExecutionArgs,
)
from sandbox_executor.entrypoint.executor import (
    ExecutionPromptInputs,
    ExecutionRun,
    build_execution_prompt,
)
from sandbox_executor.entrypoint.executor import seams as executor_seams
from sandbox_executor.entrypoint.executor.continue_branch import amendment_note
from sandbox_executor.entrypoint.executor.targeted import TARGETED_VERIFICATION_STEP
from sandbox_executor.entrypoint.planner import render_placeholders
from sandbox_executor.entrypoint.targeted_test_mode import replace_full_suite_steps
from sandbox_executor.review_ensemble import ReviewerResult, parse_review_trailer
from sandbox_executor.review_report import ROLES_CLOSE, ROLES_OPEN, parse_reviewer_detail
from sandbox_executor.scaffold_prompts import EXECUTOR_TEMPLATE, PLANNER_TEMPLATE, REVIEW_LOOP_TEMPLATE

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
TEMPLATES = sorted((REPO_ROOT / "holon-config" / "prompts").glob("*.template.md"))
COMPLETE = re.compile(r"\{([a-z][a-z0-9_]*)\}")
PLANNER_KEYS = {
    "timestamp",
    "agent",
    "agent_version",
    "model",
    "intent_id",
    "parent_intent_id",
    "description",
    "plan_id",
    "plan_file",
    "date",
    "intent_json",
    "safe_model",
    "budget_from_intent",
}
REVIEW_TEMPLATE_PATH = REPO_ROOT / "holon-config" / "prompts" / "review_loop.template.md"
MARKDOWN_TEMPLATE = REVIEW_TEMPLATE_PATH.read_text(encoding="utf-8")
REVIEW_TEMPLATES = {"markdown": MARKDOWN_TEMPLATE, "scaffold": REVIEW_LOOP_TEMPLATE}
CONFLICT_RESOLVER_PROMPT = (REPO_ROOT / "holon-config" / "prompts" / "conflict_resolver.template.md").read_text(
    encoding="utf-8"
)
FORMER_REVIEW_PROMPT_LINES = 288
POSTED_SHAPE_HEADING = "## Posted review shape"
REVIEWER_DATA_SECTION = ("### Reviewer data block", "\n---\n")
UNANIMOUS_APPROVAL_INVARIANT = ("3. **Unanimous approval**", "4. **Nits are actioned**")
CI_GATE_CONTRACT_RULE = ("**CI is the engine's gate**", "\n\n")
REVIEW_INVARIANT_PHRASES = (
    "approves unanimously",
    "zero critical, zero important and zero open nit findings",
    "every ci check passes",
    "check mergeability",
    "before posting a review or adding calibration",
    "sandbox_executor.flow.record_review_action()",
    "try_append_action_record(..., preserve_shape=true)",
    "review only the increment since the last reviewed commit",
    "fresh context",
    "never pauses",
    "never run `gh pr merge`",
    "merging remains with the human maintainer",
)
TEST_RUN_RULE_PHRASES = (
    "only when the intent requires measuring performance or timing behaviour",
    "state n and the reason",
    'never open-ended or "many" runs',
    "-n auto --dist worksteal",
    "median",
)
FOREGROUND_RULE_PHRASES = (
    "run tests and lint in the foreground",
    "wait for the result in the same turn",
    "never background a command",
    "and end the turn",
)
CODE_PLACEMENT_RULE_PHRASES = (
    "module that owns the data",
    "one module per stage, command, runner or provider",
    "c901 <= 10",
    "plr0912 <= 12",
    "plr0913 <= 5",
    "plr0915 <= 50",
    "without adding inline '# noqa' suppressions",
    "intention-revealing names in the domain language",
    "no new imports from entrypoints into the host flow engine",
)
TOUCH_SET_SIZING_PHRASES = (
    "touch set at module granularity",
    "prefers adding focused modules over growing existing files past ~400 lines",
)


def known_names(texts: list[str]) -> set[str]:
    return PLANNER_KEYS | {name for text in texts for name in COMPLETE.findall(text)}


def unmatched_placeholders(text: str, names: set[str]) -> list[tuple[int, str]]:

    def opener(group: set[str], close_ahead: str) -> str:
        alternatives = "|".join(map(re.escape, sorted(group))) or r"(?!)"
        return r"\{(" + alternatives + r")(?![A-Za-z0-9_])" + close_ahead

    planner = opener(names & PLANNER_KEYS, r"(?!\})")
    prose = opener(names - PLANNER_KEYS, r"(?![^{}\n]*\})")
    pattern = re.compile(planner + "|" + prose)
    return [(text.count("\n", 0, m.start()) + 1, m.group(m.lastindex)) for m in pattern.finditer(text)]


def test_lint_flags_injected_partial_brace() -> None:
    sample = "plans/{plan_id}.md\nsee {plan_id here\nand {plan_id"
    assert unmatched_placeholders(sample, {"plan_id"}) == [(2, "plan_id"), (3, "plan_id")]


def test_lint_ignores_prose_braces_and_longer_names() -> None:
    sample = "{standard | elevated | critical}\n{\n{plan_identifier}\n{plan_id}\n{bullets with rule IDs}"
    assert unmatched_placeholders(sample, {"plan_id", "standard", "bullets"}) == []


def test_lint_flags_closed_but_malformed_planner_placeholder() -> None:
    sample = "plans/{plan_id here}.md\n{standard here}\n{plan_id}"
    assert unmatched_placeholders(sample, {"plan_id", "standard"}) == [(1, "plan_id")]


def test_shipped_templates_have_no_unmatched_placeholders() -> None:
    assert TEMPLATES, "no holon-config/prompts/*.template.md found"
    texts = {path.name: path.read_text(encoding="utf-8") for path in TEMPLATES}
    names = known_names(list(texts.values()))
    defects = [(name, line, ph) for name, text in texts.items() for line, ph in unmatched_placeholders(text, names)]
    assert defects == [], f"unmatched placeholder braces (file, line, name): {defects}"


def rendered_planner() -> str:
    template = (REPO_ROOT / "holon-config" / "prompts" / "planner.template.md").read_text(encoding="utf-8")
    return render_placeholders(template, {name: f"dummy-{name}" for name in PLANNER_KEYS})


def rendered_executor() -> str:
    return build_execution_prompt(
        repo_dir=str(REPO_ROOT),
        plan_branch="P-1-test",
        inputs=ExecutionPromptInputs(
            plan_data={"plan_id": "P-1-test"},
            plan_content="Dummy plan.",
            intent_data={"intent_id": "I-1-test"},
        ),
        exec_id="E-1-test",
    )


def missing_phrases(text: str, *phrases: str) -> list[str]:
    flat = " ".join(text.split()).lower()
    return [phrase for phrase in phrases if phrase not in flat]


@pytest.mark.parametrize("render", [rendered_planner, rendered_executor], ids=["planner", "executor"])
def test_rendered_templates_carry_test_run_rule(render: Callable[[], str]) -> None:
    assert missing_phrases(render(), *TEST_RUN_RULE_PHRASES) == []


@pytest.mark.parametrize(
    "render",
    [rendered_planner, rendered_executor, lambda: MARKDOWN_TEMPLATE, lambda: CONFLICT_RESOLVER_PROMPT],
    ids=["planner", "executor", "review_loop", "conflict_resolver"],
)
def test_templates_require_foreground_test_and_lint_runs(render: Callable[[], str]) -> None:
    assert missing_phrases(render(), *FOREGROUND_RULE_PHRASES) == []


def test_rendered_executor_runs_suite_once_and_commits_each_step() -> None:
    assert (
        missing_phrases(
            rendered_executor(),
            "uv run pytest <paths>",
            "uv run task test",
            "after each completed plan step, stage and commit the work on the current branch",
            "never push, rebase, amend, squash or switch branches",
        )
        == []
    )
    assert ".venv/bin/pytest" not in rendered_executor().lower()


def test_rendered_executor_expands_every_placeholder() -> None:
    text = rendered_executor()
    leftovers = [
        name for name in ("repo_dir", "plan_id", "intent_id", "exec_id", "notes_path") if f"{{{name}}}" in text
    ]
    assert leftovers == []
    assert "executions/E-1-test.md" in text


def fenced_block(text: str, after: str) -> str:
    match = re.search(r"^```[a-z]*\n(.*?)^```$", text.partition(after)[2], re.MULTILINE | re.DOTALL)
    assert match, f"no fenced block after {after!r}"
    return match.group(1)


def section_between(text: str, heading: str, end: str) -> str:
    _, found, following = text.partition(heading)
    assert found, f"no {heading!r} in the text"
    return following.partition(end)[0]


def test_review_prompt_and_scaffold_twin_share_one_posted_shape():
    shape = fenced_block(MARKDOWN_TEMPLATE, POSTED_SHAPE_HEADING)
    assert shape == fenced_block(REVIEW_LOOP_TEMPLATE, POSTED_SHAPE_HEADING)
    assert section_between(MARKDOWN_TEMPLATE, *REVIEWER_DATA_SECTION) == section_between(
        REVIEW_LOOP_TEMPLATE, *REVIEWER_DATA_SECTION
    )
    assert "Stage 5 calibration will be added to this PR before merge. Merging remains with the human maintainer." in (
        shape
    )


@pytest.mark.parametrize("name", sorted(REVIEW_TEMPLATES))
def test_review_prompt_wraps_description_and_diff_in_four_backtick_fences(name):
    text = REVIEW_TEMPLATES[name]
    assert "````markdown\n{pr_description}\n````" in text
    assert "````diff\n{diff}\n````" in text
    assert "```markdown\n{pr_description}" not in text.replace("````markdown", "")
    assert "```diff\n{diff}" not in text.replace("````diff", "")


def test_review_prompt_is_shorter_and_has_no_registry_matrix_or_legend():
    assert len(MARKDOWN_TEMPLATE.splitlines()) < FORMER_REVIEW_PROMPT_LINES
    for text in REVIEW_TEMPLATES.values():
        for banned in ("Persona Registry", "Activation Matrix", "CRITICAL / BLOCKER", "Standard Review Output Schema"):
            assert banned not in text


@pytest.mark.parametrize("name", sorted(REVIEW_TEMPLATES))
def test_review_prompt_keeps_every_loop_invariant(name):
    assert missing_phrases(REVIEW_TEMPLATES[name], *REVIEW_INVARIANT_PHRASES) == [], (
        f"the {name} review prompt misses required phrases"
    )


def test_review_prompt_says_the_on_disk_trailer_is_never_posted():
    assert missing_phrases(MARKDOWN_TEMPLATE, "written to on-disk reports only and never posted to the pr") == []
    assert "VERDICT: <APPROVED" not in fenced_block(MARKDOWN_TEMPLATE, POSTED_SHAPE_HEADING)


def test_review_prompt_example_report_parses_with_the_real_parsers():
    example = next(
        block
        for block in re.findall(r"^```text\n(.*?)^```$", MARKDOWN_TEMPLATE, re.MULTILINE | re.DOTALL)
        if ROLES_OPEN in block
    )
    assert ROLES_OPEN in section_between(MARKDOWN_TEMPLATE, *REVIEWER_DATA_SECTION) and ROLES_CLOSE in example
    parsed = parse_review_trailer(example)
    detail = parse_reviewer_detail(ReviewerResult.completed(1, "a", "m", "r", example, parsed))

    assert [(role.role, role.verdict) for role in detail.roles] == [("Testing", "PASS")]
    assert [claim.evidence for claim in detail.verified] == ["tests/test_review_report.py"]


@pytest.mark.parametrize("render", [rendered_planner, rendered_executor], ids=["planner", "executor"])
def test_rendered_templates_carry_code_placement_rule(render: Callable[[], str]) -> None:
    assert missing_phrases(render(), *CODE_PLACEMENT_RULE_PHRASES) == []


def test_rendered_planner_carries_touch_set_and_file_sizing_rules() -> None:
    assert missing_phrases(rendered_planner(), *TOUCH_SET_SIZING_PHRASES) == []


@pytest.mark.parametrize("name", sorted(REVIEW_TEMPLATES))
def test_review_templates_carry_file_growth_and_complexity_gates(name: str) -> None:
    assert (
        missing_phrases(
            REVIEW_TEMPLATES[name],
            "flag growth of any file over 1,000 lines as important",
            "flag new inline complexity suppressions as important",
            "check that new behaviour lives in the module that owns the data with no new entrypoint-to-engine imports",
        )
        == []
    )


@pytest.mark.parametrize("name", sorted(REVIEW_TEMPLATES))
def test_review_templates_leave_ci_to_the_engine_gate(name: str) -> None:
    assert (
        missing_phrases(
            section_between(REVIEW_TEMPLATES[name], "## Reviewer turn contract", "### Reviewer data block"),
            "never run, watch or wait on `gh pr checks`",
            "never activate a ci role",
            "pending, red or unmeasured",
        )
        == []
    )
    assert (
        missing_phrases(
            section_between(REVIEW_TEMPLATES[name], *UNANIMOUS_APPROVAL_INVARIANT),
            "post-review ci gate",
            "every ci check passes",
        )
        == []
    )


def test_review_template_twins_share_the_ci_gate_wording() -> None:
    markdown, scaffold = REVIEW_TEMPLATES["markdown"], REVIEW_TEMPLATES["scaffold"]
    for bounds in (UNANIMOUS_APPROVAL_INVARIANT, CI_GATE_CONTRACT_RULE):
        assert section_between(markdown, *bounds) == section_between(scaffold, *bounds)


def test_scaffold_templates_carry_code_placement_rule() -> None:
    for template_name, template_text in [("planner", PLANNER_TEMPLATE), ("executor", EXECUTOR_TEMPLATE)]:
        assert missing_phrases(template_text, *CODE_PLACEMENT_RULE_PHRASES) == [], (
            f"the scaffold {template_name} misses required phrases"
        )
    assert missing_phrases(PLANNER_TEMPLATE, *TOUCH_SET_SIZING_PHRASES) == []


@pytest.mark.parametrize("template_text", [PLANNER_TEMPLATE, rendered_planner()], ids=["scaffold", "shipped"])
def test_planner_templates_request_touch_set_section(template_text: str) -> None:
    assert missing_phrases(template_text, "the touch set goes in a `## touch set` section") == []
    assert "\n## touch set\n" in template_text.lower()


LOCK_DEFECT_PHRASE = (
    "a `uv.lock` change that no `pyproject.toml` dependency or `requires-python` change explains is a defect"
)


def test_review_loop_template_treats_stray_lock_changes_as_a_defect() -> None:
    template = (REPO_ROOT / "holon-config" / "prompts" / "review_loop.template.md").read_text(encoding="utf-8")
    assert missing_phrases(template, LOCK_DEFECT_PHRASE, "git checkout {target_branch} -- uv.lock") == []


def test_resolver_prompt_treats_stray_lock_changes_as_a_defect() -> None:
    from sandbox_executor.entrypoint.review_loop import _build_resolver_prompt

    prompt = _build_resolver_prompt("/r", "head", 1, [], "/d.json")
    assert missing_phrases(prompt, LOCK_DEFECT_PHRASE, "git checkout <base> -- uv.lock") == []


def test_executor_template_and_scaffold_treat_stray_lock_changes_as_a_defect() -> None:
    assert missing_phrases(rendered_executor(), LOCK_DEFECT_PHRASE) == []
    assert missing_phrases(EXECUTOR_TEMPLATE, LOCK_DEFECT_PHRASE) == []


SHARED_WORKTREE_RULE = "the workspace is the shared flow worktree, so never move head in it"


def test_review_loop_template_and_resolver_prompt_keep_the_shared_worktree_on_its_branch() -> None:
    from sandbox_executor.entrypoint.review_loop import _build_resolver_prompt

    template = (REPO_ROOT / "holon-config" / "prompts" / "review_loop.template.md").read_text("utf-8")
    resolver = _build_resolver_prompt("/r", "head", 1, [], "/d.json")
    for text in (template, resolver):
        assert missing_phrases(text, SHARED_WORKTREE_RULE, "`gh pr checkout`", "`git show <rev>:<path>`") == []


BUDGET_CONFIG_PATH = "`holon-config/hygiene/module_budgets.json`"


@pytest.mark.parametrize(
    ("render", "phrases"),
    [
        (rendered_planner, ("is split into smaller modules", "the module budget configuration is frozen")),
        (rendered_executor, ("split the module into smaller modules", "never edit the frozen module budget")),
        (
            lambda: (REPO_ROOT / "holon-config" / "prompts" / "review_loop.template.md").read_text("utf-8"),
            ("fixed by splitting it into smaller modules", "as a critical finding", "the resolver never edits it"),
        ),
    ],
    ids=["planner", "executor", "review-loop"],
)
def test_templates_say_split_the_module_and_never_change_the_budget(render: Callable[[], str], phrases) -> None:
    assert missing_phrases(render(), BUDGET_CONFIG_PATH, "`module_budget_change`", *phrases) == []


def test_resolver_prompt_says_split_and_never_edit_the_budget() -> None:
    from sandbox_executor.entrypoint.review_loop import _build_resolver_prompt

    prompt = _build_resolver_prompt("/r", "head", 1, [], "/d.json")
    assert missing_phrases(prompt, "splitting it into smaller modules", BUDGET_CONFIG_PATH) == []


REVIEW_OPERATING_RULES = {
    "conflict gate": (
        "`mergeable` and `mergestatestatus`",
        "on `conflicting` or `dirty`, merge `{target_branch}` into the pr head first",
        "never approve a conflicting head",
    ),
    "ledger-only fast resolution": (
        "only `holon-knowledge/ledger/*.jsonl` files conflict",
        "insert each head-only row at its `created_at` slot among them",
        "do not rerun the test suite",
    ),
    "authentic data": ("only authentic data from real runs, diffs and ci", "never use synthetic"),
    "test command": ("run tests only via `uv run pytest`",),
}


@pytest.mark.parametrize("rule", sorted(REVIEW_OPERATING_RULES))
def test_review_loop_template_states_each_operating_rule(rule: str) -> None:
    assert missing_phrases(MARKDOWN_TEMPLATE, *REVIEW_OPERATING_RULES[rule]) == [], (
        f"the {rule} rule misses required phrases"
    )


def test_conflict_resolver_template_carries_the_shared_rules_and_forbids_git_writes() -> None:
    assert (
        missing_phrases(
            CONFLICT_RESOLVER_PROMPT,
            *TEST_RUN_RULE_PHRASES,
            *CODE_PLACEMENT_RULE_PHRASES,
            "edit the conflicted files listed above",
            "edit existing test files outside the list",
            *(f"`git {command}`" for command in ("add", "commit", "merge", "checkout", "reset", "stash")),
            "cannot_decide: <reason>",
        )
        == []
    )


SELF_EXPLAINING_RULE_PHRASES = (
    "code is self-explaining",
    "names state the intent of every statement",
    "extracted into a function whose name says what it does",
    "no docstrings and no explanatory comments",
    "the only allowed comment is a `# why:` comment",
    "never what the code does",
    "machine directives stay allowed",
    "shellcheck directives",
    "scripts/check_self_explaining.py",
)


@pytest.mark.parametrize(
    "render",
    [rendered_planner, rendered_executor, lambda: MARKDOWN_TEMPLATE, lambda: CONFLICT_RESOLVER_PROMPT],
    ids=["planner", "executor", "review_loop", "conflict_resolver"],
)
def test_templates_state_the_self_explaining_code_invariant(render: Callable[[], str]) -> None:
    assert missing_phrases(render(), *SELF_EXPLAINING_RULE_PHRASES) == []


def test_review_loop_template_reports_added_docstrings_and_comments_as_important() -> None:
    assert (
        missing_phrases(MARKDOWN_TEMPLATE, "report any added docstring or explanatory comment as an important finding")
        == []
    )


@pytest.mark.parametrize("template_text", [PLANNER_TEMPLATE, rendered_planner()], ids=["scaffold", "shipped"])
def test_planner_templates_forbid_broad_touch_set_entries(template_text: str) -> None:
    assert (
        missing_phrases(
            template_text,
            "never collapse concrete module or file paths into trailing-`/` directory entries "
            "or wildcard globs (`*`, `**`, `?`) whenever concrete paths exist",
            "when the intent `scope` lists concrete files, every `## touch set` entry must be a concrete file path",
        )
        == []
    )
    assert "{repository_relative_path_or_glob}" not in template_text
    assert "- `tests/`" not in template_text


EXECUTOR_TEMPLATE_PATH = REPO_ROOT / "holon-config" / "prompts" / "executor.template.md"
FULL_SUITE_STEP = ("3. Verify from the repository root", "4. Run tests repeatedly")
TARGETED_PLAN = "# Plan\n\n## Touch Set\n\n- `src/pkg/alpha.py`\n\n## Step 1\n\nChange the value.\n"
PLAN_WITH_FULL_SUITE_STEP = f"{TARGETED_PLAN}\n## Step 2\n\n1. Run the full suite with `uv run task test`.\n"
OLDER_TEMPLATE = (
    "Old template for {plan_id} in {repo_dir}.\n\n"
    "- Implement the plan.\n"
    "- When the work is done, run the\n  complete check: the Full Test Suite\n  has to be green.\n"
    "- Write the notes to {notes_path}.\n\n{plan_content}\n"
)
PROSE_TEMPLATE = (
    "# Run the full suite for {plan_id}\n\n"
    "Implement the plan in {repo_dir}.\n\n"
    "  When the work is done, run the affected tests and then\n  `uv run task test` once. Never background it.\n\n"
    "{plan_content}\n"
)
SKIP_SENTENCE = "any step in the plan that asks for the complete test run is skipped"
TARGETED_COMMAND = "uv run pytest -m 'not integration_test and not stress' tests/test_alpha.py"


def _target_repository(root: pathlib.Path, template: str) -> str:
    for relative, content in {
        "holon-config/prompts/executor.template.md": template,
        "src/pkg/alpha.py": "VALUE = 1\n",
        "tests/test_alpha.py": "from pkg.alpha import VALUE\n",
    }.items():
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_text(content, encoding="utf-8")
    return str(root)


def _executor_prompt(repo_dir: str, plan_content: str, **flags: bool) -> str:
    inputs = ExecutionPromptInputs({"plan_id": "P-1-test"}, plan_content, {"intent_id": "I-1-test"}, **flags)
    return build_execution_prompt(repo_dir, "P-1-test", inputs, "E-1-test")


def test_executor_template_still_asks_for_the_full_suite() -> None:
    step = section_between(EXECUTOR_TEMPLATE_PATH.read_text(encoding="utf-8"), *FULL_SUITE_STEP)

    assert missing_phrases(step, "then the full suite once with `uv run task test`") == []


def test_executor_prompt_with_the_flag_off_is_the_prompt_without_the_field(tmp_path: pathlib.Path) -> None:
    repo_dir = _target_repository(tmp_path, EXECUTOR_TEMPLATE_PATH.read_text(encoding="utf-8"))

    prompt = _executor_prompt(repo_dir, TARGETED_PLAN, targeted_tests=False)

    assert prompt == _executor_prompt(repo_dir, TARGETED_PLAN)
    assert (
        "run the targeted pre-check first and then `uv run task test` once it passes:\n- tests/test_alpha.py" in prompt
    )
    assert missing_phrases(prompt, "then the full suite once with `uv run task test`") == []
    assert SKIP_SENTENCE not in prompt.lower()


def test_executor_prompt_with_the_flag_off_keeps_an_older_repository_template_byte_identical(
    tmp_path: pathlib.Path,
) -> None:
    repo_dir = _target_repository(tmp_path, OLDER_TEMPLATE)

    assert _executor_prompt(repo_dir, TARGETED_PLAN) == (
        f"Old template for P-1-test in {repo_dir}.\n\n"
        "- Implement the plan.\n"
        "- When the work is done, run the\n  complete check: the Full Test Suite\n  has to be green.\n"
        f"- Write the notes to executions/E-1-test.md.\n\n{TARGETED_PLAN}\n"
        "\n\nImpacted tests for this plan's touch set: run the targeted pre-check first and then "
        "`uv run task test` once it passes:\n- tests/test_alpha.py\n\n"
        "Pre-check command: `uv run pytest tests/test_alpha.py`"
    )


def test_targeted_executor_prompt_replaces_only_the_verification_step(tmp_path: pathlib.Path) -> None:
    template = EXECUTOR_TEMPLATE_PATH.read_text(encoding="utf-8")
    repo_dir = _target_repository(tmp_path, template)
    full_suite_step = FULL_SUITE_STEP[0] + section_between(template, *FULL_SUITE_STEP)

    prompt = _executor_prompt(repo_dir, TARGETED_PLAN, targeted_tests=True)

    full_prompt, _, full_guidance = _executor_prompt(repo_dir, TARGETED_PLAN).partition("\n\nImpacted tests for")
    body, _, guidance = prompt.partition("\n\nTargeted tests for")
    assert full_guidance and guidance
    assert body == full_prompt.replace(full_suite_step, f"3. {TARGETED_VERIFICATION_STEP}\n")
    assert body != full_prompt
    assert f"- tests/test_alpha.py\n\nTargeted test command: `{TARGETED_COMMAND}`" in guidance
    assert missing_phrases(prompt, *FOREGROUND_RULE_PHRASES, "uv run pytest <paths>", SKIP_SENTENCE) == []


def test_targeted_executor_prompt_carries_no_full_suite_instruction(tmp_path: pathlib.Path) -> None:
    repo_dir = _target_repository(tmp_path, EXECUTOR_TEMPLATE_PATH.read_text(encoding="utf-8"))

    flat = " ".join(_executor_prompt(repo_dir, TARGETED_PLAN, targeted_tests=True).split()).lower()

    assert "uv run task test" not in flat
    assert "full suite" not in flat
    assert "full test suite" not in flat
    assert flat.count("complete test run") == 1
    assert "uv run task test" not in TARGETED_VERIFICATION_STEP


def test_targeted_executor_prompt_replaces_a_wrapped_step_of_an_older_template(tmp_path: pathlib.Path) -> None:
    repo_dir = _target_repository(tmp_path, OLDER_TEMPLATE)

    prompt = _executor_prompt(repo_dir, TARGETED_PLAN, targeted_tests=True)

    assert prompt.startswith(
        f"Old template for P-1-test in {repo_dir}.\n\n- Implement the plan.\n- {TARGETED_VERIFICATION_STEP}\n"
        f"- Write the notes to executions/E-1-test.md.\n\n{TARGETED_PLAN}\n\n\nTargeted tests for this plan"
    )
    assert "Full Test Suite" not in prompt


def test_targeted_executor_prompt_replaces_a_paragraph_that_asks_for_the_full_suite(tmp_path: pathlib.Path) -> None:
    repo_dir = _target_repository(tmp_path, PROSE_TEMPLATE)

    prompt = _executor_prompt(repo_dir, PLAN_WITH_FULL_SUITE_STEP, targeted_tests=True)

    rewritten_plan = f"{TARGETED_PLAN}\n## Step 2\n\n1. {TARGETED_VERIFICATION_STEP}\n"
    assert prompt.startswith(
        f"# Run the full suite for P-1-test\n\nImplement the plan in {repo_dir}.\n\n"
        f"  {TARGETED_VERIFICATION_STEP} Never background it.\n\n"
        f"{rewritten_plan}\n\n\nTargeted tests for this plan"
    )
    assert prompt.count("uv run task test") == 0


def test_targeted_executor_prompt_replaces_full_suite_steps_in_the_plan_text(
    tmp_path: pathlib.Path,
) -> None:
    repo_dir = _target_repository(tmp_path, EXECUTOR_TEMPLATE_PATH.read_text(encoding="utf-8"))

    prompt = _executor_prompt(repo_dir, PLAN_WITH_FULL_SUITE_STEP, targeted_tests=True)

    assert "uv run task test" not in prompt
    assert f"1. {TARGETED_VERIFICATION_STEP}" in prompt
    assert missing_phrases(prompt, SKIP_SENTENCE, "merge-request ci") == []


@pytest.mark.parametrize(
    "step_line",
    [
        "1. Run the full suite with `uv run task test`.",
        "1. Run the complete unit test suite before committing.",
        "1. Run the entire test suite and ensure it passes.",
        "1. Run the whole suite once.",
        "1. Run the complete test run for the repo.",
    ],
)
@pytest.mark.parametrize("with_template", [True, False], ids=["template", "built-in"])
def test_targeted_executor_prompt_rewrites_legacy_plan_full_suite_steps(
    tmp_path: pathlib.Path, step_line: str, with_template: bool
) -> None:
    repo_dir = _target_repository(tmp_path, "Plan:\n{plan_content}\n" if with_template else "")
    (tmp_path / "tests" / "test_beta.py").write_text("def test_beta():\n    assert True\n", encoding="utf-8")
    plan = (
        "# Plan\n\n## Touch Set\n\n- `src/pkg/alpha.py`\n\n## Step 1\n\n"
        f"- Run `uv run pytest tests/test_alpha.py`.\n{step_line} Also check `tests/test_beta.py`.\n"
    )

    prompt = _executor_prompt(repo_dir, plan, targeted_tests=True)

    assert "uv run task test" not in prompt
    assert f"1. {TARGETED_VERIFICATION_STEP}" in prompt
    assert "- Run `uv run pytest tests/test_alpha.py`." in prompt
    assert "- tests/test_alpha.py" in prompt
    assert "- tests/test_beta.py" in prompt


class _CapturedPrompt(Exception):
    pass


@pytest.mark.parametrize(
    "step_line",
    [
        "1. Run the full suite with `uv run task test`.",
        "1. Run the complete unit test suite before committing.",
    ],
    ids=["task-test", "complete-unit-suite"],
)
def test_targeted_amended_execution_run_rewrites_full_suite_steps_and_keeps_amendment_note(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, step_line: str
) -> None:
    repo_dir = _target_repository(tmp_path, EXECUTOR_TEMPLATE_PATH.read_text(encoding="utf-8"))
    (tmp_path / "tests" / "test_beta.py").write_text("def test_beta():\n    assert True\n", encoding="utf-8")
    plan_branch = "I-1-test/P-1-test/_"
    continued_branch = "I-1-test/P-1-test/E-100-codex-m/_"
    notes_rel = "executions/E-100-codex-m.md"
    args = ExecutionArgs.from_argv(
        [
            "executor.py",
            plan_branch,
            "codex",
            "m",
            f"{CONTINUE_EXECUTION_TOKEN}{continued_branch}",
            TARGETED_EXECUTE_TESTS_FLAG,
        ]
    )
    assert (args.continued_branch, args.targeted_execute_tests) == (continued_branch, True)

    def capture(_build_cmd: Callable[[str], list[str]], full_prompt: str, **_kwargs: object) -> None:
        raise _CapturedPrompt(full_prompt)

    monkeypatch.setattr(executor_seams, "supervise_authoring_turn", capture)
    run = ExecutionRun(args)
    run.repo_dir = repo_dir
    run.exec_id = "E-100-codex-m"
    run.exec_seq = 100
    run.plan_data = {"plan_id": "P-1-test", "revision": 2}
    run.plan_content = (
        "# Revised Plan\n\n## Touch Set\n\n- `src/pkg/alpha.py`\n\n## Step 1\n\n"
        f"- Run `uv run pytest tests/test_alpha.py`.\n{step_line} Also check `tests/test_beta.py`.\n"
    )
    run.intent_data = {
        "intent_id": "I-1-test",
        "goal": "amended goal",
        "amendment_in_place": {"amended_fields": ["acceptance_criteria", "goal"]},
    }
    run.runner = SimpleNamespace(uses_stdin=False)

    with pytest.raises(_CapturedPrompt) as captured:
        run.run_turns()

    prompt = str(captured.value)
    assert amendment_note(continued_branch, run.intent_data, notes_rel) in prompt
    assert "Amended intent field(s): acceptance_criteria, goal." in prompt
    assert "uv run task test" not in prompt
    assert "full suite" not in prompt.lower()
    assert "complete unit test suite" not in prompt.lower()
    assert f"1. {TARGETED_VERIFICATION_STEP}" in prompt
    assert "- Run `uv run pytest tests/test_alpha.py`." in prompt
    assert "- tests/test_alpha.py" in prompt
    assert "- tests/test_beta.py" in prompt
    assert f"Targeted test command: `{TARGETED_COMMAND} tests/test_beta.py`" in prompt


@pytest.mark.parametrize("with_template", [True, False], ids=["template", "built-in"])
def test_targeted_executor_prompt_without_a_selection_says_no_tests_were_found(
    tmp_path: pathlib.Path, with_template: bool
) -> None:
    repo_dir = _target_repository(tmp_path, EXECUTOR_TEMPLATE_PATH.read_text(encoding="utf-8") if with_template else "")

    prompt = _executor_prompt(repo_dir, "Dummy plan.", targeted_tests=True)

    assert missing_phrases(prompt, "no targeted tests were found for this plan", SKIP_SENTENCE) == []
    assert "uv run task test" not in prompt
    assert "Targeted test command" not in prompt


_WRAPPED_TEMPLATE = """Directives:

1. Implement the plan.
2. Do not summarise.
3. Verify from the repository root: run the affected tests first, then the full suite once
   with `uv run task
   test`, and ensure all tests pass. Never background
   a command.
4. Record every run.

- Keep the lint clean.
- Run the Full Test Suite before you finish.
  It must pass.

Closing paragraph that mentions nothing.
"""


def test_a_wrapped_numbered_step_and_a_bullet_replace_only_full_suite_sentences() -> None:
    rewritten = replace_full_suite_steps(_WRAPPED_TEMPLATE, "Run only the targeted tests.")

    assert rewritten == (
        "Directives:\n\n1. Implement the plan.\n2. Do not summarise.\n"
        "3. Run only the targeted tests. Never background\n   a command.\n"
        "4. Record every run.\n\n- Keep the lint clean.\n- Run only the targeted tests. It must pass.\n\n"
        "Closing paragraph that mentions nothing.\n"
    )


def test_replacement_keeps_the_indentation_and_the_marker() -> None:
    text = "  * first\n  * then `uv run task test`\n    wrapped\n  * last"

    assert replace_full_suite_steps(text, "targeted") == "  * first\n  * targeted\n  * last"
    assert (
        replace_full_suite_steps("Lint.\n\n  Then the\n  full suite.\n# End", "targeted")
        == "Lint.\n\n  targeted\n# End"
    )


@pytest.mark.parametrize(
    "text",
    ["", "No list here.\n", "1. Run `uv run pytest tests/test_a.py`.\n2. Lint.\n", "## Run uv run task test\n"],
)
def test_text_without_a_full_suite_step_comes_back_identical(text: str) -> None:
    assert replace_full_suite_steps(text, "targeted") == text


PLACEHOLDER_PARAGRAPH_TEMPLATE = (
    "Implement the plan in {repo_dir}.\n\n"
    "When the work is done, run the full suite once with `uv run task test`.\n"
    "{plan_content}\n"
    "**Intent:** {intent_json}\n"
    "Never background a command.\n"
)


def test_targeted_executor_prompt_keeps_the_plan_and_the_intent_of_a_full_suite_paragraph(
    tmp_path: pathlib.Path,
) -> None:
    repo_dir = _target_repository(tmp_path, PLACEHOLDER_PARAGRAPH_TEMPLATE)
    intent_json = json.dumps({"intent_id": "I-1-test"}, indent=2)

    prompt = _executor_prompt(repo_dir, TARGETED_PLAN, targeted_tests=True)

    assert prompt.startswith(
        f"Implement the plan in {repo_dir}.\n\n{TARGETED_VERIFICATION_STEP}\n{TARGETED_PLAN}\n"
        f"**Intent:** {intent_json}\nNever background a command.\n\n\nTargeted tests for this plan"
    )
    assert "uv run task test" not in prompt


@pytest.mark.parametrize(
    ("text", "rewritten"),
    [
        ("Run the full suite.\n{plan_content}\n", "targeted\n{plan_content}\n"),
        ("{plan_content}\nRun the full suite.\n", "{plan_content}\ntargeted\n"),
        (
            "3. Run `uv run task test`, then read\n   the plan: {plan_content}\n   and the full suite.\n4. Stop.\n",
            "3. targeted\n   the plan: {plan_content}\n   targeted\n4. Stop.\n",
        ),
        ("Run the full suite for {plan_id}.\n", "Run the full suite for {plan_id}.\n"),
    ],
)
def test_a_placeholder_line_is_never_part_of_a_replaced_block(text: str, rewritten: str) -> None:
    assert replace_full_suite_steps(text, "targeted") == rewritten


@pytest.mark.parametrize(
    ("text", "rewritten"),
    [
        (
            "1. Lint.\n2. Verify:\n   ```bash\n   # every test\n   uv run task test\n   ```\n3. Record.\n",
            "1. Lint.\n2. targeted\n3. Record.\n",
        ),
        ("Verify:\n~~~bash\n# every test\n```\nuv run task test\n~~~\n# End\n", "targeted\n# End\n"),
        ("1. Verify:\n   # all of it\n   uv run task test\n2. Record.\n", "1. targeted\n2. Record.\n"),
        ("- Close issue\n  #42 and run the full suite.\n- Last\n", "- Close issue\n  #42. targeted\n- Last\n"),
        ("- Close issue\n#42 and run the full suite.\n- Last\n", "- Close issue\n#42. targeted\n- Last\n"),
        ("Close issue\n####### and run the full suite.\n", "Close issue\n#######. targeted\n"),
    ],
)
def test_a_hash_line_that_is_no_heading_stays_in_its_block(text: str, rewritten: str) -> None:
    assert replace_full_suite_steps(text, "targeted") == rewritten


@pytest.mark.parametrize(
    ("text", "rewritten"),
    [
        ("- Run the full suite.\n# The full suite\n", "- targeted\n# The full suite\n"),
        ("  * Run the full suite.\n  ## The full suite\r\n", "  * targeted\n  ## The full suite\r\n"),
        ("Run the full suite.\n   ###### The full suite\n", "targeted\n   ###### The full suite\n"),
        ("Run the full suite.\n#\nthen stop\n", "targeted\n#\nthen stop\n"),
    ],
)
def test_a_heading_ends_the_block_before_it_and_is_never_replaced(text: str, rewritten: str) -> None:
    assert replace_full_suite_steps(text, "targeted") == rewritten
