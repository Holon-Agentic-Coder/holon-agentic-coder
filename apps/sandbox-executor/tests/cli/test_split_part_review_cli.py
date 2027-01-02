from __future__ import annotations

import json
from collections import namedtuple
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.checkpoint import load_checkpoint
from sandbox_executor.flow.child_progress import MERGED
from sandbox_executor.flow.review import acceptance_check
from sandbox_executor.review_intent_section import intent_section_of

from tests.cli import test_flow_amend_in_place as in_place
from tests.cli import test_flow_amend_split_cli as split_cli
from tests.cli.test_flow_amend_in_place import InPlaceRepos, repos
from tests.cli.test_flow_amend_split_cli import RoleAgents, agents, gh_write_guard
from tests.flow.test_amended_split_resume import split
from tests.process_helpers import checked_git
from tests.test_resolver_prompt_delivery import stubbed_credentials

__all__ = ["agents", "gh_write_guard", "repos", "split", "stubbed_credentials"]

SLUGS = ("merged-child", "halted-child", "pending-child")
PARTS = [{"slug": slug, "description": f"Deliver the {slug} work", "goal": f"Deliver the {slug}"} for slug in SLUGS]
DECOMPOSED = {"decomposition_decision": "decomposed", "entropy": 18.0, "entropy_budget": 15.0, "sub_intents": PARTS}
CRITERIA = in_place._AMENDED_CRITERIA
NEEDS_EVERY_PART = "The greeting is shown once every part is merged"
OWNERS = {"halted-child": [CRITERIA[0]], "pending-child": [CRITERIA[1]]}
Planned = namedtuple("Planned", "parts card")
WITHOUT_OWNERS = Planned(PARTS, CRITERIA)
WITH_OWNERS = Planned(
    [{**part, "delivers": OWNERS[part["slug"]]} if part["slug"] in OWNERS else part for part in PARTS],
    [*CRITERIA, NEEDS_EVERY_PART],
)
ISSUE_COMMANDS, CARD_READ = ("gh issue", "gh api"), "gh issue view 42 --json"
OWNED_TITLE, OTHER_PARTS_TITLE = "**Criteria of your part alone**", "**Other parts**"
DECIDED_HERE = "they are judged on this pull request, where the acceptance check with the present card"
PARENT_JUDGES = "judged on the pull request of the parent"
VIEW_ANSWER = "print(json.dumps([check]"
BRANCH_OF_THE_VIEW = """shown = subprocess.run(["git", "branch", "--show-current"], capture_output=True, text=True)
branch = shown.stdout.strip()
view["body"], view["baseRefName"] = {issue!r}, "main" if branch == {root!r} else {plan!r}
"""


@pytest.fixture(autouse=True)
def _split_plan_and_linked_issue(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    planned: Planned = getattr(request, "param", WITHOUT_OWNERS)
    issue = "## Acceptance\n" + "".join(f"- [ ] {text}\n" for text in planned.card)
    answers = BRANCH_OF_THE_VIEW.format(issue=issue, root=in_place._EXECUTION_BRANCH, plan=in_place._PLAN_BRANCH)
    source = split_cli.GH_SOURCE.replace(VIEW_ANSWER, answers.replace("{", "{{").replace("}", "}}") + VIEW_ANSWER)
    monkeypatch.setattr(split_cli, "GH_SOURCE", source)
    commit_all = in_place._commit_all

    def commit_with_the_recorded_parts(host: Any, message: str) -> None:
        ledger = host / in_place._LEDGER_DIR / "plans.jsonl"
        rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
        decided = {**DECOMPOSED, "sub_intents": planned.parts}
        ledger.write_text("".join(json.dumps({**row, **decided}) + "\n" for row in rows), encoding="utf-8")
        commit_all(host, message)

    monkeypatch.setattr(in_place, "_commit_all", commit_with_the_recorded_parts)


def _asked_of_a_judge_that_finds_everything_met(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[str], str]]:
    asked: list[tuple[str, list[str], str]] = []

    def judge(context: FlowContext, target: Any, criteria: list[str], base: str) -> dict[str, Any]:
        asked.append((str(context.intent_data["slug"]), list(criteria), base))
        met = [{"criterion": c, "verdict": "met", "reason": "shown", "evidence": ["src/app.py"]} for c in criteria]
        return {"status": "ok", "head_sha": target.head_sha, "verdicts": met}

    monkeypatch.setattr(acceptance_check, "dispatch_acceptance_check", judge)
    return asked


def _halted_split_linked_to_the_issue(split: InPlaceRepos, criteria: list[str]) -> Path:
    checkpoint = split_cli._shape(split, split_cli.SHAPES["child-halted-in-stage-3"])
    saved = json.loads(checkpoint.read_text(encoding="utf-8"))
    saved["context"]["intent_data"].update(work_item=42, acceptance_criteria=criteria)
    checkpoint.write_text(json.dumps(saved), encoding="utf-8")
    return checkpoint


