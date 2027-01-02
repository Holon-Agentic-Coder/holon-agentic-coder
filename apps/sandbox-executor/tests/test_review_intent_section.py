from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint import review_loop_resolver
from sandbox_executor.entrypoint.review_loop_prompt import _build_resolver_prompt
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.child_progress import _PARENT_AMENDMENT_KEY, PENDING
from sandbox_executor.flow.review.adjudication_turn import _begin_pass
from sandbox_executor.flow.review.delta_review import current_decision, decide_review_mode, delta_state_of, set_current
from sandbox_executor.flow.review.delta_review_request import build_delta_request
from sandbox_executor.flow.stages.children_lineage import _build_child_intent
from sandbox_executor.review_ensemble_prompt import build_reviewer_prompt
from sandbox_executor.review_ensemble_support import build_review_request
from sandbox_executor.review_intent_section import (
    INTENT_SECTION_HEADING,
    INTENT_TEXT_REVISION_PREFIX,
    INTENT_UNAVAILABLE,
    intent_section_at_head,
    intent_section_of,
    intent_section_revision,
    place_intent_section,
    render_intent_section,
)
from sandbox_executor.review_report import FindingRow
from sandbox_executor.review_target import ReviewTarget

from tests.flow.helpers import _git
from tests.flow.review.test_adjudication_turn import _turn_fixture
from tests.test_resolver_prompt_delivery import recorder, stubbed_credentials
from tests.test_review_ensemble import TEMPLATE_PATH

__all__ = ["recorder", "stubbed_credentials"]

INTENT = "I-1700000001-amend-flow"
HEAD_BRANCH = f"{INTENT}/P-1700000002-CLA-CO5.5/E-1700000003-CLA-CO5.5/_"
CHILD = f"{INTENT}/P-1700000002-CLA-CO5.5/E-1700000003-CLA-CO5.5/I-1700000004-child"
CHILD_HEAD = f"{CHILD}/P-1700000005-CLA-CO5.5/E-1700000006-CLA-CO5.5/_"
LEDGER = "holon-knowledge/ledger/intents.jsonl"
APP = "src/app.py"

FIRST = {
    "goal": "Ship the first goal.",
    "acceptance_criteria": ["The first criterion holds."],
    "constraints": ["Keep the first constraint."],
    "out_of_scope": ["The first excluded area."],
}
AMENDED = {
    "goal": "Ship the amended goal.",
    "acceptance_criteria": ["The amended criterion holds.", "A second amended criterion holds."],
    "constraints": ["Keep the amended constraint."],
    "out_of_scope": ["The amended excluded area."],
}
AMENDED_TEXTS = (
    "Ship the amended goal.",
    "- The amended criterion holds.",
    "- A second amended criterion holds.",
    "- Keep the amended constraint.",
    "- The amended excluded area.",
)
SECOND = {**AMENDED, "goal": "Ship the goal of the second amendment.", "out_of_scope": ["The second excluded area."]}
SECOND_TEXTS = (
    "Ship the goal of the second amendment.",
    "- The second excluded area.",
    "- Keep the amended constraint.",
)
SECOND_DROPPED = ("Ship the amended goal.", "The amended excluded area.")
FIRST_TEXTS = ("Ship the first goal.", "The first criterion holds.", "first constraint", "first excluded area")
FINDING = FindingRow("R1-F1", "important", APP, 1, (1,), "Line 1 is wrong.", "Fix line 1.")
RESOLVER_TURN = (1, [FINDING], "/tmp/dispositions.json")


def _holds_only(text: str, shown: tuple[str, ...], dropped: tuple[str, ...]) -> None:
    assert text.count(INTENT_SECTION_HEADING) == 1
    assert all(part in text for part in shown)
    assert not any(part in text for part in dropped)


def test_the_section_lists_the_four_fields_under_one_heading() -> None:
    section = render_intent_section(AMENDED)

    assert section.startswith(INTENT_SECTION_HEADING)
    _holds_only(section, AMENDED_TEXTS, FIRST_TEXTS)
    titles = ("**Goal**", "**Acceptance criteria**", "**Constraints**", "**Out of scope**")
    assert [section.index(title) for title in titles] == sorted(section.index(title) for title in titles)


