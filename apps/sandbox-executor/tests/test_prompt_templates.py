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
from sandbox_executor.entrypoint.executor.targeted import FULL_VERIFICATION_STEP, TARGETED_VERIFICATION_STEP
from sandbox_executor.entrypoint.planner import render_placeholders
from sandbox_executor.entrypoint.planner_test_mode import apply_planner_test_mode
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
    template = apply_planner_test_mode(template, targeted_tests=False)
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
TARGETED_PLAN = "# Plan\n\n## Touch Set\n\n- `src/pkg/alpha.py`\n\n## Step 1\n\nChange the value.\n"
NO_FULL_SUITE_NOTE = "the full suite is not run here: merge-request ci runs every test before the merge."
TARGETED_COMMAND = "uv run pytest -m 'not integration_test and not stress' tests/test_alpha.py"
PLAN_PASSTHROUGH_COUNTEREXAMPLES = (
    "# Plan\n\n## Touch Set\n\n- `src/pkg/alpha.py`\n\n## Step 1\n\n"
    "Add the flag to src/a.py and then run uv run task test.\n",
    "# Plan\n\n## Touch Set\n\n- `src/pkg/alpha.py`\n\n## Step 1\n\n"
    "Add --full-execute-tests so users can opt into the full test suite.\n",
    "# Plan\n\n## Touch Set\n\n- `src/pkg/alpha.py`\n\n## Step 1\n\n"
    "Make the review stage never run the full suite when the selection is empty.\n",
    "# Plan\n\n## Step 1\n\nRun all tests\n",
)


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


def test_executor_template_uses_verification_placeholder() -> None:
    template = EXECUTOR_TEMPLATE_PATH.read_text(encoding="utf-8")

    assert "{test_verification_step}" in template
    assert "uv run task test" not in template


def test_executor_prompt_with_the_flag_off_is_the_prompt_without_the_field(tmp_path: pathlib.Path) -> None:
    repo_dir = _target_repository(tmp_path, EXECUTOR_TEMPLATE_PATH.read_text(encoding="utf-8"))

    prompt = _executor_prompt(repo_dir, TARGETED_PLAN, targeted_tests=False)

    assert prompt == _executor_prompt(repo_dir, TARGETED_PLAN)
    assert "{test_verification_step}" not in prompt
    assert FULL_VERIFICATION_STEP in prompt
    assert (
        "run the targeted pre-check first and then `uv run task test` once it passes:\n- tests/test_alpha.py" in prompt
    )
    assert NO_FULL_SUITE_NOTE not in prompt.lower()


def test_targeted_executor_prompt_fills_only_the_verification_placeholder(tmp_path: pathlib.Path) -> None:
    template = EXECUTOR_TEMPLATE_PATH.read_text(encoding="utf-8")
    repo_dir = _target_repository(tmp_path, template)

    prompt = _executor_prompt(repo_dir, TARGETED_PLAN, targeted_tests=True)

    full_prompt, _, full_guidance = _executor_prompt(repo_dir, TARGETED_PLAN).partition("\n\nImpacted tests for")
    body, _, guidance = prompt.partition("\n\nTargeted tests for")
    assert full_guidance and guidance
    assert "{test_verification_step}" not in prompt
    assert body == full_prompt.replace(FULL_VERIFICATION_STEP, TARGETED_VERIFICATION_STEP)
    assert body != full_prompt
    assert f"- tests/test_alpha.py\n\nTargeted test command: `{TARGETED_COMMAND}`" in guidance
    assert missing_phrases(prompt, *FOREGROUND_RULE_PHRASES, "uv run pytest <paths>", NO_FULL_SUITE_NOTE) == []


def test_targeted_executor_prompt_says_once_that_full_suite_is_not_run(tmp_path: pathlib.Path) -> None:
    repo_dir = _target_repository(tmp_path, EXECUTOR_TEMPLATE_PATH.read_text(encoding="utf-8"))

    flat = " ".join(_executor_prompt(repo_dir, TARGETED_PLAN, targeted_tests=True).split()).lower()

    assert "uv run task test" not in flat
    assert flat.count("full suite is not run") == 1
    assert flat.count("merge-request ci runs every test") == 1
    assert "uv run task test" not in TARGETED_VERIFICATION_STEP


@pytest.mark.parametrize("plan_content", PLAN_PASSTHROUGH_COUNTEREXAMPLES)
@pytest.mark.parametrize("targeted_tests", [False, True], ids=["full", "targeted"])
@pytest.mark.parametrize("with_template", [True, False], ids=["template", "built-in"])
def test_executor_prompt_passes_plan_content_byte_for_byte_unchanged(
    tmp_path: pathlib.Path, plan_content: str, targeted_tests: bool, with_template: bool
) -> None:
    template = EXECUTOR_TEMPLATE_PATH.read_text(encoding="utf-8") if with_template else ""
    repo_dir = _target_repository(tmp_path, template)

    prompt = _executor_prompt(repo_dir, plan_content, targeted_tests=targeted_tests)

    assert "{test_verification_step}" not in prompt
    assert plan_content in prompt
    if targeted_tests:
        assert prompt.lower().count("full suite is not run") == 1


class _CapturedPrompt(Exception):
    pass


def test_targeted_amended_execution_run_keeps_plan_unchanged_and_keeps_amendment_note(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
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
        "- Run `uv run pytest tests/test_alpha.py`.\n"
        "1. Run the full suite with `uv run task test`. Also check `tests/test_beta.py`.\n"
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
    assert run.plan_content in prompt
    assert TARGETED_VERIFICATION_STEP in prompt
    assert prompt.lower().count("full suite is not run") == 1
    assert "- tests/test_alpha.py" in prompt
    assert "- tests/test_beta.py" in prompt
    assert f"Targeted test command: `{TARGETED_COMMAND} tests/test_beta.py`" in prompt


@pytest.mark.parametrize("with_template", [True, False], ids=["template", "built-in"])
def test_targeted_executor_prompt_without_a_selection_says_no_tests_were_found(
    tmp_path: pathlib.Path, with_template: bool
) -> None:
    repo_dir = _target_repository(tmp_path, EXECUTOR_TEMPLATE_PATH.read_text(encoding="utf-8") if with_template else "")

    prompt = _executor_prompt(repo_dir, "Dummy plan.", targeted_tests=True)

    assert missing_phrases(prompt, "no targeted tests were found for this plan", NO_FULL_SUITE_NOTE) == []
    assert "uv run task test" not in prompt
    assert "Targeted test command" not in prompt
    assert prompt.lower().count("full suite is not run") == 1
