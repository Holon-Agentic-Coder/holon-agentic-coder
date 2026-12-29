from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.acceptance_contract import ACCEPTANCE_RECORD_KEY, unmet_in_record
from sandbox_executor.criterion_owners import DELIVERS_KEY, resolve_sub_intent_delivers
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.loop import _run_engine_review_loop
from sandbox_executor.flow.review.split_acceptance import JUDGED_AT_ROOT_KEY, SPLIT_PART_KEY
from sandbox_executor.flow.stages.children_lineage import _build_child_intent

from tests.flow.review import test_split_part_acceptance as recorded_split
from tests.flow.review.test_acceptance_check import RecordingResolver, _issue_body, verdicts_reply
from tests.flow.review.test_acceptance_resume import _approved_context, _fake_github, _init_repo
from tests.flow.review.test_split_part_acceptance import (
    CARRIED_REVIEW_FINDING,
    CHILD_INTENT,
    LEDGER,
    PARTS,
    PLAN_BRANCH,
    PLAN_ROW,
    ROOT_INTENT,
    _finding,
    _prompt_texts,
)
from tests.process_helpers import checked_git, write_json_lines

review = recorded_split.review

PRINTS = "The command prints the report"
AS_JSON = "The command prints the report as JSON"
TESTED = "A test covers the flag `--json`"
HELP = "The help text names the flag"
CARD = [PRINTS, AS_JSON, TESTED, HELP]
AS_JSON_AS_PLANNED = f"{AS_JSON} on one line"
AS_JSON_IN_ONE_FILE = f"{AS_JSON} in one file"
REWORDED_BEYOND_THE_MATCHING = f"{PRINTS} in colour"
ADDED_AFTER_PLANNING = "The command exits with 0"
REVIEWED_HEAD = "reviewed-head"
UNMET_LEAD = "Acceptance criterion unmet: "
REVIEW_FINDING = _finding(CARRIED_REVIEW_FINDING, "A defect in the change of this part")
SPLIT_AGAIN_PLAN = "P-1798299000-ANA-G4N"
SPLIT_AGAIN_BRANCH = f"{CHILD_INTENT['branch']}/{SPLIT_AGAIN_PLAN}/_"


def _plan_with_owners(*owners: Any) -> dict[str, Any]:
    recorded = [{**part, DELIVERS_KEY: owned} for part, owned in zip(PARTS, owners, strict=False)]
    return {**PLAN_ROW, "sub_intents": [*recorded, *PARTS[len(owners) :]]}


def _part(position: int) -> dict[str, Any]:
    return {**CHILD_INTENT, "slug": PARTS[position]["slug"], "description": PARTS[position]["description"]}


def _root_note(position: int, judged_at_root: list[str]) -> str:
    noun = "criterion" if len(judged_at_root) == 1 else "criteria"
    return (
        f"[Review Loop] Acceptance check: {len(judged_at_root)} {noun} of the card not owned by part "
        f"'{PARTS[position]['slug']}', judged at the root: {'; '.join(judged_at_root)}"
    )


def _note_of_a_part_asked_nothing(position: int, judged_at_root: list[str]) -> str:
    return (
        f"[Review Loop] Acceptance check: no criterion of the card is asked of part '{PARTS[position]['slug']}' "
        f"at {REVIEWED_HEAD}; {len(judged_at_root)} judged at the root: {'; '.join(judged_at_root)}"
    )


def _record_of_part(position: int, asked: list[str], card: list[str] = CARD) -> dict[str, Any]:
    verdicts = verdicts_reply()(REVIEWED_HEAD, asked)["verdicts"]
    return {
        "head_sha": REVIEWED_HEAD,
        "criteria": asked,
        "verdicts": verdicts,
        SPLIT_PART_KEY: PARTS[position]["slug"],
        JUDGED_AT_ROOT_KEY: [text for text in card if text not in asked],
    }


def _saved(record: dict[str, Any]) -> dict[str, Any]:
    return {"approved": False, "status": "failed", ACCEPTANCE_RECORD_KEY: record}


def _carried(*criteria: str) -> list[dict[str, Any]]:
    return [_finding(f"ACC-025-{n}", f"{UNMET_LEAD}{text}") for n, text in enumerate(criteria, 1)]


def _root_notes(flow: Any) -> list[str]:
    return [line.split("] ", 1)[1] for line in flow.context.logs if "judged at the root" in line]


