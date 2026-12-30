from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Any

import pytest
from sandbox_executor.acceptance_contract import ACCEPTANCE_RECORD_KEY, NOT_SHOWN_BY_DIFF, unmet_in_record
from sandbox_executor.flow.review.acceptance_check import unmet_findings
from sandbox_executor.flow.review.acceptance_verdict import decide_not_shown_verdict, is_ci_passing_criterion
from sandbox_executor.flow.review.open_for_person import _code_can_meet, _unmet_words

from tests.flow.review.test_acceptance_check import (
    LoopSetup,
    RecordingResolver,
    Reply,
    ScriptedCheck,
    _issue_body,
    failed_reply,
    run_loop,
)

OPEN = ("The answer is written on the card", "open for a person: the diff cannot show it")
FOR_CODE = ("The parser reads the flag", "the diff does not touch the parser")
HANDOVER = "; handing them to the resolver"
FOR_CODE_WORDS = f"1 acceptance criteria unmet: {FOR_CODE[0]} ({FOR_CODE[1]})"
OPEN_WORDS = f"1 left open for a person: {OPEN[0]} ({OPEN[1]})"
RUNTIME_CRITERIA = [
    "An interrupted re-run is never recorded as passed by CI",
    "The card is marked Done only after its tests pass",
    "On macOS a two hour sleep is recorded with its true length and the tests pass",
]


@pytest.mark.parametrize(
    ("unmet", "for_code"),
    [
        ([OPEN], []),
        ([FOR_CODE], [FOR_CODE]),
        ([OPEN, FOR_CODE, OPEN], [FOR_CODE]),
        ([("", "")], [("", "")]),
        ([(FOR_CODE[0], f"unmet: {OPEN[1]}")], [(FOR_CODE[0], f"unmet: {OPEN[1]}")]),
        ([], []),
    ],
    ids=["only-open", "only-code", "mixed", "empty-reason", "judge-wording-marked-unmet", "none"],
)
def test_only_a_reason_the_engine_opened_for_a_person_is_kept_from_the_resolver(unmet: Any, for_code: Any) -> None:
    assert _code_can_meet(unmet) == for_code
    assert [row.summary for row in unmet_findings(1, unmet)] == [
        f"Acceptance criterion unmet: {criterion}" for criterion, _reason in for_code
    ]


@pytest.mark.parametrize(
    ("unmet", "words"),
    [
        ([OPEN], OPEN_WORDS),
        ([FOR_CODE], f"{FOR_CODE_WORDS}{HANDOVER}"),
        ([OPEN, FOR_CODE], f"{FOR_CODE_WORDS}{HANDOVER}. {OPEN_WORDS}"),
    ],
    ids=["only-open", "only-code", "mixed"],
)
def test_the_words_hand_over_only_what_code_can_meet(unmet: Any, words: str) -> None:
    assert _unmet_words(unmet, HANDOVER) == words
    assert _unmet_words(unmet) == words.replace(HANDOVER, "")


def _judged_as(verdicts: dict[str, tuple[str, str]]) -> Reply:
    def reply(head_sha: str, criteria: Sequence[str]) -> dict[str, Any]:
        judged = [
            {"criterion": text, "verdict": verdicts[text][0], "reason": verdicts[text][1], "evidence": []}
            for text in criteria
        ]
        return {"status": "ok", "head_sha": head_sha, "verdicts": judged}

    return reply


def _review(tmp_path: Any, verdicts: dict[str, tuple[str, str]], max_iterations: int) -> Any:
    resolver = RecordingResolver()
    setup = LoopSetup(body=_issue_body(list(verdicts)), resolver=resolver, max_iterations=max_iterations)
    result, context = run_loop(tmp_path, ScriptedCheck(_judged_as(verdicts)), setup)
    return result, "\n".join(context.logs), resolver


