from __future__ import annotations

import json
import sys
import time
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.acceptance_contract import (
    ACCEPTANCE_RECORD_KEY,
    EVALUATED_UNMET_KEY,
    MET,
    NOT_SHOWN_BY_DIFF,
    UNMET,
)
from sandbox_executor.cli import main
from sandbox_executor.flow import FlowStage, StageResult, StageStatus
from sandbox_executor.flow.pipeline import PipelineEngine
from sandbox_executor.flow.review import acceptance_check, acceptance_resume

from tests.cli.test_flow_background_fail_closed_cli import PASSING_CHECK, flow
from tests.cli.test_flow_resumed_review_cli import LEFT_OPEN, ResumedReview, review
from tests.test_review_ci_wait import FakeTime

__all__ = ["flow", "review"]

WORK_ITEM = 42
CODE = "The handler returns the greeting"
ANSWER_ON_THE_CARD = "The question about the retry limit is answered on the card"
LIVE_RUN = "A live run against the staging host shows the greeting"
CI_COMMAND = "CI on the pull request passes uv run pytest"
CI_WORDINGS = (CI_COMMAND, "CI on the pull request passes `uv run task test`")
ASKS_FOR_MORE = (
    "CI on the pull request passes uv run pytest and the README names the flag",
    "a live run passes uv run pytest",
    "CI on main passes uv run pytest",
    "CI on the pull request passes the manual checklist",
)
SHOWN = (MET, "shown")
NOT_IN_THE_DIFF = (NOT_SHOWN_BY_DIFF, "a person has to look at it")
OPEN_REASON = "open for a person: a person has to look at it"
FAILING_CHECK = {**PASSING_CHECK, "bucket": "fail", "state": "FAILURE", "name": "lint"}
PENDING_CHECK = {**PASSING_CHECK, "bucket": "pending", "state": "IN_PROGRESS"}
EVERY_CRITERION_MET = "every asked criterion is met at"
STANDALONE = "running standalone acceptance check without dispatching reviewers"
HOLD = "halted before approval"
NAMED_AT_THE_END = "[Flow Engine] Approved with 1 left open for a person: "


class PersonReview:
    def __init__(self, review: ResumedReview, monkeypatch: pytest.MonkeyPatch) -> None:
        self.start, self.checkpoint, self.monkeypatch = review.flow.start, review.flow.repo.checkpoint, monkeypatch
        self.agents, self.hosting = review.agents, review.flow.hosting
        self.agents.objecting = False
        self.checks: list[dict[str, Any]] = [PASSING_CHECK]
        self.verdicts: dict[str, tuple[str, str]] = {}
        self.replies = True
        self.judged = 0
        self.calibrated: list[bool] = []
        self._answered = self.hosting._answer
        monkeypatch.setattr(self.hosting, "_answer", self._answer)
        monkeypatch.setitem(PipelineEngine.STAGE_HANDLERS, FlowStage.CALIBRATE, self._calibrate)
        for module in (acceptance_check, acceptance_resume):
            monkeypatch.setattr(module, "dispatch_acceptance_check", self._judge)
        waits = FakeTime()
        clock = SimpleNamespace(**{**vars(time), "monotonic": waits.clock, "sleep": waits.sleep})
        monkeypatch.setattr("sandbox_executor.flow.review.loop.time", clock)

    def _answer(self, args: list[str]) -> tuple[int, str]:
        command = args[:2]
        if command == ["issue", "view"]:
            body = "## Acceptance\n" + "".join(f"- [ ] {criterion}\n" for criterion in self.verdicts)
            return 0, json.dumps({"body": body, "comments": []})
        if command == ["run", "view"]:
            return 0, ""
        if command == ["pr", "checks"] and self.hosting.number is not None:
            return 0, json.dumps(self.checks)
        if command != ["pr", "view"] or "--json" not in args:
            return self._answered(args)
        added = {"baseRefName": "main", "body": f"Refs #{WORK_ITEM}"}
        named = args[-1].split(",")
        code, shown = self._answered([*args[:-1], ",".join(["number", *(n for n in named if n not in added)])])
        return code, json.dumps({**json.loads(shown), **added}) if code == 0 else shown

    def _calibrate(self, engine: PipelineEngine) -> StageResult:
        self.calibrated.append(engine.context.stage_results["review"].status == StageStatus.APPROVED)
        return StageResult(FlowStage.CALIBRATE, StageStatus.SUCCESS)

    def _judge(self, _context: Any, target: Any, criteria: Sequence[str], _base: str) -> dict[str, Any]:
        self.judged += 1
        if not self.replies:
            return {}
        rows = []
        for criterion in criteria:
            verdict, reason = self.verdicts[criterion]
            evidence = ["src/app.py"] if verdict == MET else []
            rows.append({"criterion": criterion, "verdict": verdict, "reason": reason, "evidence": evidence})
        return {"status": "ok", "head_sha": target.head_sha, "verdicts": rows}

    def _context(self) -> dict[str, Any]:
        return json.loads(self.checkpoint.read_bytes())["context"]

    def _save(self, context: dict[str, Any]) -> None:
        saved = json.loads(self.checkpoint.read_bytes())
        self.checkpoint.write_text(json.dumps({**saved, "context": context}), encoding="utf-8")

    def ask(self, verdicts: dict[str, tuple[str, str]]) -> None:
        self.verdicts, context = verdicts, self._context()
        context["intent_data"].update(work_item=WORK_ITEM, acceptance_criteria=list(verdicts))
        self._save(context)

    def forget_the_record(self) -> None:
        context = self._context()
        del context["stage_results"]["review"]["payload"]["consensus"][ACCEPTANCE_RECORD_KEY]
        self._save(context)

    def run(self, iterations: int = 2) -> int:
        self.agents.answer, self.agents.reviews, self.agents.handed = LEFT_OPEN, 0, []
        self.start("--max-review-iterations", str(iterations), switch=False)
        self.monkeypatch.setattr(sys, "argv", [part for part in sys.argv if part != "--skip-calibrate"])
        with pytest.raises(SystemExit) as stopped:
            main()
        return int(stopped.value.code or 0)

    @property
    def status(self) -> str:
        return self._context()["stage_results"]["review"]["status"]

    @property
    def record(self) -> dict[str, Any]:
        consensus = self._context()["stage_results"]["review"]["payload"]["consensus"]
        return consensus.get(ACCEPTANCE_RECORD_KEY, {})

    def lines(self, text: str) -> list[str]:
        return [line for line in self._context()["logs"] if text in line]

    def named_on_the_pull_request(self) -> list[str]:
        return [comment["body"] for comment in self.hosting.comments if "**Open for a person**" in comment["body"]]

    def held(self) -> list[str]:
        return [comment["body"] for comment in self.hosting.comments if HOLD in comment["body"]]


