from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow.issue_criteria import asked_criteria
from sandbox_executor.flow.review.acceptance_verdict import (
    AcceptanceReplyFailure,
    CriterionVerdict,
    acceptance_record,
    acceptance_record_reusable,
    acceptance_request,
    read_acceptance_reply,
    unmet_criteria,
    validate_acceptance_reply,
)

HEAD = "a" * 40
OTHER_HEAD = "b" * 40
ASKED = ("Add `src/feature.py`.", "Document the flag in `docs/usage.md`")


def _entry(criterion: str, verdict: str = "met", **overrides: Any) -> dict[str, Any]:
    return {"criterion": criterion, "verdict": verdict, "reason": "the diff adds it", **overrides}


def _reply(criteria: Any, head_sha: Any = HEAD) -> dict[str, Any]:
    return {"head_sha": head_sha, "criteria": criteria}


def _valid_entries() -> list[dict[str, Any]]:
    return [_entry(text) for text in ASKED]


MALFORMED_REPLIES: dict[str, str | dict[str, Any]] = {
    "bad json": "{not json",
    "non-object reply": json.dumps(["met"]),
    "another head": _reply(_valid_entries(), OTHER_HEAD),
    "criteria not a list": _reply({"criterion": ASKED[0]}),
    "entry not an object": _reply(["met", _entry(ASKED[1])]),
    "missing criterion": _reply([_entry(ASKED[0])]),
    "repeated criterion": _reply([_entry(ASKED[0]), _entry(ASKED[0]), _entry(ASKED[1])]),
    "unknown criterion": _reply([*_valid_entries(), _entry("Delete the database")]),
    "capitalised verdict": _reply([_entry(ASKED[0], "Met"), _entry(ASKED[1])]),
    "partial verdict": _reply([_entry(ASKED[0], "partially"), _entry(ASKED[1])]),
    "empty verdict": _reply([_entry(ASKED[0], ""), _entry(ASKED[1])]),
    "unhashable verdict": _reply([_entry(ASKED[0], ["met"]), _entry(ASKED[1])]),
    "empty reason": _reply([_entry(ASKED[0], reason="  "), _entry(ASKED[1])]),
    "non-string reason": _reply([_entry(ASKED[0], reason=3), _entry(ASKED[1])]),
    "non-list evidence": _reply([_entry(ASKED[0], evidence="src/feature.py"), _entry(ASKED[1])]),
    "non-string run-only path": _reply([_entry(ASKED[0], run_only_paths=[1]), _entry(ASKED[1])]),
}


@pytest.mark.parametrize("reply", MALFORMED_REPLIES.values(), ids=MALFORMED_REPLIES.keys())
def test_a_malformed_reply_fails_closed_with_a_cause(reply: str | dict[str, Any]) -> None:
    reply_text = reply if isinstance(reply, str) else json.dumps(reply)

    validated = validate_acceptance_reply(reply_text, HEAD, ASKED)

    assert isinstance(validated, AcceptanceReplyFailure)
    assert validated.cause


def test_a_missing_reply_file_fails_closed(tmp_path: Path) -> None:
    validated = read_acceptance_reply(tmp_path / "reply.json", HEAD, ASKED)

    assert isinstance(validated, AcceptanceReplyFailure)
    assert "could not be read" in validated.cause


def test_a_reply_matching_through_normalisation_is_accepted(tmp_path: Path) -> None:
    reply_path = tmp_path / "reply.json"
    entries = [
        _entry("Add src/feature.py", evidence=["src/feature.py"]),
        _entry("Document the flag in docs/usage.md.", "unmet", reason="docs/usage.md is unchanged"),
    ]
    reply_path.write_text(json.dumps(_reply(entries)), encoding="utf-8")

    validated = read_acceptance_reply(reply_path, HEAD, ASKED)

    assert validated == (
        CriterionVerdict(ASKED[0], "met", "the diff adds it", ("src/feature.py",)),
        CriterionVerdict(ASKED[1], "unmet", "docs/usage.md is unchanged"),
    )
    assert unmet_criteria(validated) == [(ASKED[1], "docs/usage.md is unchanged")]


def test_the_request_carries_only_criteria_diff_and_head() -> None:
    request = acceptance_request(ASKED, "+added line", HEAD)

    assert list(inspect.signature(acceptance_request).parameters) == ["criteria", "diff", "head_sha"]
    assert set(request) == {"criteria", "diff", "head_sha"}
    assert request["criteria"][0] == {"text": ASKED[0], "key": "Add src/feature.py"}


def test_criteria_sharing_a_normalised_key_are_asked_once_and_judged_once() -> None:
    request = acceptance_request((ASKED[0], ASKED[1], "Add src/feature.py"), "+added line", HEAD)
    asked = [entry["text"] for entry in request["criteria"]]
    entries = [_entry(text) for text in asked]

    validated = validate_acceptance_reply(json.dumps(_reply(entries)), HEAD, asked)

    assert asked == list(ASKED)
    assert [verdict.criterion for verdict in validated] == list(ASKED)


def _record(head_sha: str = HEAD, criteria: tuple[str, ...] = ASKED) -> dict[str, Any]:
    verdicts = [CriterionVerdict(text, "met", "the diff adds it") for text in criteria]
    return acceptance_record(head_sha, criteria, verdicts)


def _covers(answer: bool) -> Any:
    return lambda _recorded, _current: answer


REUSE_CASES = {
    "same head": (_record(), HEAD, _covers(False), True),
    "ledger-only commit covered": (_record(), OTHER_HEAD, _covers(True), True),
    "code commit not covered": (_record(), OTHER_HEAD, _covers(False), False),
    "edited criterion": (_record(criteria=(ASKED[0], "Document another flag")), HEAD, _covers(True), False),
    "missing record": (None, HEAD, _covers(True), False),
    "record not a dict": (["met"], HEAD, _covers(True), False),
    "record without head": ({**_record(), "head_sha": None}, HEAD, _covers(True), False),
    "record with a bad verdict": (
        {**_record(), "verdicts": [_entry(ASKED[0], "Met"), _entry(ASKED[1])]},
        HEAD,
        _covers(True),
        False,
    ),
    "record without verdicts": ({"head_sha": HEAD, "criteria": list(ASKED)}, HEAD, _covers(True), False),
}


@pytest.mark.parametrize(("record", "head", "covers", "reusable"), REUSE_CASES.values(), ids=REUSE_CASES.keys())
def test_a_record_is_reused_only_for_the_same_criteria_and_a_covered_head(
    record: Any, head: str, covers: Any, reusable: bool
) -> None:
    assert acceptance_record_reusable(record, ASKED, head, covers) is reusable


def _box(text: str, checked: bool = False) -> dict[str, Any]:
    return {"source": "body", "comment_id": None, "line_index": 0, "checked": checked, "text": text}


def test_asked_criteria_leaves_out_boxes_judged_elsewhere() -> None:
    kept = [_box("Add `src/feature.py`"), _box("Ticked but never attested `src/b.py`", checked=True)]
    boxes = [
        *kept,
        _box("Add `src/later.py` (slice: #11)"),
        _box("~~Add `src/old.py`~~ superseded by #12"),
        _box("Attested earlier `src/a.py`", checked=True),
    ]

    assert asked_criteria(boxes, (), {"Attested earlier src/a.py"}) == kept


def test_asked_criteria_leaves_out_boxes_outside_the_intent_criteria() -> None:
    boxes = [_box("Add `src/feature.py`"), _box("Rewrite the scheduler")]

    assert asked_criteria(boxes, ("Add src/feature.py",), ()) == boxes[:1]
