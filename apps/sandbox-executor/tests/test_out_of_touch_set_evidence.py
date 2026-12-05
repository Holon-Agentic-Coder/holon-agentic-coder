from __future__ import annotations

from typing import Any

import pytest
from sandbox_executor.out_of_touch_set_evidence import (
    CORRECTION_RECORDED_BY,
    OutOfTouchSetRequest,
    WidenDecision,
    collect_requests,
    decide,
    halt_reason,
    named_paths,
    prior_expansion_paths,
    widened_plan_row,
)
from sandbox_executor.review_report import FindingDisposition
from sandbox_executor.touch_set import TouchSet


def _disposition(finding_id: str, evidence: str | None, disposition: str = "open") -> FindingDisposition:
    return FindingDisposition(
        id=finding_id,
        severity="important",
        path="allowed.py",
        line=1,
        summary="Fix edge case",
        disposition=disposition,
        evidence=evidence,
    )


def _request(*paths: str, rejected: tuple[str, ...] = ()) -> OutOfTouchSetRequest:
    return OutOfTouchSetRequest(paths, ("R1-F1",), tuple((path, "R1-F1") for path in paths), rejected)


@pytest.mark.parametrize(
    ("evidence", "expected"),
    [
        ("requires out-of-touch-set edit: `tests/test_a.py`", ("tests/test_a.py",)),
        (
            "requires out-of-touch-set edit: tests/test_a.py, tests/fixtures/golden.txt",
            ("tests/test_a.py", "tests/fixtures/golden.txt"),
        ),
        ("requires out-of-touch-set edit: tests/test_a.py tests/test_b.py", ("tests/test_a.py", "tests/test_b.py")),
        ("requires out-of-touch-set edit: tests/test_a.py:12, src/b.py:12-30.", ("tests/test_a.py", "src/b.py")),
        ("requires out-of-touch-set edit: `tests/test_a.py:12`, tests/test_a.py", ("tests/test_a.py",)),
        ("Requires Out-Of-Touch-Set Edit: ./src/b.py", ("src/b.py",)),
        ("requires out-of-touch-set edit: src/b.py and also the golden file", ("src/b.py",)),
        ("the fix needs src/b.py but no marker is given", ()),
        ("first line\nrequires out-of-touch-set edit: src/b.py\nsee tests/other.py", ("src/b.py",)),
        (None, ()),
    ],
)
def test_named_paths_extracts_repository_relative_paths_after_the_marker(
    evidence: str | None, expected: tuple[str, ...]
) -> None:
    assert named_paths(evidence) == (expected, ())


def test_named_paths_rejects_parent_absolute_and_glob_tokens() -> None:
    evidence = "requires out-of-touch-set edit: ../x.py, /etc/passwd, src/*.py, C:\\x.py, src/ok.py"
    assert named_paths(evidence) == (("src/ok.py",), ("../x.py", "/etc/passwd", "src/*.py", "C:\\x.py"))


def test_collect_requests_merges_open_dispositions_and_keeps_the_first_finding_as_reason() -> None:
    request = collect_requests(
        [
            _disposition("R1-F0", "requires out-of-touch-set edit: tests/x.py", "applied"),
            _disposition("R1-F9", "requires out-of-touch-set edit: tests/y.py", "rejected"),
            _disposition("R1-F1", "requires out-of-touch-set edit: tests/a.py, tests/b.py"),
            _disposition("R1-F2", "requires out-of-touch-set edit: tests/b.py, tests/c.py"),
            _disposition("R1-F3", "still investigating"),
        ]
    )
    assert request == OutOfTouchSetRequest(
        paths=("tests/a.py", "tests/b.py", "tests/c.py"),
        finding_ids=("R1-F1", "R1-F2"),
        reasons=(("tests/a.py", "R1-F1"), ("tests/b.py", "R1-F1"), ("tests/c.py", "R1-F2")),
        rejected_tokens=(),
    )


def test_collect_requests_returns_none_without_a_marker_and_keeps_rejected_tokens() -> None:
    assert collect_requests([_disposition("R1-F1", "needs more work")]) is None
    request = collect_requests([_disposition("R1-F1", "requires out-of-touch-set edit: ../x.py")])
    assert request is not None and request.paths == () and request.rejected_tokens == ("../x.py",)


def test_prior_expansion_paths_reads_dict_and_string_entries() -> None:
    rows = [
        {"scope_expansion": [{"path": "./tests/a.py", "reason": "finding R1-F1"}, "tests/b.py"]},
        {"scope_expansion": "not a list"},
        {},
    ]
    assert prior_expansion_paths(rows) == frozenset({"tests/a.py", "tests/b.py"})