@pytest.mark.parametrize(
    ("intent", "shown", "left_out"),
    [
        ({"goal": "Only a goal."}, ("**Goal**", "Only a goal."), ("**Acceptance", "**Constraints", "**Out of")),
        ({"goal": " ", "constraints": ["", "Kept."]}, ("**Constraints**", "- Kept."), ("**Goal**", "- \n")),
        ({"out_of_scope": ("Left alone.",), "constraints": None}, ("**Out of scope**",), ("**Constraints**",)),
    ],
)
def test_an_empty_field_is_left_out(intent: dict[str, Any], shown: tuple[str, ...], left_out: tuple[str, ...]) -> None:
    section = render_intent_section(intent)

    _holds_only(section, shown, left_out)


@pytest.mark.parametrize("intent", [None, {}, {"description": "No listed field."}, {"goal": "", "constraints": []}])
def test_an_intent_with_none_of_the_four_fields_renders_no_section(intent: dict[str, Any] | None) -> None:
    assert render_intent_section(intent) == ""
    assert place_intent_section("  Body \n\n", render_intent_section(intent)) == "  Body \n\n"


def test_placing_twice_gives_one_section_and_the_section_reads_back() -> None:
    section = render_intent_section(AMENDED)

    once = place_intent_section("Body before.", section)
    twice = place_intent_section(once, section)

    assert twice == once and once.startswith("Body before.")
    assert intent_section_of(once) == section
    assert intent_section_of("Body before.") == ""


def test_a_second_amendment_replaces_the_text_of_the_first() -> None:
    first = place_intent_section("Lead.\n\nTail.", render_intent_section(FIRST))
    middle = first.replace("Tail.", "") + "\n\nTail."

    replaced = place_intent_section(middle, render_intent_section(AMENDED))

    _holds_only(replaced, (*AMENDED_TEXTS, "Lead.", "Tail."), FIRST_TEXTS)


def test_a_field_that_holds_the_markers_of_the_section_cannot_split_it() -> None:
    hostile = {"goal": f"Stop here {intent_section_of(render_intent_section(FIRST))} and go on."}

    placed = place_intent_section("Body", render_intent_section(hostile))

    assert placed.count(INTENT_SECTION_HEADING) == 1
    assert place_intent_section(placed, "") == "Body"


def _commit(repo: Path, files: dict[str, str], message: str = "change") -> str:
    for rel, content in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _row(branch: str, fields: dict[str, Any], **more: Any) -> dict[str, Any]:
    return {"branch": branch, "created_at": "2026-12-23T00:00:00Z", **fields, **more}


@pytest.fixture
def repo(tmp_path: Path, hermetic_git_config: str) -> Path:
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    _commit(work, {APP: "".join(f"line {n}\n" for n in range(10))}, "base")
    return work


def _commit_ledger(repo: Path, *rows: dict[str, Any]) -> str:
    ledger = "".join(json.dumps(row) + "\n" for row in rows)
    return _commit(repo, {LEDGER: ledger}, "intent rows")


OLD_BODY = place_intent_section("The body of the open pull request.", render_intent_section(FIRST))
GIVEN_BODY = place_intent_section("The body the pass was given.", render_intent_section(AMENDED))
TEMPLATE = TEMPLATE_PATH.read_text(encoding="utf-8")


def test_the_full_request_holds_one_section_when_the_pull_request_body_holds_the_old_text(repo: Path) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    head = _commit(repo, {APP: "changed\n"})
    target = ReviewTarget(raw="main", head_branch="main", head_sha=head, body=OLD_BODY)

    request = build_review_request(target, base, 1, "Title", GIVEN_BODY, str(repo))

    _holds_only(request.pr_body, (*AMENDED_TEXTS, "The body of the open pull request."), FIRST_TEXTS)
    _holds_only(build_reviewer_prompt(TEMPLATE, request, "R/report.md"), AMENDED_TEXTS, FIRST_TEXTS)