ASKED_OF_A_PART = {
    "the-first-of-two-owners": (([PRINTS], [AS_JSON, TESTED]), 0, CARD, [PRINTS]),
    "the-second-of-two-owners": (([PRINTS], [AS_JSON, TESTED]), 1, CARD, [AS_JSON, TESTED]),
    "a-part-without-an-owner-list": (([PRINTS], [AS_JSON, TESTED]), 2, CARD, []),
    "an-empty-owner-list": (([], [AS_JSON]), 0, CARD, []),
    "the-longer-text-owned-and-the-shorter-unowned": (([AS_JSON],), 0, [PRINTS, AS_JSON], [AS_JSON]),
    "the-shorter-text-owned-beside-the-owner-of-the-longer": (([PRINTS], [AS_JSON]), 0, [PRINTS, AS_JSON], [PRINTS]),
    "a-text-two-parts-name-seen-by-the-first": (([PRINTS, TESTED], [PRINTS, AS_JSON]), 0, CARD, [TESTED]),
    "a-text-two-parts-name-seen-by-the-second": (([PRINTS, TESTED], [PRINTS, AS_JSON]), 1, CARD, [AS_JSON]),
    "a-card-text-shortened-within-the-matching": (([AS_JSON_AS_PLANNED],), 0, [AS_JSON, TESTED], [AS_JSON]),
    "the-longer-text-off-the-card-beside-the-owner-of-the-shorter": (([AS_JSON], [PRINTS]), 0, [PRINTS], []),
    "the-shorter-text-owned-beside-the-longer-off-the-card": (([AS_JSON], [PRINTS]), 1, [PRINTS], [PRINTS]),
    "the-longer-text-off-the-card-beside-two-parts-naming-the-shorter": (
        ([AS_JSON], [PRINTS], [PRINTS]),
        0,
        [PRINTS],
        [],
    ),
    "a-card-text-shortened-within-the-matching-of-two-parts": (
        ([AS_JSON_AS_PLANNED], [AS_JSON_IN_ONE_FILE]),
        0,
        [AS_JSON, TESTED],
        [],
    ),
    "a-card-in-another-order": (([PRINTS, TESTED],), 0, [HELP, TESTED, AS_JSON, PRINTS], [TESTED, PRINTS]),
    "a-part-that-owns-every-criterion": ((CARD, []), 0, CARD, CARD),
    "a-card-reworded-extended-and-shortened": (
        ([PRINTS, AS_JSON, TESTED],),
        0,
        [AS_JSON, REWORDED_BEYOND_THE_MATCHING, ADDED_AFTER_PLANNING],
        [AS_JSON],
    ),
}


@pytest.mark.parametrize(("owners", "position", "card", "asked"), ASKED_OF_A_PART.values(), ids=ASKED_OF_A_PART.keys())
def test_a_part_is_asked_the_card_criteria_that_its_owner_list_and_no_other_claims(
    review: Any, owners: tuple[Any, ...], position: int, card: list[str], asked: list[str]
) -> None:
    judged_at_root = [text for text in card if text not in asked]

    flow = review(_part(position), PLAN_BRANCH, plan_rows=(_plan_with_owners(*owners),), body=_issue_body(card))

    assert flow.asked == ([asked] if asked else [])
    assert flow.result["consensus"]["approved"] is True
    assert (flow.record["criteria"], flow.record[SPLIT_PART_KEY]) == (asked, PARTS[position]["slug"])
    assert flow.record[JUDGED_AT_ROOT_KEY] == judged_at_root
    note_of = _root_note if asked else _note_of_a_part_asked_nothing
    assert _root_notes(flow) == ([note_of(position, judged_at_root)] if judged_at_root else [])
    result_lines = [line for line in flow.context.logs if "Acceptance check:" in line]
    assert len(result_lines) == 1 + bool(asked and judged_at_root)
    assert len([line for line in flow.context.logs if any(text in line for text in judged_at_root)]) <= 1
    met = f"every criterion owned by part '{PARTS[position]['slug']}' is met at {REVIEWED_HEAD}"
    assert (met in flow.log) is bool(asked)
    off_the_card = [text for owned in owners for text in owned if not any(text in shown for shown in card)]
    assert not [text for text in off_the_card if text in flow.log or text in str(flow.record)]


