from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from sandbox_executor.cli.commands import intent as intent_command
from sandbox_executor.cli.commands._flow_amend import _changed_user_fields
from sandbox_executor.entrypoint.executor.prompt import ExecutionPromptInputs, build_execution_prompt
from sandbox_executor.entrypoint.planner_helpers import PlanContext, build_template_values
from sandbox_executor.flow.checkpoint_discovery import _checkpoint_names
from sandbox_executor.flow.context import FlowContext, FlowStage, StageStatus
from sandbox_executor.flow.resume_guard import _discard_halt_resume_error
from sandbox_executor.flow.stage_status import _branch_leaf_id, _context_intent_id, _stage_payload_id
from sandbox_executor.flow.stages.intent import run_intent_stage
from sandbox_executor.intent_assumption_rules import default_assumptions_fields
from sandbox_executor.intent_row_names import intent_row_names
from sandbox_executor.ref_names import recorded_intent_id, resolve_root_intent_branch

REPO_ROOT = Path(__file__).resolve().parents[3]
INTENT_INPUT_DOCS = (
    "docs/sandbox/create_intent.md",
    "intents/README.md",
    "docs/intent/intent_markdown_spec.md",
)
AGENT = "claude-agent"
MODEL = "claude-sonnet-5-5"
SEQ = 1794391544


def _normalise_whitespace(text: str) -> str:
    return " ".join(text.split())


def _fenced_blocks(markdown: str) -> list[str]:
    return [match.group(1) for match in re.finditer(r"`{3,}[a-zA-Z]*\n(.*?)\n`{3,}", markdown, re.DOTALL)]


def _plan_context(repo_dir: Path, prefix: str = "I-123-demo") -> PlanContext:
    plan_md_rel = f"plans/{prefix}/P-1-test.md"
    return PlanContext(
        repo_dir=str(repo_dir),
        intent_branch=f"{prefix}/_",
        intent_branch_prefix=prefix,
        plan_id="P-1-test",
        plan_branch=f"{prefix}/P-1-test/_",
        plan_seq=SEQ,
        agent_name=AGENT,
        model_name=MODEL,
        safe_model=MODEL,
        entropy_budget=10.0,
        plan_md_rel=plan_md_rel,
        plan_md_path=str(repo_dir / plan_md_rel),
    )


def _plan_decided_splits_paragraph(architecture_text: str) -> str:
    match = re.search(
        r"^- `holon flow` implements this for plan-decided splits:.*?(?=\n\n|\n- |\Z)",
        architecture_text,
        re.MULTILINE | re.DOTALL,
    )
    assert match is not None
    return _normalise_whitespace(match.group(0))


def _git_flow_section_2_2(git_flow_text: str) -> str:
    match = re.search(r"### 2\.2 Sub-Intent Branch.*?(?=\n### 2\.3 |\Z)", git_flow_text, re.DOTALL)
    assert match is not None
    return _normalise_whitespace(match.group(0))


def test_architecture_doc_matches_git_flow_section_2_2_on_sub_intent_lineage() -> None:
    architecture_text = (REPO_ROOT / "docs/architecture.md").read_text(encoding="utf-8")
    git_flow_text = (REPO_ROOT / "docs/git_flow.md").read_text(encoding="utf-8")

    paragraph = _plan_decided_splits_paragraph(architecture_text)
    for field in ("`parent_intent_id`", "`parent_intent_branch`", "`deciding_branch`", "`parent_plan_id`"):
        assert field in paragraph
    assert "records the plan branch as its `target_branch` and `parent_intent_id`" not in paragraph
    assert "bare ID of the intent that listed it as `parent_intent_id`" in paragraph
    assert "deciding plan branch as `deciding_branch` and `target_branch`" in paragraph

    section_2_2 = _git_flow_section_2_2(git_flow_text)
    assert "`parent_intent_id`: the bare ID of the intent that listed the sub-intent, never the deciding plan." in (
        section_2_2
    )
    assert "`target_branch`: the branch the sub-intent merges into, which is the deciding node's branch" in section_2_2