def test_the_delta_request_holds_one_section_when_the_pull_request_body_holds_the_old_text(repo: Path) -> None:
    context = FlowContext(repo_dir=str(repo))
    reviewed = _git(repo, "rev-parse", "HEAD")
    delta_state_of(context).update(
        last_reviewed_head=reviewed, anchor_head=reviewed, scoped_chain=0, last_critical=False
    )
    head = _commit(repo, {APP: (repo / APP).read_text(encoding="utf-8").replace("line 3\n", "line 3 fixed\n")}, "fix")
    decision = decide_review_mode(context, str(repo), head, env={})
    assert decision.scoped, decision
    set_current(context, decision)
    target = ReviewTarget(raw="main", head_branch="main", head_sha=head, body=OLD_BODY)

    request = build_delta_request(context, target, current_decision(context), 2, ("Title", GIVEN_BODY))

    _holds_only(request.pr_body, (*AMENDED_TEXTS, "The body of the open pull request."), FIRST_TEXTS)
    _holds_only(build_reviewer_prompt(TEMPLATE, request, "R/report.md"), (*AMENDED_TEXTS, "+line 3 fixed"), FIRST_TEXTS)


def test_a_request_for_an_intent_with_no_listed_field_keeps_the_body_as_it_was(repo: Path) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    head = _commit(repo, {APP: "changed\n"})
    target = ReviewTarget(raw="main", head_branch="main", head_sha=head)

    stale_target = ReviewTarget(raw="main", head_branch="main", head_sha=head, body=OLD_BODY)

    plain = build_review_request(target, base, 1, "Title", "PR body", str(repo))
    stale = build_review_request(stale_target, base, 1, "Title", "PR body", str(repo))

    assert plain.pr_body.startswith("PR body") and INTENT_SECTION_HEADING not in plain.pr_body
    assert INTENT_SECTION_HEADING not in stale.pr_body and "first goal" not in stale.pr_body


def test_every_pass_begins_with_the_effective_intent_once_in_its_body(tmp_path: Path) -> None:
    _work, rt, state = _turn_fixture(tmp_path)
    rt.pr_text = ("Title", OLD_BODY)
    rt.context.intent_data.update(AMENDED)

    _size, first_pass = _begin_pass(rt, state)
    _size, second_pass = _begin_pass(rt, state)
    rt.context.intent_data.update(SECOND)
    _size, amended_again = _begin_pass(rt, state)

    assert first_pass[0] == "Title" and second_pass == first_pass
    _holds_only(first_pass[1], (*AMENDED_TEXTS, "The body of the open pull request."), FIRST_TEXTS)
    _holds_only(amended_again[1], SECOND_TEXTS, (*FIRST_TEXTS, *SECOND_DROPPED))


def test_a_pass_of_an_intent_with_no_listed_field_adds_no_section(tmp_path: Path) -> None:
    _work, rt, state = _turn_fixture(tmp_path)

    _size, pr_text = _begin_pass(rt, state)

    assert INTENT_SECTION_HEADING not in pr_text[1]


def test_the_resolver_prompt_of_a_real_repository_holds_the_amended_intent_once(repo: Path) -> None:
    other = _row("I-1700000009-other-flow", {"goal": "The goal of another flow.", "out_of_scope": ["Other area."]})
    created = _row(INTENT, FIRST)
    amended = _row(INTENT, AMENDED, status="amended", amended_at="2026-12-24T00:00:00Z")
    _commit_ledger(repo, created, amended, other)

    prompt = _build_resolver_prompt(str(repo), HEAD_BRANCH, *RESOLVER_TURN)

    _holds_only(prompt, (*AMENDED_TEXTS, '"id": "R1-F1"'), (*FIRST_TEXTS, "another flow", "Other area."))
    assert INTENT_UNAVAILABLE not in prompt
    assert prompt.index('"id": "R1-F1"') < prompt.index(INTENT_SECTION_HEADING) and prompt.endswith("\n")


def test_the_resolver_prompt_after_a_second_amendment_holds_the_second_text_only(repo: Path) -> None:
    rows = [_row(INTENT, FIRST), _row(INTENT, AMENDED, status="amended"), _row(INTENT, SECOND, status="amended")]
    _commit_ledger(repo, *rows)

    prompt = _build_resolver_prompt(str(repo), HEAD_BRANCH, *RESOLVER_TURN)

    _holds_only(prompt, SECOND_TEXTS, (*FIRST_TEXTS, *SECOND_DROPPED))


