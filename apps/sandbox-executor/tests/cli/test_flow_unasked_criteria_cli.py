from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.checkpoint import load_checkpoint
from sandbox_executor.flow.review import acceptance_check, acceptance_resume

from tests.cli import test_flow_amend_in_place as in_place
from tests.cli import test_flow_amend_split_cli as split_cli
from tests.cli.test_flow_amend_in_place import InPlaceRepos, repos
from tests.cli.test_flow_amend_split_cli import RoleAgents, agents, gh_write_guard
from tests.flow.test_amended_split_resume import split
from tests.test_resolver_prompt_delivery import stubbed_credentials

__all__ = ["agents", "gh_write_guard", "repos", "split", "stubbed_credentials"]

WORK_ITEM = 42
ASKED = ["The handler returns the greeting", "The greeting names the caller"]
LISTED_WITHOUT_ITS_NOTE = "The greeting is logged once"
UNMATCHED = f"{LISTED_WITHOUT_ITS_NOTE} (see the logging guide)"
INTENT_CRITERIA = [*ASKED, LISTED_WITHOUT_ITS_NOTE]
ISSUE = "## Acceptance\n" + "".join(f"- [ ] {text}\n" for text in (*ASKED, UNMATCHED))
EARLY_LINE = "[Review Loop] Acceptance criteria: 1 unticked criteria of linked issue #42"
HELD_AT_THE_GATE = "the terminal gate will hold the pull request for them"
ISSUE_READ, REVIEWER_RUN = "gh issue view 42", split_cli.RUN
VIEW_ANSWER = "print(json.dumps([check]"
ISSUE_OF_THE_VIEW = """shown = subprocess.run(["git", "branch", "--show-current"], capture_output=True, text=True)
issue, refused = calls.with_name("issue"), calls.with_name("refused-issue-reads")
view["body"] = issue.read_text() if issue.exists() else ""
view["baseRefName"] = "main" if shown.stdout.strip() == {root!r} else {plan!r}
reads_to_refuse = int(refused.read_text()) if refused.exists() else 0
if args[:2] == ["issue", "view"] and reads_to_refuse:
    refused.write_text(str(reads_to_refuse - 1))
    sys.exit("the issue is not readable")
"""


@pytest.fixture(autouse=True)
def _forge_with_a_linked_issue(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = ISSUE_OF_THE_VIEW.format(root=in_place._EXECUTION_BRANCH, plan=in_place._PLAN_BRANCH)
    source = split_cli.GH_SOURCE.replace(VIEW_ANSWER, answers.replace("{", "{{").replace("}", "}}") + VIEW_ANSWER)
    monkeypatch.setattr(split_cli, "GH_SOURCE", source)


@dataclass
class Judge:
    asked: list[tuple[str, list[str]]] = field(default_factory=list)

    def __call__(self, context: FlowContext, target: Any, criteria: list[str], _base: str) -> dict[str, Any]:
        self.asked.append((str(context.intent_data["slug"]), list(criteria)))
        met = [{"criterion": c, "verdict": "met", "reason": "shown", "evidence": ["src/app.py"]} for c in criteria]
        return {"status": "ok", "head_sha": target.head_sha, "verdicts": met}


@pytest.fixture
def judge(monkeypatch: pytest.MonkeyPatch) -> Judge:
    fake = Judge()
    for module in (acceptance_check, acceptance_resume):
        monkeypatch.setattr(module, "dispatch_acceptance_check", fake)
    return fake


def _linked_checkpoint(flow: InPlaceRepos, agents: RoleAgents, shape: str, issue: str = ISSUE) -> Path:
    (agents.records / "issue").write_text(issue, encoding="utf-8")
    checkpoint = split_cli._shape(flow, split_cli.SHAPES[shape])
    saved = json.loads(checkpoint.read_text(encoding="utf-8"))
    saved["context"]["intent_data"].update(work_item=WORK_ITEM, acceptance_criteria=INTENT_CRITERIA)
    checkpoint.write_text(json.dumps(saved), encoding="utf-8")
    return checkpoint


def _review(flow: InPlaceRepos, checkpoint: Path) -> int:
    return split_cli._flow(flow, "--checkpoint", str(checkpoint), "--from-stage", "review", amend=False)


def _flow_log(checkpoint: Path) -> list[str]:
    return list(load_checkpoint(str(checkpoint)).context.logs)


def _lines_holding(lines: list[str], phrase: str) -> list[str]:
    return [line for line in lines if phrase in line]


def test_the_flow_names_the_unmatched_criterion_before_the_first_review(
    split: InPlaceRepos, agents: RoleAgents, judge: Judge, caplog: Any
) -> None:
    checkpoint = _linked_checkpoint(split, agents, "completed-parent-all-merged")

    exit_code = _review(split, checkpoint)

    assert judge.asked == [(split_cli.PARENT, ASKED)], caplog.text
    assert exit_code == 0, caplog.text
    log = _flow_log(checkpoint)
    early = _lines_holding(log, EARLY_LINE)
    assert len(early) == 1 and UNMATCHED in early[0] and HELD_AT_THE_GATE in early[0], log
    review_loop_lines = [index for index, line in enumerate(log) if "[Review Loop]" in line]
    assert review_loop_lines[0] == log.index(early[0])
    assert agents.log.index(ISSUE_READ) < agents.log.index(REVIEWER_RUN)
    (result,) = _lines_holding(log, "every asked criterion is met at")
    assert "Asked 2 of 3 criteria of the linked issue" in result
    assert f"{UNMATCHED} (no criterion of the intent matches it)" in result