@pytest.mark.parametrize("max_iterations", [1, 3], ids=["last-allowed-iteration", "iterations-left"])
def test_criteria_only_a_person_can_judge_end_approved_and_stay_unmet_in_the_record(
    tmp_path: Any, max_iterations: int
) -> None:
    verdicts = dict.fromkeys(RUNTIME_CRITERIA, (NOT_SHOWN_BY_DIFF, "runtime"))

    result, logged, resolver = _review(tmp_path, verdicts, max_iterations)

    assert result["approved"] is result["consensus"]["approved"] is True
    assert result["total_iterations"] == 1
    assert resolver.findings == []
    assert unmet_in_record(result["consensus"][ACCEPTANCE_RECORD_KEY]) == [
        (criterion, "open for a person: runtime") for criterion in RUNTIME_CRITERIA
    ]
    assert "Acceptance check: 3 left open for a person: " in logged
    assert all(f"{criterion} (open for a person: runtime)" in logged for criterion in RUNTIME_CRITERIA)
    assert "every asked criterion is met" not in logged


def test_only_the_criterion_code_can_meet_is_handed_over_beside_an_open_one(tmp_path: Any) -> None:
    verdicts = {OPEN[0]: (NOT_SHOWN_BY_DIFF, "the diff cannot show it"), FOR_CODE[0]: ("unmet", FOR_CODE[1])}

    result, logged, resolver = _review(tmp_path, verdicts, 1)

    assert result["approved"] is False
    assert [row.summary for row in resolver.findings[0]] == [f"Acceptance criterion unmet: {FOR_CODE[0]}"]
    assert f"Acceptance check: {FOR_CODE_WORDS}{HANDOVER}. {OPEN_WORDS}." in logged
    assert len(unmet_in_record(result["consensus"][ACCEPTANCE_RECORD_KEY]) or ()) == 2


def test_an_unmet_verdict_worded_as_open_for_a_person_stays_a_finding(tmp_path: Any) -> None:
    result, _logged, resolver = _review(tmp_path, {FOR_CODE[0]: ("unmet", OPEN[1])}, 1)

    assert result["approved"] is False
    assert [row.summary for row in resolver.findings[0]] == [f"Acceptance criterion unmet: {FOR_CODE[0]}"]


def test_a_check_without_a_reply_still_halts(tmp_path: Any) -> None:
    resolver = RecordingResolver()

    result, _context = run_loop(tmp_path, ScriptedCheck(failed_reply), LoopSetup(resolver=resolver))

    assert result["approved"] is False
    assert result["consensus"]["acceptance_failure"] == "the judge wrote no reply"
    assert resolver.findings == []


@pytest.mark.parametrize(
    ("criterion", "decided_by_ci"),
    [
        ("CI on the pull request passes uv run pytest", True),
        ("CI on the pull request passes `uv run task test`", True),
        ("CI on the pull request passes `uv run pytest`.", True),
        ("CI on this PR passes uv run pytest", True),
        ("CI on the pull request passes uv run pytest and uv run task lint", True),
        ("CI on the pull request passes uv run pytest and the README names the flag", False),
        ("a live run passes uv run pytest", False),
        ("CI on main passes uv run pytest", False),
        ("CI on the pull request passes the manual checklist", False),
        ("CI on the pull request passes make release", False),
        ("CI on the pull request passes uv run pytest on macOS", False),
        ("A card says CI on the pull request passes uv run pytest", False),
    ],
)
def test_ci_decides_a_command_the_pull_request_passes_and_nothing_beyond_it(
    criterion: str, decided_by_ci: bool
) -> None:
    assert is_ci_passing_criterion(criterion) is decided_by_ci
    assert decide_not_shown_verdict(criterion, "needs runtime", ci_green=True)[0] is decided_by_ci
    assert decide_not_shown_verdict(criterion, "needs runtime", ci_green=False)[0] is False


@pytest.mark.parametrize(
    "criterion",
    [
        "CI on the pull request passes uv run pytest"
        + " and CI on the pull request passes uv run pytest" * 2000
        + " ?",
        "CI on the pull request passes " * 2000 + "?",
    ],
    ids=["long_clauses", "long_predicates"],
)
def test_a_long_near_miss_of_the_command_wording_is_rejected_promptly(criterion: str) -> None:
    started = time.perf_counter()

    assert is_ci_passing_criterion(criterion) is False
    assert time.perf_counter() - started < 2.0