@pytest.mark.parametrize("rel_path", INTENT_INPUT_DOCS)
def test_intent_input_docs_document_intent_id_and_deprecated_branch_alias(rel_path: str) -> None:
    raw = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
    normalised = _normalise_whitespace(raw)

    assert "`intent_id`" in normalised
    assert "bare ID without `/_`" in normalised
    assert "deprecated" in normalised.lower()
    assert re.search(r"`branch`[^.]*deprecated", normalised, re.IGNORECASE) is not None
    assert re.search(r"when both are given,\s*`intent_id` wins", normalised, re.IGNORECASE) is not None
    assert re.search(r"neither `intent_id` nor its deprecated alias `branch` is given", normalised, re.IGNORECASE)

    for block in _fenced_blocks(raw):
        assert re.search(r'"branch"\s*:', block) is None
        assert re.search(r"(?m)^branch\s*:", block) is None
        assert "**Branch**:" not in block


def test_intent_markdown_spec_rules_do_not_name_only_branch() -> None:
    raw = (REPO_ROOT / "docs/intent/intent_markdown_spec.md").read_text(encoding="utf-8")
    normalised = _normalise_whitespace(raw)
    assert "matches the target `{intent_id}/_` (or its deprecated alias `{branch}/_`)" in normalised
    assert "matching `intent_id` (or its deprecated alias `branch`)" in normalised


@pytest.mark.parametrize(
    ("raw_intent_id", "expected_bare"),
    [
        ("I-1-demo/_", "I-1-demo"),
        ("I-1-root/P-2-CLA-X--1-kid/_", "I-1-root/P-2-CLA-X--1-kid"),
    ],
)
def test_stage_one_dry_run_normalises_ref_shaped_intent_id_in_context_and_payload(
    tmp_path: Path, raw_intent_id: str, expected_bare: str
) -> None:
    context = FlowContext(
        target_worktree=str(tmp_path),
        dry_run=True,
        agent=AGENT,
        model=MODEL,
        intent_data={**default_assumptions_fields(), "intent_id": raw_intent_id, "slug": "demo", "goal": "g"},
    )
    result = run_intent_stage(context)
    assert result.status == StageStatus.SUCCESS, result.error
    assert context.intent_data["intent_id"] == expected_bare
    assert context.intent_data["branch"] == expected_bare
    assert result.payload["intent"]["intent_id"] == expected_bare
    assert result.payload["intent"]["branch"] == expected_bare
    assert context.intent_branch == f"{expected_bare}/_"
    assert not context.intent_branch.endswith("/_/_")


@pytest.mark.parametrize(
    "intent_fields",
    [
        {"slug": "no-id", "goal": "g"},
        {"branch": "I-1-legacy/_", "slug": "legacy", "goal": "g"},
    ],
)
def test_stage_one_dry_run_keeps_intent_id_absent_and_stage_status_falls_back(
    tmp_path: Path, intent_fields: dict[str, str]
) -> None:
    context = FlowContext(
        target_worktree=str(tmp_path),
        dry_run=True,
        agent=AGENT,
        model=MODEL,
        intent_data={**default_assumptions_fields(), **intent_fields},
    )
    result = run_intent_stage(context)
    assert result.status == StageStatus.SUCCESS, result.error
    assert "intent_id" not in context.intent_data
    assert "intent_id" not in result.payload["intent"]
    assert _context_intent_id(context) == _branch_leaf_id(context.intent_branch)


@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [
        ("I-1-demo/_", "I-1-demo"),
        ("I-1-root/P-2-CLA-X--1-kid/_", "I-1-root/P-2-CLA-X--1-kid"),
        ("   ", None),
        ("/_", None),
        (" /_/ ", None),
    ],
)
def test_stage_status_readers_normalise_ref_shaped_and_blank_ids(raw_value: str, expected: str | None) -> None:
    assert _stage_payload_id({"intent_id": raw_value}, "intent_id") == expected
    context = FlowContext(intent_branch="I-9-fallback/_", intent_data={"intent_id": raw_value})
    assert _context_intent_id(context) == (expected or "I-9-fallback")


def test_resume_guard_refuses_legacy_checkpoint_with_ref_shaped_intent_id(tmp_path: Path) -> None:
    checkpoint_path = tmp_path / "checkpoint.json"
    checkpoint_data = {
        "context": {
            "stage_results": {
                "execute": {
                    "status": StageStatus.HALTED_NEEDS_RECUT.value,
                    "payload": {
                        "intent_id": "I-1-demo/_",
                        "plan_id": "P-2-CLA-X",
                        "execution_id": "E-3-CLA-X",
                    },
                }
            }
        }
    }
    checkpoint_path.write_text(json.dumps(checkpoint_data), encoding="utf-8")
    context = FlowContext(
        target_worktree=str(tmp_path),
        intent_branch="I-1-demo/_",
        plan_branch="I-1-demo/P-2-CLA-X/_",
        intent_data={"intent_id": "I-1-demo", "branch": "I-1-demo"},
    )
    error = _discard_halt_resume_error(context, FlowStage.EXECUTE, str(checkpoint_path))
    assert error is not None
    assert "E-3-CLA-X" in error


