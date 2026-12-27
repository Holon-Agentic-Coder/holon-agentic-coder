from __future__ import annotations

import json
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.checkpoint import load_checkpoint
from sandbox_executor.flow.child_progress import MERGED
from sandbox_executor.flow.review import acceptance_check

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
ISSUE = "## Acceptance\n" + "".join(f"- [ ] {text}\n" for text in CRITERIA)
VIEW_ANSWER = "print(json.dumps([check]"
BRANCH_OF_THE_VIEW = """shown = subprocess.run(["git", "branch", "--show-current"], capture_output=True, text=True)
branch = shown.stdout.strip()
view["body"], view["baseRefName"] = {issue!r}, "main" if branch == {root!r} else {plan!r}
"""


@pytest.fixture(autouse=True)
def _split_plan_and_linked_issue(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = BRANCH_OF_THE_VIEW.format(issue=ISSUE, root=in_place._EXECUTION_BRANCH, plan=in_place._PLAN_BRANCH)
    source = split_cli.GH_SOURCE.replace(VIEW_ANSWER, answers.replace("{", "{{").replace("}", "}}") + VIEW_ANSWER)
    monkeypatch.setattr(split_cli, "GH_SOURCE", source)
    commit_all = in_place._commit_all

    def commit_with_the_recorded_parts(host: Any, message: str) -> None:
        ledger = host / in_place._LEDGER_DIR / "plans.jsonl"
        rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
        ledger.write_text("".join(json.dumps({**row, **DECOMPOSED}) + "\n" for row in rows), encoding="utf-8")
        commit_all(host, message)

    monkeypatch.setattr(in_place, "_commit_all", commit_with_the_recorded_parts)


@pytest.mark.parametrize("amend", [False, True], ids=["resumed", "resumed-with-an-amended-intent"])
def test_only_the_combined_pull_request_is_asked_the_criteria_of_the_card(
    split: InPlaceRepos, agents: RoleAgents, monkeypatch: pytest.MonkeyPatch, caplog: Any, amend: bool
) -> None:
    asked: list[tuple[str, list[str], str]] = []

    def judge(context: FlowContext, target: Any, criteria: list[str], base: str) -> dict[str, Any]:
        asked.append((str(context.intent_data["slug"]), list(criteria), base))
        met = [{"criterion": c, "verdict": "met", "reason": "shown", "evidence": ["src/app.py"]} for c in criteria]
        return {"status": "ok", "head_sha": target.head_sha, "verdicts": met}

    monkeypatch.setattr(acceptance_check, "dispatch_acceptance_check", judge)
    checkpoint = split_cli._shape(split, split_cli.SHAPES["child-halted-in-stage-3"])
    saved = json.loads(checkpoint.read_text(encoding="utf-8"))
    saved["context"]["intent_data"].update(work_item=42, acceptance_criteria=CRITERIA)
    checkpoint.write_text(json.dumps(saved), encoding="utf-8")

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