@pytest.fixture
def person(review: ResumedReview, monkeypatch: pytest.MonkeyPatch) -> PersonReview:
    return PersonReview(review, monkeypatch)


def assert_approved_and_left_open(person: PersonReview, exit_code: int, criterion: str) -> None:
    assert (exit_code, person.status, person.calibrated) == (0, "approved", [True])
    assert (person.agents.reviews, person.agents.handed, person.held()) == (1, [], [])
    assert person.record[EVALUATED_UNMET_KEY] == [{"criterion": criterion, "reason": OPEN_REASON}]
    (named,) = person.lines("left open for a person")
    assert f"1 left open for a person: {criterion} ({OPEN_REASON})" in named
    assert person.lines(EVERY_CRITERION_MET) == []
    (comment,) = person.named_on_the_pull_request()
    assert f"- {criterion}: {OPEN_REASON}; to be confirmed by a person on #{WORK_ITEM}\n" in comment
    assert "Closes" not in comment and CODE not in comment


@pytest.mark.parametrize(
    ("criterion", "iterations"),
    [(ANSWER_ON_THE_CARD, 2), (LIVE_RUN, 2), (LIVE_RUN, 1)],
    ids=["answer-on-the-card", "live-run", "budget-of-one-iteration"],
)
def test_a_criterion_only_a_person_can_confirm_does_not_stop_the_flow(
    person: PersonReview, criterion: str, iterations: int
) -> None:
    person.ask({CODE: SHOWN, criterion: NOT_IN_THE_DIFF})

    exit_code = person.run(iterations)

    assert_approved_and_left_open(person, exit_code, criterion)


@pytest.mark.parametrize("criterion", ASKS_FOR_MORE)
def test_green_ci_does_not_decide_a_criterion_that_asks_for_more(person: PersonReview, criterion: str) -> None:
    person.ask({CODE: SHOWN, criterion: NOT_IN_THE_DIFF})

    exit_code = person.run()

    assert_approved_and_left_open(person, exit_code, criterion)


