from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.acceptance_contract import ACCEPTANCE_RECORD_KEY, EVALUATED_UNMET_KEY
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.checkpoint import load_checkpoint
from sandbox_executor.flow.review import acceptance_check, acceptance_resume
from sandbox_executor.flow.review.split_acceptance import JUDGED_AT_ROOT_KEY, SPLIT_PART_KEY

from tests.cli import test_flow_amend_in_place as in_place
from tests.cli import test_flow_amend_split_cli as split_cli
from tests.cli import test_split_part_review_cli as recorded_split
from tests.cli.test_flow_amend_in_place import InPlaceRepos, repos
from tests.cli.test_flow_amend_split_cli import RoleAgents, agents, gh_write_guard
from tests.flow import test_amended_split_resume as split_resume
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
NOT_MADE = "[Review Loop] Acceptance criteria: the comparison of the issue criteria with the intent was not made: "
NOT_READ = "linked issue #42 could not be read (gh exit code 1)"
RESULT_COUNT = "Asked 2 of 3 criteria of the linked issue"
PART_LINE = "no criterion of the card is asked of part"
ONLY_OF_THE_ROOT = ("Asked", "not asked", "Acceptance criteria:", HELD_AT_THE_GATE, "was not made")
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
    assert RESULT_COUNT in result
    assert f"{UNMATCHED} (no criterion of the intent matches it)" in result


def _refuse_issue_reads(agents: RoleAgents, count: int) -> None:
    (agents.records / "refused-issue-reads").write_text(str(count), encoding="utf-8")


def test_an_issue_that_is_unreadable_before_the_review_is_logged_and_the_review_goes_on(
    split: InPlaceRepos, agents: RoleAgents, judge: Judge, caplog: Any
) -> None:
    checkpoint = _linked_checkpoint(split, agents, "completed-parent-all-merged")
    _refuse_issue_reads(agents, 1)

    exit_code = _review(split, checkpoint)

    assert exit_code == 0, caplog.text
    log = _flow_log(checkpoint)
    (not_made,) = _lines_holding(log, NOT_MADE)
    assert not_made.endswith(f"{NOT_MADE}{NOT_READ}; the review goes on.")
    assert not _lines_holding(log, EARLY_LINE)
    assert agents.log.index(ISSUE_READ) < agents.log.index(REVIEWER_RUN)
    assert judge.asked == [(split_cli.PARENT, ASKED)]
    (result,) = _lines_holding(log, "every asked criterion is met at")
    assert RESULT_COUNT in result and log.index(not_made) < log.index(result)


def test_an_issue_that_stays_unreadable_still_fails_the_acceptance_check_closed(
    split: InPlaceRepos, agents: RoleAgents, judge: Judge, caplog: Any
) -> None:
    checkpoint = _linked_checkpoint(split, agents, "completed-parent-all-merged")
    _refuse_issue_reads(agents, 99)

    exit_code = _review(split, checkpoint)

    assert exit_code == 1, caplog.text
    log = _flow_log(checkpoint)
    (not_made,) = _lines_holding(log, NOT_MADE)
    assert agents.log.count(REVIEWER_RUN) == split_cli.REVIEWERS
    assert judge.asked == []
    (halted,) = _lines_holding(log, "Halting review loop without consensus")
    assert halted.endswith(f"acceptance check failed: {NOT_READ}") and log.index(not_made) < log.index(halted)
    assert not _lines_holding(log, "Asked ")


def _forget_the_acceptance_record(checkpoint: Path) -> None:
    saved = json.loads(checkpoint.read_text(encoding="utf-8"))
    del saved["context"]["stage_results"]["review"]["payload"]["consensus"][ACCEPTANCE_RECORD_KEY]
    checkpoint.write_text(json.dumps(saved), encoding="utf-8")