def test_the_resolver_agent_executable_receives_the_amended_intent_once(repo: Path, recorder: Any) -> None:
    rows = [_row(INTENT, FIRST), _row(INTENT, AMENDED, status="amended"), _row(INTENT, SECOND, status="amended")]
    _commit_ledger(repo, *rows)
    # why: the recording executable reads the prompt from its file or stdin, the route of a prompt over the argv limit
    finding = replace(FINDING, recommendation="Fix line 1. " * 12_000)
    dispositions_path = str(recorder.directory / "dispositions.json")
    prompt = _build_resolver_prompt(str(repo), HEAD_BRANCH, 1, [finding], dispositions_path)

    review_loop_resolver._run_resolver_agent(str(repo), "claude", "model", prompt, dispositions_path)

    (received,) = recorder.received_prompts()
    _holds_only(received, (*SECOND_TEXTS, finding.recommendation), (*FIRST_TEXTS, *SECOND_DROPPED))


def test_the_resolver_of_a_sub_intent_reads_the_row_of_the_sub_intent(repo: Path) -> None:
    child = _row(CHILD, {"goal": "Ship the part of the child.", "constraints": ["Keep the amended constraint."]})
    parent = _row(INTENT, AMENDED, status="amended")
    _commit_ledger(repo, _row(INTENT, FIRST), child, parent)

    of_child = _build_resolver_prompt(str(repo), CHILD_HEAD, *RESOLVER_TURN)
    of_parent = _build_resolver_prompt(str(repo), HEAD_BRANCH, *RESOLVER_TURN)

    _holds_only(of_child, ("Ship the part of the child.", "- Keep the amended constraint."), SECOND_DROPPED)
    _holds_only(of_parent, AMENDED_TEXTS, ("Ship the part of the child.",))


@pytest.mark.parametrize(
    "ledger",
    [
        None,
        "",
        "{not json\n",
        json.dumps(_row("I-1700000009-other-flow", {"goal": "The goal of another flow."})) + "\n",
    ],
)
def test_the_resolver_prompt_says_so_when_the_own_intent_row_cannot_be_read(repo: Path, ledger: str | None) -> None:
    if ledger is not None:
        _commit(repo, {LEDGER: ledger}, "ledger")

    prompt = _build_resolver_prompt(str(repo), HEAD_BRANCH, *RESOLVER_TURN)

    assert prompt.count(INTENT_SECTION_HEADING) == 1 and prompt.count(INTENT_UNAVAILABLE) == 1
    assert "another flow" not in prompt and '"id": "R1-F1"' in prompt


def test_a_row_with_none_of_the_four_fields_and_a_missing_directory_add_no_section(repo: Path) -> None:
    _commit_ledger(repo, _row(INTENT, {"description": "No listed field."}))

    assert intent_section_at_head(str(repo), HEAD_BRANCH) == ""
    assert intent_section_at_head(str(repo / "missing"), HEAD_BRANCH) == ""
    assert INTENT_SECTION_HEADING not in _build_resolver_prompt(str(repo), HEAD_BRANCH, *RESOLVER_TURN)
    assert INTENT_SECTION_HEADING not in _build_resolver_prompt("/workspace", HEAD_BRANCH, *RESOLVER_TURN)


def test_intent_section_revision_is_deterministic_across_prompt_and_section() -> None:
    section = render_intent_section(AMENDED)
    prompt = place_intent_section("Some PR body.", section)

    assert intent_section_revision(section).startswith(INTENT_TEXT_REVISION_PREFIX)
    assert intent_section_revision(prompt) == intent_section_revision(section)
    assert intent_section_revision("") != intent_section_revision(section)
    assert intent_section_revision("").startswith(INTENT_TEXT_REVISION_PREFIX)


def _assert_constraint_only_under_constraints(prompt: str, constraint: str, *, absent: tuple[str, ...] = ()) -> None:
    section = intent_section_of(prompt)
    assert section.count(constraint) == 1
    goal_part, _, rest = section.partition("**Constraints**")
    assert constraint not in goal_part
    assert f"- {constraint}" in rest
    assert not any(old in section for old in absent)