def test_an_unmet_owned_criterion_is_not_approved_and_reaches_the_resolver_of_the_part_up_to_the_limit(
    review: Any,
) -> None:
    owners = _plan_with_owners([PRINTS], [AS_JSON])

    flow = review(_part(0), PLAN_BRANCH, unmet=tuple(CARD), plan_rows=(owners,), body=_issue_body(CARD))

    assert flow.result["consensus"]["approved"] is False
    assert flow.asked == [[PRINTS]]
    assert flow.summaries and all(batch == [f"{UNMET_LEAD}{PRINTS}"] for batch in flow.summaries)
    assert [text for text, _reason in unmet_in_record(flow.record) or []] == [PRINTS]
    assert flow.record[JUDGED_AT_ROOT_KEY] == [AS_JSON, TESTED, HELP]
    assert _root_notes(flow) == [_root_note(0, [AS_JSON, TESTED, HELP])]


def test_a_resumed_run_names_the_criteria_judged_at_the_root_again(review: Any) -> None:
    note = _root_note(0, [AS_JSON, TESTED, HELP])
    saved_log = [f"[2026-12-26T15:19:46Z] {note}"]

    flow = review(
        _part(0), PLAN_BRANCH, plan_rows=(_plan_with_owners([PRINTS]),), body=_issue_body(CARD), logs=saved_log
    )

    assert _root_notes(flow) == [note, note]