def test_a_resumed_approved_head_gets_both_lines_again_without_a_reviewer(
    split: InPlaceRepos, agents: RoleAgents, judge: Judge, caplog: Any
) -> None:
    checkpoint = _linked_checkpoint(split, agents, "completed-parent-all-merged")
    first_exit_code = _review(split, checkpoint)
    logged, called = len(_flow_log(checkpoint)), len(agents.log)
    # why: the command skips Stage 4 for an approved head whose record covers it, so only a head without one is resumed
    _forget_the_acceptance_record(checkpoint)

    second_exit_code = _review(split, checkpoint)

    assert (first_exit_code, second_exit_code) == (0, 0), caplog.text
    resumed_log = _flow_log(checkpoint)[logged:]
    assert _lines_holding(resumed_log, "running standalone acceptance check without dispatching reviewers")
    assert REVIEWER_RUN not in agents.log[called:]
    (early,) = _lines_holding(resumed_log, EARLY_LINE)
    assert UNMATCHED in early and HELD_AT_THE_GATE in early
    (result,) = _lines_holding(resumed_log, "every asked criterion is met at")
    assert RESULT_COUNT in result and resumed_log.index(early) < resumed_log.index(result)
    assert judge.asked == [(split_cli.PARENT, ASKED)] * 2


def test_an_approved_head_whose_record_covers_it_is_not_reviewed_again(
    split: InPlaceRepos, agents: RoleAgents, judge: Judge, caplog: Any
) -> None:
    checkpoint = _linked_checkpoint(split, agents, "completed-parent-all-merged")
    first_exit_code = _review(split, checkpoint)
    logged, called = len(_flow_log(checkpoint)), len(agents.log)

    second_exit_code = _review(split, checkpoint)

    assert (first_exit_code, second_exit_code) == (0, 0), caplog.text
    resumed_log = _flow_log(checkpoint)[logged:]
    assert _lines_holding(resumed_log, "Resume stage switched from review to calibrate")
    assert not _lines_holding(resumed_log, "[Review Loop]")
    assert REVIEWER_RUN not in agents.log[called:] and len(judge.asked) == 1


@pytest.fixture
def recorded_parts(monkeypatch: pytest.MonkeyPatch) -> None:
    commit_all = in_place._commit_all

    def commit_with_the_recorded_parts(host: Any, message: str) -> None:
        ledger = host / in_place._LEDGER_DIR / "plans.jsonl"
        rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
        decomposed = [{**row, **recorded_split.DECOMPOSED} for row in rows]
        ledger.write_text("".join(json.dumps(row) + "\n" for row in decomposed), encoding="utf-8")
        commit_all(host, message)

    monkeypatch.setattr(in_place, "_commit_all", commit_with_the_recorded_parts)


def _record_of_the_part(flow: InPlaceRepos, branch: str) -> dict[str, Any]:
    saved = load_checkpoint(str(split_resume._default_checkpoint(flow, name=branch)))
    return saved.context.stage_results["review"].payload["consensus"][ACCEPTANCE_RECORD_KEY]


def test_the_parts_of_a_split_flow_keep_their_line_and_only_the_combined_pull_request_names_what_it_does_not_ask(
    recorded_parts: None, split: InPlaceRepos, agents: RoleAgents, judge: Judge, caplog: Any
) -> None:
    checkpoint = _linked_checkpoint(split, agents, "child-halted-in-stage-3")

    command = ("--checkpoint", str(checkpoint), "--from-stage", "execute")
    assert split_cli._flow(split, *command, amend=False, work_item=WORK_ITEM) == 0, caplog.text

    assert judge.asked == [(split_cli.PARENT, ASKED)]
    log = _flow_log(checkpoint)
    of_parts = [line for line in log if line.startswith("[sub-intent ")]
    judged_at_the_root = f"3 judged at the root: {'; '.join((*ASKED, UNMATCHED))}"
    unfinished = {"halted-child": split_resume.HALTED_CHILD, "pending-child": split_resume.PENDING_CHILD}
    for slug, branch in unfinished.items():
        (line,) = _lines_holding(of_parts, f"{PART_LINE} '{slug}'")
        assert line.endswith(judged_at_the_root)
        record = _record_of_the_part(split, branch)
        assert set(record) == {
            "head_sha",
            "criteria",
            "verdicts",
            EVALUATED_UNMET_KEY,
            SPLIT_PART_KEY,
            JUDGED_AT_ROOT_KEY,
        }
        assert (record[SPLIT_PART_KEY], record["criteria"]) == (slug, [])
    assert not [line for line in of_parts if any(phrase in line for phrase in ONLY_OF_THE_ROOT)]
    (early,) = _lines_holding(log, EARLY_LINE)
    assert UNMATCHED in early and HELD_AT_THE_GATE in early
    (result,) = _lines_holding(log, "every asked criterion is met at")
    assert RESULT_COUNT in result and f"{UNMATCHED} (no criterion of the intent matches it)" in result
    assert early not in of_parts and result not in of_parts