def test_sub_intent_and_grandchild_prompts_hold_each_amended_constraint_once(repo: Path, recorder: Any) -> None:
    plan_branch = f"{INTENT}/P-1700000002-CLA-CO5.5/_"
    child_branch = f"{INTENT}/P-1700000002-CLA-CO5.5/P-1700000004-CLA-CO5.5/_"
    grandchild_branch = f"{child_branch[:-2]}/P-1700000007-CLA-CO5.5/_"
    child_exec = f"{child_branch[:-2]}/E-1700000006-CLA-CO5.5/_"
    grandchild_exec = f"{grandchild_branch[:-2]}/E-1700000008-CLA-CO5.5/_"

    first_amend = {
        "goal": "First amended parent goal.",
        "constraints": ["First amended constraint."],
        "acceptance_criteria": ["First amended criterion."],
    }
    second_amend = {
        "goal": "Second amended parent goal.",
        "constraints": ["Second amended constraint."],
        "acceptance_criteria": ["Second amended criterion."],
    }

    def build_pair(amend: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        root_ctx = FlowContext(intent_data={"branch": INTENT, "constraints": list(amend["constraints"])})
        child_payload = {
            "plan_branch": plan_branch,
            "sub_intents": [{"slug": "child", "goal": "Build the child."}],
            _PARENT_AMENDMENT_KEY: amend,
        }
        child_entry = {"index": 1, "slug": "child", "intent_branch": child_branch, "status": PENDING}
        child_data = _build_child_intent(root_ctx, child_payload, child_entry)
        child_ctx = FlowContext(intent_data=child_data)
        grand_payload = {
            "plan_branch": child_branch,
            "sub_intents": [{"slug": "grand", "goal": "Build the grandchild."}],
        }
        grand_entry = {"index": 1, "slug": "grand", "intent_branch": grandchild_branch, "status": PENDING}
        grand_data = _build_child_intent(child_ctx, grand_payload, grand_entry)
        return child_data, grand_data

    base = _git(repo, "rev-parse", "HEAD")
    head = _commit(repo, {APP: "updated\n"}, "work")
    target = ReviewTarget(raw="main", head_branch="main", head_sha=head)
    # why: the recording executable reads the prompt from its file or stdin, the route of a prompt over the argv limit
    large_finding = replace(FINDING, recommendation="Fix line 1. " * 12_000)

    child_first, grand_first = build_pair(first_amend)
    _commit_ledger(
        repo,
        _row(INTENT, first_amend, status="amended"),
        _row(child_first["branch"], child_first),
        _row(grand_first["branch"], grand_first),
    )

    for data, exec_branch in ((child_first, child_exec), (grand_first, grandchild_exec)):
        req = build_review_request(
            target, base, 1, "Title", place_intent_section("Body", render_intent_section(data, str(repo))), str(repo)
        )
        reviewer_prompt = build_reviewer_prompt(TEMPLATE, req, "R/report.md")
        dispositions = str(recorder.directory / "dispositions.json")
        resolver_prompt = _build_resolver_prompt(str(repo), exec_branch, 1, [large_finding], dispositions)
        review_loop_resolver._run_resolver_agent(str(repo), "claude", "model", resolver_prompt, dispositions)
        received = recorder.received_prompts()[-1]
        for prompt in (reviewer_prompt, received):
            _assert_constraint_only_under_constraints(prompt, "First amended constraint.")
            assert "First amended parent goal." in prompt
            assert "First amended criterion." in prompt

    child_second, grand_second = build_pair(second_amend)
    _commit_ledger(
        repo,
        _row(INTENT, first_amend, status="amended"),
        _row(child_first["branch"], child_first),
        _row(grand_first["branch"], grand_first),
        _row(INTENT, second_amend, status="amended"),
        _row(child_second["branch"], child_second, status="amended"),
        _row(grand_second["branch"], grand_second, status="amended"),
    )

    for data, exec_branch in ((child_second, child_exec), (grand_second, grandchild_exec)):
        req = build_review_request(
            target, base, 2, "Title", place_intent_section("Body", render_intent_section(data, str(repo))), str(repo)
        )
        reviewer_prompt = build_reviewer_prompt(TEMPLATE, req, "R/report.md")
        dispositions = str(recorder.directory / "dispositions.json")
        resolver_prompt = _build_resolver_prompt(str(repo), exec_branch, 2, [large_finding], dispositions)
        review_loop_resolver._run_resolver_agent(str(repo), "claude", "model", resolver_prompt, dispositions)
        received = recorder.received_prompts()[-1]
        for prompt in (reviewer_prompt, received):
            _assert_constraint_only_under_constraints(
                prompt, "Second amended constraint.", absent=("First amended constraint.",)
            )
            assert "Second amended parent goal." in prompt
            assert "Second amended criterion." in prompt