def test_executor_prompt_receives_bare_id_from_intent_row_names(tmp_path: Path) -> None:
    template_path = tmp_path / "holon-config" / "prompts" / "executor.template.md"
    template_path.parent.mkdir(parents=True)
    template_path.write_text("intent={intent_id}\n{plan_content}\n{intent_json}", encoding="utf-8")

    row = {**intent_row_names("I-1-demo/_"), "goal": "g"}
    prompt = build_execution_prompt(
        str(tmp_path),
        "I-1-demo/P-2-CLA-X/_",
        ExecutionPromptInputs({"plan_id": "P-2-CLA-X"}, "# Plan", row),
        "E-3-CLA-X",
    )
    assert "intent=I-1-demo\n" in prompt
    assert "intent=I-1-demo/_" not in prompt


def test_amendment_comparison_sees_no_difference_between_bare_checkpoint_and_ref_shaped_input() -> None:
    file_payload = {"intent_id": "I-1-demo/_", "slug": "demo", "goal": "g"}
    checkpoint_intent = {"intent_id": "I-1-demo", "branch": "I-1-demo", "slug": "demo", "goal": "g"}
    assert _changed_user_fields(file_payload, checkpoint_intent) == []


@pytest.mark.parametrize("blank_intent_id", ["   ", "/_", " /_/ "])
@pytest.mark.parametrize("alias", ["I-1-alias", "I-1-alias/_"])
def test_blank_or_leaf_only_intent_id_falls_through_to_branch_alias_everywhere(
    tmp_path: Path, blank_intent_id: str, alias: str
) -> None:
    raw_input = {"intent_id": blank_intent_id, "branch": alias}
    assert recorded_intent_id(raw_input) == "I-1-alias"
    assert intent_command._flow_slug(raw_input) == "alias"
    assert _checkpoint_names(raw_input) == ("alias", "alias")
    assert build_template_values(_plan_context(tmp_path), "1.0", raw_input)["intent_id"] == "I-1-alias"

    creator_data = dict(raw_input)
    assert resolve_root_intent_branch(creator_data, "other", SEQ, AGENT, MODEL) == "I-1-alias"
    assert creator_data["intent_id"] == "I-1-alias"

    context = FlowContext(
        target_worktree=str(tmp_path),
        dry_run=True,
        agent=AGENT,
        model=MODEL,
        intent_data={**default_assumptions_fields(), **raw_input, "slug": "other", "goal": "g"},
    )
    result = run_intent_stage(context)
    assert result.status == StageStatus.SUCCESS, result.error
    assert context.intent_data["intent_id"] == "I-1-alias"
    assert context.intent_data["branch"] == "I-1-alias"
    assert result.payload["intent"]["intent_id"] == "I-1-alias"
    assert context.intent_branch == "I-1-alias/_"


@pytest.mark.parametrize("blank_intent_id", ["   ", "/_"])
@pytest.mark.parametrize("blank_branch", ["   ", "/_"])
def test_double_blank_intent_id_and_branch_mint_from_slug_and_never_leak_blanks(
    tmp_path: Path, blank_intent_id: str, blank_branch: str
) -> None:
    context = FlowContext(
        target_worktree=str(tmp_path),
        dry_run=True,
        agent=AGENT,
        model=MODEL,
        intent_data={
            **default_assumptions_fields(),
            "intent_id": blank_intent_id,
            "branch": blank_branch,
            "slug": "fresh-slug",
            "goal": "g",
        },
    )
    result = run_intent_stage(context)
    assert result.status == StageStatus.SUCCESS, result.error
    minted = context.intent_data["intent_id"]
    assert re.fullmatch(r"I-\d+-fresh-slug", minted) is not None
    assert context.intent_data["branch"] == minted
    assert result.payload["intent"]["intent_id"] == minted
    assert context.intent_branch == f"{minted}/_"

    plan_ctx = _plan_context(tmp_path, prefix="I-123-demo")
    values = build_template_values(plan_ctx, "1.0", {"intent_id": blank_intent_id, "branch": blank_branch})
    assert values["intent_id"] == "I-123-demo"