@pytest.mark.parametrize("criterion", CI_WORDINGS)
def test_green_ci_meets_a_command_that_ci_on_the_pull_request_passes(person: PersonReview, criterion: str) -> None:
    person.ask({criterion: NOT_IN_THE_DIFF})

    exit_code = person.run()

    assert (exit_code, person.status, person.calibrated) == (0, "approved", [True])
    assert (person.agents.reviews, person.agents.handed, person.held()) == (1, [], [])
    assert person.record[EVALUATED_UNMET_KEY] == []
    assert person.named_on_the_pull_request() == []
    assert len(person.lines(EVERY_CRITERION_MET)) == 1


@pytest.mark.parametrize(
    ("checks", "handed"),
    [
        ([FAILING_CHECK], ["CI checks failed in iteration 1: lint."]),
        ([PENDING_CHECK], []),
        ([], ["CI checks failed in iteration 1."]),
    ],
    ids=["red", "pending", "unmeasured"],
)
@pytest.mark.parametrize("criterion", CI_WORDINGS)
def test_ci_that_is_not_green_never_meets_the_criterion(
    person: PersonReview, criterion: str, checks: list[dict[str, Any]], handed: list[str]
) -> None:
    person.ask({criterion: NOT_IN_THE_DIFF})
    person.checks = checks

    exit_code = person.run(1)

    assert (exit_code, person.status, person.calibrated) == (1, "failed", [])
    assert [summary for findings in person.agents.handed for summary in findings] == handed
    assert (person.record, person.lines(EVERY_CRITERION_MET)) == ({}, [])


@pytest.mark.parametrize("record_kept", [True, False], ids=["stored-record", "no-record"])
def test_a_resumed_approved_head_goes_on_to_stage_5_with_the_criterion_still_open(
    person: PersonReview, caplog: pytest.LogCaptureFixture, record_kept: bool
) -> None:
    person.ask({CODE: SHOWN, LIVE_RUN: NOT_IN_THE_DIFF})
    assert_approved_and_left_open(person, person.run(), LIVE_RUN)
    if not record_kept:
        person.forget_the_record()
    caplog.clear()

    with caplog.at_level("INFO", logger="sandbox_executor.flow.context"):
        exit_code = person.run()

    assert (exit_code, person.status, person.calibrated) == (0, "approved", [True, True])
    assert (person.agents.reviews, person.agents.handed, person.held()) == (0, [], [])
    assert person.record[EVALUATED_UNMET_KEY] == [{"criterion": LIVE_RUN, "reason": OPEN_REASON}]
    assert (person.judged, len(person.lines(STANDALONE))) == ((1, 0) if record_kept else (2, 1))
    assert len(person.lines(f"1 left open for a person: {LIVE_RUN}")) == (1 if record_kept else 2)
    (named_by_the_resume,) = [line for line in caplog.messages if NAMED_AT_THE_END in line]
    assert f"{LIVE_RUN} ({OPEN_REASON})" in named_by_the_resume
    assert len(person.named_on_the_pull_request()) == 1
    assert person.lines(EVERY_CRITERION_MET) == []


@pytest.mark.parametrize(
    ("verdicts", "listed"),
    [
        (
            {CODE: (UNMET, "the greeting is missing"), LIVE_RUN: NOT_IN_THE_DIFF},
            [f"  - {CODE}: the greeting is missing", f"  - {LIVE_RUN}: {OPEN_REASON}"],
        ),
        ({CODE: (UNMET, OPEN_REASON)}, [f"  - {CODE}: unmet: {OPEN_REASON}"]),
    ],
    ids=["beside-an-open-one", "judge-words-that-read-as-open"],
)
def test_a_criterion_that_code_can_meet_goes_to_the_resolver_alone(
    person: PersonReview, verdicts: dict[str, tuple[str, str]], listed: list[str]
) -> None:
    person.ask(verdicts)

    exit_code = person.run(1)

    assert (exit_code, person.status, person.calibrated) == (1, "failed", [])
    assert person.agents.handed == [[f"Acceptance criterion unmet: {CODE}"]]
    (hold,) = person.held()
    assert "withheld by 1 acceptance criteria unmet: " in hold
    assert [line for line in hold.splitlines() if line.startswith("  - ")] == listed


def test_a_judge_without_a_reply_halts_the_review(person: PersonReview) -> None:
    person.ask({LIVE_RUN: NOT_IN_THE_DIFF})
    person.replies = False

    exit_code = person.run()

    assert (exit_code, person.status, person.calibrated) == (1, "failed", [])
    assert (person.agents.reviews, person.agents.handed, person.record) == (1, [], {})
    assert len(person.lines("Halting review loop without consensus: acceptance check failed")) == 1