def test_repeated_checks_of_one_run_name_the_criteria_judged_at_the_root_once(
    review: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(recorded_split, "RecordingResolver", lambda: RecordingResolver(pushed_heads=["fixed-head"]))
    owners = _plan_with_owners([PRINTS], [AS_JSON])

    flow = review(_part(0), PLAN_BRANCH, unmet=tuple(CARD), plan_rows=(owners,), body=_issue_body(CARD))

    assert [call["head_sha"] for call in flow.check.calls] == [REVIEWED_HEAD, "fixed-head"]
    assert flow.asked == [[PRINTS], [PRINTS]] and flow.result["consensus"]["approved"] is False
    assert _root_notes(flow) == [_root_note(0, [AS_JSON, TESTED, HELP])]


@pytest.mark.parametrize("record_of_a_part", [False, True], ids=["no-record", "record-of-a-part-that-met-its-own"])
def test_the_root_is_asked_every_criterion_also_one_a_part_already_met(review: Any, record_of_a_part: bool) -> None:
    merged = [{"index": n, "slug": part["slug"], "status": "merged"} for n, part in enumerate(PARTS, 1)]
    execute = {"decomposed": True, "integrated": True, "plan_branch": PLAN_BRANCH, "sub_intents": PARTS}
    execute["children_progress"] = merged
    saved = _saved(_record_of_part(0, [PRINTS])) if record_of_a_part else None

    flow = review(
        ROOT_INTENT,
        "main",
        unmet=(HELP,),
        plan_rows=(_plan_with_owners([PRINTS], [AS_JSON, TESTED]),),
        body=_issue_body(CARD),
        execute_payload=execute,
        checkpoint=saved,
    )

    assert flow.asked[0] == CARD and flow.summaries[0] == [f"{UNMET_LEAD}{HELP}"]
    assert flow.record["criteria"] == CARD and not {SPLIT_PART_KEY, JUDGED_AT_ROOT_KEY} & set(flow.record)
    assert _root_notes(flow) == []


@pytest.mark.parametrize("recorded_as_a_part", [False, True], ids=["no-record", "record-of-the-part-at-this-head"])
def test_a_pull_request_retargeted_to_the_target_branch_is_asked_everything_and_its_record_is_no_part_record(
    review: Any, monkeypatch: pytest.MonkeyPatch, recorded_as_a_part: bool
) -> None:
    from sandbox_executor.flow.review import acceptance_check

    monkeypatch.setattr(acceptance_check, "_fetched_branch_ref", lambda _repo, branch, _role: (branch, ""))
    saved = _saved(_record_of_part(0, CARD)) if recorded_as_a_part else None

    flow = review(_part(0), "main", plan_rows=(_plan_with_owners(CARD),), body=_issue_body(CARD), checkpoint=saved)

    assert flow.asked == ([] if recorded_as_a_part else [CARD])
    assert flow.result["consensus"]["approved"] is True and flow.record["criteria"] == CARD
    assert not {SPLIT_PART_KEY, JUDGED_AT_ROOT_KEY} & set(flow.record) and _root_notes(flow) == []


@pytest.mark.parametrize("position", [0, 1], ids=["part-with-a-good-list", "part-with-the-damaged-list"])
def test_a_row_with_one_damaged_owner_list_asks_no_part_and_does_not_stop_the_flow(review: Any, position: int) -> None:
    damaged_row = _plan_with_owners([PRINTS], AS_JSON)

    flow = review(_part(position), PLAN_BRANCH, unmet=tuple(CARD), plan_rows=(damaged_row,), body=_issue_body(CARD))

    assert (flow.asked, flow.resolver.findings) == ([], [])
    assert flow.result["consensus"]["approved"] is True and "acceptance_failure" not in flow.result["consensus"]
    assert flow.record[JUDGED_AT_ROOT_KEY] == CARD
    assert _root_notes(flow) == [_note_of_a_part_asked_nothing(position, CARD)]


HALVES = [{"slug": half, "description": f"Deliver the {half}", "goal": f"Deliver the {half}"} for half in ("a", "b")]
SPLIT_AGAIN_ROW = {**PLAN_ROW, "plan_id": SPLIT_AGAIN_PLAN, "intent_branch": f"{CHILD_INTENT['branch']}/_"} | {
    "sub_intents": HALVES
}
HALF_OF_THE_PART = {
    **HALVES[0],
    "branch": f"{CHILD_INTENT['branch']}/{SPLIT_AGAIN_PLAN}/P-1798299100-ANA-G4N",
    "target_branch": SPLIT_AGAIN_BRANCH,
    "deciding_branch": SPLIT_AGAIN_BRANCH,
    "work_item": CHILD_INTENT["work_item"],
}


@pytest.mark.parametrize(
    ("intent", "base", "asked"),
    [(HALF_OF_THE_PART, SPLIT_AGAIN_BRANCH, []), (_part(0), PLAN_BRANCH, [PRINTS])],
    ids=["sub-part", "combined-pull-request-of-the-part"],
)
def test_the_sub_parts_of_a_part_split_again_are_asked_nothing_and_its_combined_pull_request_what_the_part_owns(
    review: Any, intent: dict[str, Any], base: str, asked: list[str]
) -> None:
    rows = (_plan_with_owners([PRINTS], [AS_JSON]), SPLIT_AGAIN_ROW)

    flow = review(intent, base, plan_rows=rows, body=_issue_body(CARD))

    assert flow.asked == ([asked] if asked else []) and flow.result["consensus"]["approved"] is True
    assert (flow.record[SPLIT_PART_KEY], flow.record["criteria"]) == (intent["slug"], asked)
    assert flow.record[JUDGED_AT_ROOT_KEY] == [text for text in CARD if text not in asked]


@pytest.mark.parametrize("amended", [False, True], ids=["resumed", "resumed-after-an-amendment"])
def test_a_resumed_part_keeps_only_the_saved_finding_of_a_criterion_it_owns_that_is_still_on_the_card(
    review: Any, amended: bool
) -> None:
    owners = _plan_with_owners([PRINTS, TESTED], [AS_JSON])
    before_the_amendment = {**_part(0), "goal": PARTS[0]["goal"], "status": "created"}

    flow = review(
        _part(0) if amended else before_the_amendment,
        PLAN_BRANCH,
        unmet=tuple(CARD),
        plan_rows=(owners,),
        body=_issue_body([PRINTS, AS_JSON, HELP]),
        checkpoint=_saved(_record_of_part(0, [])),
        carried_review_findings=[*_carried(*CARD), REVIEW_FINDING],
        intent_amended=amended,
    )

    assert flow.summaries[0] == [f"{UNMET_LEAD}{PRINTS}", REVIEW_FINDING["summary"]]
    dropped = "; ".join(f"{UNMET_LEAD}{text}" for text in (AS_JSON, TESTED, HELP))
    assert f"drops 3 carried acceptance finding(s) that are not asked of it: {dropped}" in flow.log
    assert flow.asked == [[PRINTS]] and flow.record[JUDGED_AT_ROOT_KEY] == [AS_JSON, HELP]


@pytest.mark.parametrize(("position", "kept"), [(0, []), (1, [PRINTS])], ids=["longer-text-off-the-card", "owner"])
def test_a_resumed_part_drops_the_saved_finding_of_a_card_criterion_that_the_text_of_another_part_claims(
    review: Any, position: int, kept: list[str]
) -> None:
    flow = review(
        _part(position),
        PLAN_BRANCH,
        unmet=(PRINTS,),
        plan_rows=(_plan_with_owners([AS_JSON], [PRINTS]),),
        body=_issue_body([PRINTS]),
        checkpoint=_saved(_record_of_part(position, [], [PRINTS])),
        carried_review_findings=[*_carried(PRINTS), REVIEW_FINDING],
    )

    assert flow.summaries[0] == [*(f"{UNMET_LEAD}{text}" for text in kept), REVIEW_FINDING["summary"]]
    assert ("drops 1 carried acceptance finding(s)" in flow.log) is not kept
    assert flow.asked[:1] == ([kept] if kept else [])
    assert flow.record[JUDGED_AT_ROOT_KEY] == [text for text in [PRINTS] if text not in kept]


def _card_that_cannot_be_read(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    answered_by, attempts = recorded_split._github, []

    def github(base: str | None, body: str) -> Any:
        answered = answered_by(base, body)

        def run(args: list[str], cwd: str) -> subprocess.CompletedProcess[str]:
            if args[:2] != ["issue", "view"]:
                return answered(args, cwd)
            attempts.append(args)
            return subprocess.CompletedProcess(args, 1, "", "the card is gone")

        return run

    monkeypatch.setattr(recorded_split, "_github", github)
    return attempts


CARRIED_OVER_AN_UNREADABLE_CARD = {
    "acceptance-findings-of-an-owning-part": ([PRINTS, TESTED], _carried(*CARD), 2, [PRINTS, TESTED]),
    "acceptance-findings-of-a-part-that-owns-nothing": ([], _carried(*CARD), 1, []),
    "no-acceptance-finding": ([PRINTS, TESTED], [], 1, []),
}


@pytest.mark.parametrize("case", CARRIED_OVER_AN_UNREADABLE_CARD.values(), ids=CARRIED_OVER_AN_UNREADABLE_CARD.keys())
def test_the_card_is_read_for_carried_findings_only_when_needed_and_an_unreadable_card_loses_no_owned_finding(
    review: Any, monkeypatch: pytest.MonkeyPatch, case: tuple[list[str], list[dict[str, Any]], int, list[str]]
) -> None:
    owned, carried, card_reads, kept = case
    attempts = _card_that_cannot_be_read(monkeypatch)

    flow = review(
        _part(0),
        PLAN_BRANCH,
        plan_rows=(_plan_with_owners(owned, [AS_JSON]),),
        body=_issue_body(CARD),
        checkpoint=_saved(_record_of_part(0, [])),
        carried_review_findings=[*carried, REVIEW_FINDING],
    )

    assert flow.summaries == [[*(f"{UNMET_LEAD}{text}" for text in kept), REVIEW_FINDING["summary"]]]
    assert len(attempts) == card_reads and flow.asked == []
    assert "could not be read" in flow.result["consensus"]["acceptance_failure"]


@pytest.mark.parametrize(
    ("saved_criteria", "asked"), [([], [[PRINTS]]), ([PRINTS], [])], ids=["nothing-was-asked", "the-owned-criteria"]
)
def test_a_saved_record_counts_for_a_part_only_when_it_holds_the_criteria_the_part_owns(
    review: Any, saved_criteria: list[str], asked: list[list[str]]
) -> None:
    flow = review(
        _part(0),
        PLAN_BRANCH,
        plan_rows=(_plan_with_owners([PRINTS], [AS_JSON]),),
        body=_issue_body(CARD),
        checkpoint=_saved(_record_of_part(0, saved_criteria)),
    )

    assert flow.asked == asked and flow.result["consensus"]["approved"] is True
    assert (flow.record["criteria"], flow.record[JUDGED_AT_ROOT_KEY]) == ([PRINTS], [AS_JSON, TESTED, HELP])
    assert _root_notes(flow) == [_root_note(0, [AS_JSON, TESTED, HELP])]


@pytest.mark.parametrize("recorded", [False, True], ids=["no-record", "record-of-the-owned-criteria"])
def test_an_approved_head_of_an_owning_part_is_resumed_with_the_criteria_it_owns(
    tmp_path: Path, recorded: bool
) -> None:
    repo, _head = _init_repo(tmp_path)
    checked_git(repo, "branch", PLAN_BRANCH, "main")
    write_json_lines(repo / LEDGER / "plans.jsonl", [_plan_with_owners([PRINTS], [AS_JSON])])
    checked_git(repo, "add", "holon-knowledge")
    checked_git(repo, "commit", "-qm", "plan")
    head = checked_git(repo, "rev-parse", "HEAD")
    met_with_a_file_of_the_head = verdicts_reply(evidence=("feature.py",))
    record = {**_record_of_part(0, [PRINTS]), "verdicts": met_with_a_file_of_the_head(head, [PRINTS])["verdicts"]}
    context = _approved_context(repo, head, record={**record, "head_sha": head} if recorded else None)
    context.intent_data = _part(0)
    context.stage_results["review"].payload["consensus"]["base_branch"] = PLAN_BRANCH
    calls: list[list[str]] = []

    def judge(_context: Any, target: Any, criteria: list[str], _base: str) -> dict[str, Any]:
        calls.append(list(criteria))
        return met_with_a_file_of_the_head(target.head_sha, criteria)

    result = _run_engine_review_loop(
        context, github=_fake_github(repo, CARD, pr_base=PLAN_BRANCH), run_acceptance_check_fn=judge
    )

    assert calls == ([] if recorded else [[PRINTS]]) and result["approved"] is True
    saved = result["consensus"][ACCEPTANCE_RECORD_KEY]
    assert (saved["criteria"], saved[JUDGED_AT_ROOT_KEY]) == ([PRINTS], [AS_JSON, TESTED, HELP])


def _planned_with_delivers_bullets(*numbers: str) -> dict[str, Any]:
    written = [
        {**part, "description": f"{part['description']}\n- Delivers: {listed}"}
        for part, listed in zip(PARTS, numbers, strict=False)
    ]
    recorded, _warnings = resolve_sub_intent_delivers([*written, *PARTS[len(numbers) :]], CARD)
    return {**PLAN_ROW, "sub_intents": recorded}


OWNERS_AS_PLANNED = _planned_with_delivers_bullets("1, 3", "1, 2")


def _prompts_of_part(repo: Path, position: int, plan_row: dict[str, Any]) -> tuple[str, str]:
    write_json_lines(repo / LEDGER / "plans.jsonl", [plan_row])
    write_json_lines(repo / LEDGER / "intents.jsonl", [_part(position)])
    return _prompt_texts(repo, _part(position))


def test_the_prompts_of_an_owning_part_name_the_criteria_of_this_part_alone_and_the_check_that_decides(
    tmp_path: Path,
) -> None:
    parent_judges = "judged on the pull request of the parent"

    for text in _prompts_of_part(tmp_path, 0, OWNERS_AS_PLANNED):
        own_text, others = text.split("**Your part**", 1)[1].split("**Other parts**", 1)
        described, own_criteria = own_text.split("**Criteria of your part alone**", 1)
        assert own_criteria.strip() == f"- {TESTED}"
        assert "they are judged on this pull request, where the acceptance check with the present card" in described
        assert text.count(parent_judges) == text.count(f"Every other criterion of the parent intent is {parent_judges}")
        assert f"{PARTS[0]['slug']}: {PARTS[0]['description']}\n\n" in described
        assert PRINTS not in text and "Delivers:" not in text
        assert f"- {PARTS[1]['slug']} (later part): {' '.join(PARTS[1]['description'].split())}\n" in others


def test_the_prompts_of_a_part_that_owns_nothing_stay_as_they_were(tmp_path: Path) -> None:
    with_owners = _prompts_of_part(tmp_path, 2, OWNERS_AS_PLANNED)

    assert with_owners == _prompts_of_part(tmp_path, 2, PLAN_ROW)
    assert not any("Criteria of your part alone" in text for text in with_owners)


def test_the_intent_of_a_part_keeps_slug_and_goal_and_takes_no_criteria_from_a_row_with_owners() -> None:
    parent = FlowContext(token_reduce=False, intent_data={"slug": ROOT_INTENT["slug"], "acceptance_criteria": CARD})
    entry = {"index": 1, "slug": PARTS[0]["slug"], "intent_branch": f"{CHILD_INTENT['branch']}/_"}

    part, as_before = (
        _build_child_intent(parent, {"plan_branch": PLAN_BRANCH, "sub_intents": plan_row["sub_intents"]}, entry)
        for plan_row in (OWNERS_AS_PLANNED, PLAN_ROW)
    )

    assert (part["slug"], part["goal"]) == (as_before["slug"], as_before["goal"])
    assert part["description"] == f"{as_before['description']}\n- Delivers: {PRINTS}; {TESTED}"
    assert {key: value for key, value in part.items() if key != "description"} == {
        key: value for key, value in as_before.items() if key != "description"
    }
    assert "acceptance_criteria" not in part and DELIVERS_KEY not in part