@pytest.mark.parametrize(
    "scope",
    [
        ["allowed.py", "tests/test_a.py"],
        ["allowed.py", "tests/test_a.py (new)"],
        ["allowed.py", "tests/"],
        ["allowed.py", "tests/test_*.py"],
    ],
)
def test_decide_widens_when_every_path_is_in_the_intent_scope(scope: list[str]) -> None:
    effective = TouchSet.from_row(["allowed.py"])
    decision = decide(_request("allowed.py", "tests/test_a.py"), scope, effective, frozenset())
    assert decision.action == "widen"
    assert decision.paths_to_add == ("tests/test_a.py",)


@pytest.mark.parametrize(
    ("request_", "scope", "prior", "reason_part"),
    [
        (_request("tests/test_a.py"), ["allowed.py"], frozenset(), "outside the intent scope"),
        (_request("tests/test_a.py"), [], frozenset(), "no scope"),
        (_request("allowed.py"), ["allowed.py"], frozenset(), "already in the effective touch set"),
        (_request("tests/test_a.py"), ["allowed.py", "tests/"], frozenset({"tests/test_a.py"}), "already tried"),
        (_request("tests/test_a.py", rejected=("../x.py",)), ["tests/"], frozenset(), "unsafe path"),
    ],
)
def test_decide_halts_when_widening_is_not_authorised_or_cannot_help(
    request_: OutOfTouchSetRequest, scope: list[str], prior: frozenset[str], reason_part: str
) -> None:
    decision = decide(request_, scope, TouchSet.from_row(["allowed.py"]), prior)
    assert decision.action == "halt" and decision.paths_to_add == ()
    assert reason_part in decision.reason


def test_widened_plan_row_appends_paths_and_scope_expansion_without_mutating_the_input() -> None:
    first: dict[str, Any] = {"plan_id": "P-1", "ledger_revision": 3, "touch_set": [{"path": "old.py"}]}
    latest: dict[str, Any] = {
        "plan_id": "P-1",
        "intent_branch": "I-1-demo",
        "ledger_revision": 2,
        "touch_set": [{"path": "allowed.py", "symbols": ["f"]}],
        "scope_expansion": [{"path": "docs/x.md", "reason": "finding R0-F1"}],
    }
    rows = [latest, first]
    decision = WidenDecision("widen", ("tests/test_a.py",), "ok")
    row = widened_plan_row(rows, None, decision, _request("tests/test_a.py"), "2026-12-05T00:00:00Z")
    assert row is not None
    assert row["ledger_revision"] == 4 and row["replan_for"] == "P-1"
    assert row["touch_set"] == [{"path": "old.py"}, {"path": "tests/test_a.py"}]
    assert row["correction_recorded_by"] == CORRECTION_RECORDED_BY and row["created_at"] == "2026-12-05T00:00:00Z"
    assert first == {"plan_id": "P-1", "ledger_revision": 3, "touch_set": [{"path": "old.py"}]}
    assert latest["ledger_revision"] == 2


def test_widened_plan_row_extends_the_effective_touch_set_and_keeps_prior_expansions() -> None:
    latest: dict[str, Any] = {
        "plan_id": "P-2",
        "replan_for": "P-1",
        "ledger_revision": 2,
        "touch_set": [{"path": "allowed.py", "symbols": ["f"]}],
        "scope_expansion": [{"path": "docs/x.md", "reason": "finding R0-F1"}],
    }
    effective = TouchSet.from_row([{"path": "allowed.py", "symbols": ["f"]}])
    decision = WidenDecision("widen", ("tests/test_a.py",), "ok")
    row = widened_plan_row([latest], effective, decision, _request("tests/test_a.py"), "now")
    assert row is not None
    assert row["replan_for"] == "P-1" and row["ledger_revision"] == 3
    assert row["touch_set"] == [{"path": "allowed.py", "symbols": ["f"]}, {"path": "tests/test_a.py"}]
    assert row["scope_expansion"][0] == {"path": "docs/x.md", "reason": "finding R0-F1"}
    assert row["scope_expansion"][1]["path"] == "tests/test_a.py"
    assert "R1-F1" in row["scope_expansion"][1]["reason"]
    assert len(latest["scope_expansion"]) == 1


def test_widened_plan_row_needs_a_plan_row() -> None:
    assert widened_plan_row([], None, WidenDecision("widen", ("a.py",), "ok"), _request("a.py"), "now") is None


def test_halt_reason_names_paths_rejected_tokens_and_findings() -> None:
    reason = halt_reason(_request("tests/test_a.py", rejected=("../x.py",)), "outside the intent scope")
    assert "tests/test_a.py, ../x.py" in reason and "R1-F1" in reason and reason.endswith("outside the intent scope")