@pytest.mark.parametrize("amend", [False, True], ids=["resumed", "resumed-with-an-amended-intent"])
def test_only_the_combined_pull_request_is_asked_the_criteria_of_the_card(
    split: InPlaceRepos, agents: RoleAgents, monkeypatch: pytest.MonkeyPatch, caplog: Any, amend: bool
) -> None:
    asked = _asked_of_a_judge_that_finds_everything_met(monkeypatch)
    checkpoint = _halted_split_linked_to_the_issue(split, CRITERIA)

    command = ("--checkpoint", str(checkpoint), "--from-stage", "execute")
    assert split_cli._flow(split, *command, amend=amend, work_item=42) == 0, caplog.text

    assert asked == [(split_cli.PARENT, CRITERIA, "main")]
    unfinished = [slug for slug, status in zip(SLUGS, split_cli.HALTED, strict=True) if status != MERGED]
    for slug in unfinished:
        assert f"no criterion of the card is asked of part '{slug}'" in caplog.text
    parts_named = [prompt.partition("**Your part**")[2] for prompt in agents.prompts()]
    of_parts, of_the_root = parts_named[: -split_cli.REVIEWERS], parts_named[-split_cli.REVIEWERS :]
    assert len(of_parts) == split_cli.REVIEWERS * len(unfinished) and not any(of_the_root)
    assert all("Work that belongs to another part is not a finding" in text for text in of_parts)
    judged_later = [line for line in load_checkpoint(str(checkpoint)).context.logs if "judged at the root" in line]
    assert judged_later and all(line.startswith("[sub-intent ") for line in judged_later)
    assert checked_git(split.host, "status", "--porcelain", "--untracked-files=no") == ""


@pytest.mark.parametrize(
    "_split_plan_and_linked_issue",
    [WITH_OWNERS],
    indirect=True,
    ids=["two-owning-parts-and-a-criterion-of-no-part"],
)
def test_each_part_is_asked_the_criteria_it_alone_owns_and_the_combined_pull_request_every_criterion(
    split: InPlaceRepos, agents: RoleAgents, monkeypatch: pytest.MonkeyPatch, caplog: Any
) -> None:
    planned = WITH_OWNERS
    asked = _asked_of_a_judge_that_finds_everything_met(monkeypatch)
    checkpoint = _halted_split_linked_to_the_issue(split, planned.card)

    command = ("--checkpoint", str(checkpoint), "--from-stage", "execute")
    assert split_cli._flow(split, *command, amend=False, work_item=42) == 0, caplog.text

    of_parts = [(slug, owned, in_place._PLAN_BRANCH) for slug, owned in OWNERS.items()]
    assert asked == [*of_parts, (split_cli.PARENT, planned.card, "main")]
    logs, prompts = load_checkpoint(str(checkpoint)).context.logs, agents.prompts()
    for place, (slug, owned) in enumerate(OWNERS.items()):
        left_to_the_root = "; ".join(text for text in planned.card if text not in owned)
        named = [line for line in logs if f"not owned by part '{slug}', judged at the root: {left_to_the_root}" in line]
        assert len(named) == 1 and named[0].startswith(f"[sub-intent {slug}] ")
        assert f"every criterion owned by part '{slug}' is met" in caplog.text
        for prompt in prompts[place * split_cli.REVIEWERS : (place + 1) * split_cli.REVIEWERS]:
            section = intent_section_of(prompt)
            own_criteria = section.partition(OWNED_TITLE)[2].partition(OTHER_PARTS_TITLE)[0]
            assert own_criteria.split() == " ".join(f"- {text}" for text in owned).split()
            assert not any(text in section for text in planned.card if text not in owned)
            assert DECIDED_HERE in section
            assert section.count(PARENT_JUDGES) == section.count(
                f"Every other criterion of the parent intent is {PARENT_JUDGES}"
            )
    assert sum("judged at the root" in line for line in logs) == len(OWNERS)
    assert len(prompts) == split_cli.REVIEWERS * (len(OWNERS) + 1)
    assert not any("**Your part**" in prompt for prompt in prompts[-split_cli.REVIEWERS :])
    reviews = agents.log.split(split_cli.MERGE)
    issue_commands = [[line for line in review.splitlines() if line.startswith(ISSUE_COMMANDS)] for review in reviews]
    # why: only the combined pull request compares the card with the intent before its first review
    assert issue_commands == [*([CARD_READ] for _part in OWNERS), [CARD_READ, CARD_READ]]
    assert checked_git(split.host, "status", "--porcelain", "--untracked-files=no") == ""
