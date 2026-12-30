from __future__ import annotations

import ast
from dataclasses import replace
from typing import Any

import pytest
from sandbox_executor.calibration_predicted import select_metrics_row, select_plans_row
from sandbox_executor.entrypoint.contradicting_test_proof import weakenings
from sandbox_executor.entrypoint.weakened_test_rules import CHECK_RULE, CONSTANT_RULE, STOP_RULE
from sandbox_executor.out_of_touch_set_evidence import (
    CONTRADICTING_TEST_REASON,
    CORRECTION_RECORDED_BY,
    ExcludedEntry,
    OutOfTouchSetRequest,
    WidenDecision,
    collect_requests,
    decide,
    excluded_intent_entries,
    exclusion_refusal,
    halt_reason,
    is_test_file_path,
    named_paths,
    prior_expansion_paths,
    widened_plan_row,
)
from sandbox_executor.plan_metric_fields import PLAN_METRIC_FIELDS, with_plan_metrics
from sandbox_executor.review_report import FindingDisposition
from sandbox_executor.review_report_dispositions import deserialize_finding_dispositions
from sandbox_executor.touch_set import TouchSet

from tests.test_widened_test_guard import Repair, _repaired

TEST_FILE_REQUEST = OutOfTouchSetRequest(("tests/test_a.py",), ("R1-F1",), (("tests/test_a.py", "R1-F1"),), ())
GUIDE_REQUEST = OutOfTouchSetRequest(("docs/guide.md",), ("R1-F1",), (("docs/guide.md", "R1-F1"),), ())
TEST_FILE_AND_GUIDE_REQUEST = OutOfTouchSetRequest(
    ("tests/test_a.py", "docs/guide.md"),
    ("R1-F1",),
    (("tests/test_a.py", "R1-F1"), ("docs/guide.md", "R1-F1")),
    (),
)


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
    request = OutOfTouchSetRequest(
        ("allowed.py", "tests/test_a.py"), ("R1-F1",), (("allowed.py", "R1-F1"), ("tests/test_a.py", "R1-F1")), ()
    )
    decision = decide(request, scope, effective, frozenset())
    assert decision.action == "widen"
    assert decision.paths_to_add == ("tests/test_a.py",)


def test_decide_widens_to_a_path_outside_the_intent_scope_by_default() -> None:
    decision = decide(TEST_FILE_REQUEST, ["allowed.py"], TouchSet.from_row(["allowed.py"]), frozenset())
    assert decision.action == "widen" and decision.paths_to_add == ("tests/test_a.py",)
    assert "inside the intent scope" not in decision.reason


def test_decide_treats_an_omitted_exclusion_argument_as_no_excluded_entry() -> None:
    arguments = (TEST_FILE_REQUEST, ["allowed.py"], TouchSet.from_row(["allowed.py"]), frozenset())
    assert decide(*arguments) == decide(*arguments, excluded=()) == decide(*arguments, excluded=None)
    assert decide(*arguments) == decide(*arguments, excluded=excluded_intent_entries({"scope": ["allowed.py"]}))


def test_excluded_intent_entries_normalise_both_lists_and_ignore_non_strings() -> None:
    intent_data = {
        "out_of_scope": ["./holon-config/", "secrets/ (new)", 7, None],
        "reserved": ["holon-config/world/ruleset.md"],
        "scope": ["src/app.py"],
    }
    assert excluded_intent_entries(intent_data) == (
        ExcludedEntry("holon-config/", "out_of_scope"),
        ExcludedEntry("secrets/", "out_of_scope"),
        ExcludedEntry("holon-config/world/ruleset.md", "reserved"),
    )
    assert excluded_intent_entries(None) == ()
    assert excluded_intent_entries({"out_of_scope": "docs/", "reserved": None}) == ()


@pytest.mark.parametrize("list_name", ["out_of_scope", "reserved"])
def test_decide_halts_for_an_excluded_path_naming_the_path_list_and_reason(list_name: str) -> None:
    decision = decide(
        GUIDE_REQUEST,
        ["allowed.py"],
        TouchSet.from_row(["allowed.py"]),
        frozenset(),
        excluded=excluded_intent_entries({list_name: ["docs/guide.md"]}),
    )
    assert decision.action == "halt" and decision.paths_to_add == ()
    assert "docs/guide.md" in decision.reason
    assert list_name in decision.reason
    assert "excluded by the intent" in decision.reason


@pytest.mark.parametrize("excluded_entry", ["docs/", "docs/*.md", "docs/**"])
def test_decide_halts_when_a_directory_or_glob_excluded_entry_matches(excluded_entry: str) -> None:
    decision = decide(
        TEST_FILE_AND_GUIDE_REQUEST,
        ["allowed.py", "tests/"],
        TouchSet.from_row(["allowed.py"]),
        frozenset(),
        excluded=(ExcludedEntry(excluded_entry, "out_of_scope"),),
    )
    assert decision.action == "halt"
    assert decision.reason == "docs/guide.md matched the intent's out_of_scope list; excluded by the intent"


@pytest.mark.parametrize("list_name", ["out_of_scope", "reserved"])
def test_decide_widens_for_a_scope_named_path_under_an_excluded_entry(list_name: str) -> None:
    decision = decide(
        GUIDE_REQUEST,
        ["allowed.py", "docs/guide.md"],
        TouchSet.from_row(["allowed.py"]),
        frozenset(),
        excluded=excluded_intent_entries({list_name: ["docs/"]}),
    )
    assert decision.action == "widen" and decision.paths_to_add == ("docs/guide.md",)


def test_decide_halts_for_an_excluded_path_even_when_the_intent_declares_no_scope() -> None:
    effective = TouchSet.from_row(["allowed.py"])
    excluded = (ExcludedEntry("docs/", "reserved"),)
    decision = decide(GUIDE_REQUEST, None, effective, frozenset(), excluded=excluded)
    assert decision.action == "halt" and "excluded by the intent" in decision.reason


def test_decide_widens_when_a_path_is_outside_scope_and_not_excluded() -> None:
    decision = decide(
        TEST_FILE_REQUEST,
        ["allowed.py"],
        TouchSet.from_row(["allowed.py"]),
        frozenset(),
        excluded=(ExcludedEntry("docs/", "out_of_scope"),),
    )
    assert decision.action == "widen" and decision.paths_to_add == ("tests/test_a.py",)


@pytest.mark.parametrize(
    ("request_", "scope", "prior", "reason_part"),
    [
        (TEST_FILE_REQUEST, [], frozenset(), "no scope"),
        (
            OutOfTouchSetRequest(("allowed.py",), ("R1-F1",), (("allowed.py", "R1-F1"),), ()),
            ["allowed.py"],
            frozenset(),
            "already in the effective touch set",
        ),
        (TEST_FILE_REQUEST, ["allowed.py", "tests/"], frozenset({"tests/test_a.py"}), "already tried"),
        (replace(TEST_FILE_REQUEST, rejected_tokens=("../x.py",)), ["tests/"], frozenset(), "unsafe path"),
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
    row = widened_plan_row(rows, None, decision, TEST_FILE_REQUEST, "2026-12-05T00:00:00Z")
    assert row is not None
    assert row["ledger_revision"] == 4 and row["replan_for"] == "P-1"
    assert row["touch_set"] == [{"path": "old.py"}, {"path": "tests/test_a.py"}]
    assert row["correction_recorded_by"] == CORRECTION_RECORDED_BY and row["created_at"] == "2026-12-05T00:00:00Z"
    assert first == {"plan_id": "P-1", "ledger_revision": 3, "touch_set": [{"path": "old.py"}]}
    assert latest["ledger_revision"] == 2 and "scope_widening" not in latest


def test_widened_plan_row_records_one_review_scope_widening_entry_per_widened_path() -> None:
    latest: dict[str, Any] = {"plan_id": "P-1", "ledger_revision": 1, "touch_set": [{"path": "allowed.py"}]}
    decision = WidenDecision("widen", ("tests/test_a.py", "docs/guide.md"), "ok")
    row = widened_plan_row([latest], None, decision, TEST_FILE_AND_GUIDE_REQUEST, "now")
    assert row is not None
    assert [entry["path"] for entry in row["scope_widening"]] == ["tests/test_a.py", "docs/guide.md"]
    assert {entry["stage"] for entry in row["scope_widening"]} == {"review"}
    assert [entry["reason"] for entry in row["scope_widening"]] == [entry["reason"] for entry in row["scope_expansion"]]
    assert all("R1-F1" in entry["reason"] for entry in row["scope_widening"])


def test_widened_plan_row_names_the_proof_as_reason_only_for_a_proven_path() -> None:
    latest: dict[str, Any] = {"plan_id": "P-1", "ledger_revision": 1, "touch_set": [{"path": "allowed.py"}]}
    added = ("tests/test_a.py", "docs/guide.md")
    decision = WidenDecision("widen", added, "ok", proven_paths=("tests/test_a.py",))
    row = widened_plan_row([latest], None, decision, TEST_FILE_AND_GUIDE_REQUEST, "now")
    assert row is not None
    expected = [
        {"path": "tests/test_a.py", "reason": f"finding R1-F1: {CONTRADICTING_TEST_REASON}"},
        {"path": "docs/guide.md", "reason": "finding R1-F1: requires out-of-touch-set edit"},
    ]
    assert row["scope_expansion"] == expected
    assert row["scope_widening"] == [{**entry, "stage": "review"} for entry in expected]


def test_widened_plan_row_keeps_the_scope_widening_entries_of_an_earlier_correction_row() -> None:
    earlier = {"path": "docs/x.md", "reason": "finding R0-F1", "stage": "review"}
    latest: dict[str, Any] = {
        "plan_id": "P-1",
        "ledger_revision": 2,
        "touch_set": [{"path": "allowed.py"}, {"path": "docs/x.md"}],
        "scope_widening": [earlier],
    }
    decision = WidenDecision("widen", ("tests/test_a.py",), "ok")
    row = widened_plan_row([latest], None, decision, TEST_FILE_REQUEST, "now")
    assert row is not None
    assert row["scope_widening"][0] == earlier and row["scope_widening"][1]["path"] == "tests/test_a.py"
    assert latest["scope_widening"] == [earlier]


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
    row = widened_plan_row([latest], effective, decision, TEST_FILE_REQUEST, "now")
    assert row is not None
    assert row["replan_for"] == "P-1" and row["ledger_revision"] == 3
    assert row["touch_set"] == [{"path": "allowed.py", "symbols": ["f"]}, {"path": "tests/test_a.py"}]
    assert row["scope_expansion"][0] == {"path": "docs/x.md", "reason": "finding R0-F1"}
    assert row["scope_expansion"][1]["path"] == "tests/test_a.py"
    assert "R1-F1" in row["scope_expansion"][1]["reason"]
    assert len(latest["scope_expansion"]) == 1


def test_widened_plan_row_needs_a_plan_row() -> None:
    decision = WidenDecision("widen", ("tests/test_a.py",), "ok")
    assert widened_plan_row([], None, decision, TEST_FILE_REQUEST, "now") is None


def test_halt_reason_names_paths_rejected_tokens_and_findings() -> None:
    reason = halt_reason(replace(TEST_FILE_REQUEST, rejected_tokens=("../x.py",)), "outside the intent scope")
    assert "tests/test_a.py, ../x.py" in reason and "R1-F1" in reason and reason.endswith("outside the intent scope")


def _raw_disposition(
    finding_id: str,
    evidence: str,
    *,
    disposition: str = "open",
    severity: str = "important",
    rejection_reason: str | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": finding_id,
        "severity": severity,
        "path": "allowed.py",
        "line": 1,
        "summary": "Fix edge case",
        "disposition": disposition,
        "evidence": evidence,
    }
    if rejection_reason is not None:
        entry["rejection_reason"] = rejection_reason
    return entry


def test_long_evidence_preserves_out_of_touch_set_marker_past_truncation_limit() -> None:
    leading_prose = "Resolver investigated the failure across the touch set. " * 11
    marker = "requires out-of-touch-set edit: tests/test_shallow_wrapper_ratchet.py, scripts/ci_timing_record.py"
    raw_evidence = f"{leading_prose}{marker}"
    assert len(leading_prose) > 500

    dispositions = deserialize_finding_dispositions([_raw_disposition("R1-F1", raw_evidence)])
    assert len(dispositions) == 1
    disp = dispositions[0]
    assert disp.evidence is not None
    assert len(disp.evidence) <= 500
    assert marker in disp.evidence

    request = collect_requests(dispositions)
    assert request == OutOfTouchSetRequest(
        paths=("tests/test_shallow_wrapper_ratchet.py", "scripts/ci_timing_record.py"),
        finding_ids=("R1-F1",),
        reasons=(
            ("tests/test_shallow_wrapper_ratchet.py", "R1-F1"),
            ("scripts/ci_timing_record.py", "R1-F1"),
        ),
        rejected_tokens=(),
    )


def test_long_multiline_evidence_keeps_trailing_line_paths_out_of_marker() -> None:
    leading = "Detailed investigation context before the marker line. " * 10
    raw_evidence = (
        f"{leading}\n"
        "requires out-of-touch-set edit: tests/test_target.py\n"
        "Follow-up note referencing unrelated/trailing_file.py after the marker."
    )
    assert len(raw_evidence) > 500

    dispositions = deserialize_finding_dispositions([_raw_disposition("R1-F2", raw_evidence)])
    request = collect_requests(dispositions)
    assert request is not None
    assert request.paths == ("tests/test_target.py",)
    assert request.finding_ids == ("R1-F2",)
    assert request.rejected_tokens == ()


def test_long_evidence_preserves_multiple_out_of_touch_set_marker_clauses() -> None:
    filler = "Context explaining why the change spans multiple files. " * 6
    raw_evidence = (
        f"{filler}\n"
        "requires out-of-touch-set edit: tests/test_first.py\n"
        f"{filler}\n"
        "requires out-of-touch-set edit: scripts/second_tool.py"
    )
    assert len(raw_evidence) > 500

    dispositions = deserialize_finding_dispositions([_raw_disposition("R1-F3", raw_evidence)])
    assert dispositions[0].evidence is not None
    assert len(dispositions[0].evidence) <= 500
    request = collect_requests(dispositions)
    assert request is not None
    assert request.paths == ("tests/test_first.py", "scripts/second_tool.py")
    assert request.rejected_tokens == ()


def test_overlong_marker_clause_drops_prose_and_never_clips_paths() -> None:
    expected_paths = tuple(f"apps/sandbox-executor/tests/test_long_module_name_{idx:02d}.py" for idx in range(12))
    marker = "requires out-of-touch-set edit: " + ", ".join(expected_paths)
    assert len(marker) > 500
    raw_evidence = f"Surrounding prose that should be dropped.\n{marker}"

    dispositions = deserialize_finding_dispositions([_raw_disposition("R1-F4", raw_evidence)])
    disp = dispositions[0]
    assert disp.evidence == marker
    request = collect_requests(dispositions)
    assert request is not None
    assert request.paths == expected_paths
    assert request.rejected_tokens == ()


def test_long_non_marker_evidence_still_truncates_at_five_hundred_chars() -> None:
    raw_evidence = "Plain resolver evidence without any marker clause. " * 15
    assert len(raw_evidence) > 500

    dispositions = deserialize_finding_dispositions([_raw_disposition("R1-F5", raw_evidence)])
    disp = dispositions[0]
    assert disp.evidence is not None
    assert len(disp.evidence) == 500
    assert disp.evidence.endswith("...")
    assert collect_requests(dispositions) is None


def test_settled_out_of_scope_rejection_preserves_long_evidence_marker() -> None:
    leading_prose = "Resolver could not edit outside the active touch set. " * 11
    raw_evidence = f"{leading_prose}requires out-of-touch-set edit: tests/test_shallow_wrapper_ratchet.py"
    assert len(leading_prose) > 500

    dispositions = deserialize_finding_dispositions(
        [
            _raw_disposition(
                "R1-F6",
                raw_evidence,
                disposition="rejected",
                severity="important",
                rejection_reason="out of scope",
            )
        ]
    )
    disp = dispositions[0]
    assert disp.disposition == "open"
    assert disp.evidence is not None
    assert disp.evidence.startswith("unevidenced rejection (out of scope): ")
    request = collect_requests(dispositions)
    assert request is not None
    assert request.paths == ("tests/test_shallow_wrapper_ratchet.py",)
    assert request.finding_ids == ("R1-F6",)
    assert request.rejected_tokens == ()


PLAN_BRANCH = "I-1-a/P-1"


def _sequence_row(created_at: str, ev: float, touch: list[str], **extra: Any) -> dict[str, Any]:
    return {
        "intent_branch": "I-1-a/_",
        "plan_id": "P-1",
        "created_at": created_at,
        "model": "claude-opus-5-5",
        "p_success": 0.75,
        "ev": ev,
        "touch_set": [{"path": path} for path in touch],
        **extra,
    }


def _amended_widening_sequence() -> list[dict[str, Any]]:
    review = {"correction_recorded_by": CORRECTION_RECORDED_BY}
    return [
        _sequence_row("2026-12-24T00:00:00Z", 10.9425, ["a.py"]),
        _sequence_row("2026-12-24T00:20:00Z", 10.9425, ["a.py", "b.py"], ledger_revision=2, **review),
        _sequence_row("2026-12-24T03:20:00Z", 10.59, ["a.py"], ledger_revision=2, ev_uncorrected=10.6),
        _sequence_row("2026-12-24T04:49:00Z", 10.9425, ["a.py", "b.py", "c.py"], ledger_revision=3, **review),
        _sequence_row("2026-12-24T05:30:00Z", 10.59, ["a.py", "b.py", "c.py"], ledger_revision=4, p_success=0.8),
    ]


@pytest.mark.parametrize(
    ("row_count", "ev", "p_success", "touch"),
    [
        (4, 10.59, 0.75, ["a.py", "b.py", "c.py"]),
        (5, 10.59, 0.8, ["a.py", "b.py", "c.py"]),
        (2, 10.9425, 0.75, ["a.py", "b.py"]),
    ],
)
def test_select_plans_row_reads_metrics_from_the_newest_row_not_written_by_the_review_widening(
    row_count: int, ev: float, p_success: float, touch: list[str]
) -> None:
    selected = select_plans_row(_amended_widening_sequence()[:row_count], PLAN_BRANCH)
    assert selected is not None
    assert (selected["ev"], selected["p_success"]) == (ev, p_success)
    assert selected["touch_set"] == [{"path": path} for path in touch]


def test_select_plans_row_without_widening_rows_returns_the_current_row_itself() -> None:
    rows = [row for row in _amended_widening_sequence() if "correction_recorded_by" not in row]
    assert select_plans_row(rows, PLAN_BRANCH) is rows[-1]


def test_select_metrics_row_skips_review_widening_rows_and_other_plans() -> None:
    rows = _amended_widening_sequence()[:4]
    other_plan = {**rows[2], "plan_id": "P-2", "created_at": "2026-12-24T06:00:00Z"}
    assert select_metrics_row([*rows, other_plan], PLAN_BRANCH) is rows[2]
    assert select_metrics_row([rows[1], rows[3]], PLAN_BRANCH) is None


def test_with_plan_metrics_overlays_only_the_plan_metric_fields() -> None:
    rows = _amended_widening_sequence()
    overlaid = with_plan_metrics(rows[3], rows[2])
    assert {field: overlaid.get(field) for field in PLAN_METRIC_FIELDS} == {
        field: rows[2].get(field, rows[3].get(field)) for field in PLAN_METRIC_FIELDS
    }
    assert overlaid["touch_set"] == rows[3]["touch_set"]
    assert overlaid["ledger_revision"] == 3
    assert with_plan_metrics(rows[3], None) is rows[3]


def _amended_metrics_row() -> dict[str, Any]:
    metrics = dict.fromkeys(PLAN_METRIC_FIELDS, 0.25) | {"model": "claude-opus-5-5"}
    return _sequence_row("2026-12-24T03:20:00Z", 10.59, ["a.py"], ledger_revision=2) | metrics | {"ev": 10.59}


def _rows_with_kept_revision_pair() -> list[dict[str, Any]]:
    original, widening, *_rest = _amended_widening_sequence()
    stale = dict.fromkeys(PLAN_METRIC_FIELDS, 1.5)
    return [original | stale, widening | stale, _amended_metrics_row()]


@pytest.mark.parametrize("field", PLAN_METRIC_FIELDS)
def test_widened_plan_row_carries_each_metric_field_of_the_amended_row(field: str) -> None:
    rows = _rows_with_kept_revision_pair()
    decision = WidenDecision("widen", ("tests/test_a.py",), "proven")
    row = widened_plan_row(rows, None, decision, TEST_FILE_REQUEST, "2026-12-24T04:49:00Z")
    assert row is not None
    assert row[field] == _amended_metrics_row()[field]
    assert row["ledger_revision"] == 3


def test_widened_plan_row_after_an_amendment_widens_the_current_touch_set() -> None:
    rows = _rows_with_kept_revision_pair()
    decision = WidenDecision("widen", ("tests/test_a.py",), "proven")
    row = widened_plan_row(rows, None, decision, TEST_FILE_REQUEST, "2026-12-24T04:49:00Z")
    assert row is not None
    assert row["touch_set"] == [{"path": "a.py"}, {"path": "tests/test_a.py"}]
    assert row["correction_recorded_by"] == CORRECTION_RECORDED_BY


def test_widened_plan_row_of_only_widening_rows_keeps_their_metrics() -> None:
    widening = _amended_widening_sequence()[1]
    decision = WidenDecision("widen", ("tests/test_a.py",), "proven")
    row = widened_plan_row([widening], None, decision, TEST_FILE_REQUEST, "now")
    assert row is not None
    assert row["ev"] == widening["ev"]


@pytest.mark.parametrize("scope_entry", ["lib/", "lib/*.py"])
def test_exclusion_refusal_passes_a_scope_entry_that_only_contains_a_reserved_file(scope_entry: str) -> None:
    excluded = excluded_intent_entries({"reserved": ["lib/x.py"]})
    assert exclusion_refusal(scope_entry, excluded) is None
    assert (
        exclusion_refusal("./lib/x.py", excluded)
        == "./lib/x.py matched the intent's reserved list; excluded by the intent"
    )


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("tests/test_a.py", True),
        ("apps/one/tests/flow/a_test.py", True),
        ("tests/conftest.py", False),
        ("tests/helpers.py", False),
        ("tests/latest.py", False),
        ("tests/test_a.json", False),
        ("src/test_a.py", False),
        ("tests.py", False),
        ("../tests/test_a.py", False),
        ("/tests/test_a.py", False),
        ("-x/tests/test_a.py", False),
        ("tests/test_a.py\n", False),
        ("tests/test_[a].py", False),
    ],
)
def test_a_test_file_is_a_named_python_file_under_a_tests_directory(path: str, expected: bool) -> None:
    assert is_test_file_path(path) is expected


ATTRIBUTES = """\
from types import SimpleNamespace

from src.store import Store, settings, title_of


def _check_title(found, expected):
    assert found == expected


def test_local_object(stored):
    case = SimpleNamespace()
    case.given = {"name": "a"}
    case.wanted = "of a local object"
    assert title_of(case.given) == case.wanted
    row = SimpleNamespace()
    row.title = "handed on"
    assert title_of(row) == row.title
    store = Store()
    store.limit = 3
    store.add(1)
    assert len(store.rows) == store.limit
    stored.size = 5
    assert title_of({}) == stored.size
    settings.depth = 7
    assert title_of({}) == settings.depth


class TestAttributes:
    def setup_method(self):
        self.prepared = "set in set-up"
        self.row = {"name": "b"}
        self.found = title_of({"name": "c"})

    def _check_shared(self, found):
        assert found == self.shared

    def test_own_values(self):
        self.expected = "set in the test"
        self.given = {"name": "d"}
        assert title_of(self.given) == self.expected
        assert title_of(self.row) == self.prepared
        assert self.found == title_of({})

    def test_items(self):
        self.listed = {"title": "in a row"}
        self.listed["size"] = "put in later"
        self.parts = []
        self.parts.append("appended")
        assert title_of({}) == self.listed
        assert title_of({}) == self.parts

    def test_helpers(self):
        self.shared = "read by a method"
        self._check_shared(title_of({}))
        self.passed = "given to a helper"
        _check_title(title_of({}), self.passed)

    def test_input(self):
        self.name = "also an input"
        assert title_of({"name": self.name}) == self.name
"""
EXPECTED_ON_AN_ATTRIBUTE = [
    *("of a local object", "set in set-up", "set in the test", "in a row", "put in later", "appended"),
    *("read by a method", "given to a helper"),
]
INPUT_ON_AN_ATTRIBUTE: dict[str, Repair] = {
    "row-of-a-local-object": ('{"name": "a"}', '{"title": "a"}'),
    "row-of-the-set-up": ('{"name": "b"}', '{"title": "b"}'),
    "argument-behind-a-result": ('{"name": "c"}', '{"title": "c"}'),
    "row-of-the-test": ('{"name": "d"}', '{"title": "d"}'),
    "value-that-is-also-an-input": ("also an input", "title"),
    "attribute-of-an-object-that-is-handed-on": ("handed on", "title"),
    "attribute-of-an-object-with-a-called-method": ("store.limit = 3", "store.limit = 4"),
    "attribute-of-a-fixture": ("stored.size = 5", "stored.size = 6"),
    "attribute-of-an-imported-object": ("settings.depth = 7", "settings.depth = 8"),
}


@pytest.mark.parametrize("expected", EXPECTED_ON_AN_ATTRIBUTE)
def test_a_changed_expected_value_on_an_attribute_is_refused(expected: str) -> None:
    found = weakenings(ast.parse(ATTRIBUTES), ast.parse(_repaired((expected, "other"), ATTRIBUTES)))

    assert {weakening.rule for weakening in found} == {CONSTANT_RULE}


@pytest.mark.parametrize("repair", INPUT_ON_AN_ATTRIBUTE.values(), ids=INPUT_ON_AN_ATTRIBUTE)
def test_changed_input_on_an_attribute_breaks_no_rule(repair: Repair) -> None:
    assert weakenings(ast.parse(ATTRIBUTES), ast.parse(_repaired(repair, ATTRIBUTES))) == []


RAISED_CHECKS = """\
import pytest

from src.store import Store, load, title_of


def _refuse_call(*args):
    raise AssertionError("no call may come here")


def _require_title(row):
    if not title_of(row):
        raise AssertionError("a row needs a title")


def test_refused_table(monkeypatch):
    def fake_read(path):
        raise AssertionError("nothing is read")

    monkeypatch.setattr("src.store.read", fake_read)
    monkeypatch.setattr("src.store.write", _refuse_call)
    try:
        load({"name": "a"})
    except ValueError:
        pass
    else:
        raise AssertionError("a malformed table must be refused")


def test_wanted_title():
    given = {"name": "b"}
    wanted = "only compared"
    if title_of(given) != wanted:
        raise AssertionError
    _require_title({"name": "c"})


def test_raising_block():
    with pytest.raises(AssertionError):
        load({"name": "d"})
"""
ELSE_BRANCH = """\
    else:
        raise AssertionError("a malformed table must be refused")
"""
WEAKENED_RAISES: dict[str, tuple[Repair, str]] = {
    "raise": (('raise AssertionError("a malformed table must be refused")', "pass"), CHECK_RULE),
    "branch-of-the-raise": ((ELSE_BRANCH, ""), CHECK_RULE),
    "error-type-before-the-raise": (("except ValueError", "except Exception"), CHECK_RULE),
    "condition": (("!= wanted", "== wanted"), CHECK_RULE),
    "expected-value-in-the-condition": (("only compared", "other"), CONSTANT_RULE),
    "condition-in-a-called-function": (("if not title_of(row)", "if title_of(row) is None"), CHECK_RULE),
    "raise-added-to-a-raises-block": (
        ('load({"name": "d"})', 'load({"name": "d"})\n        raise AssertionError'),
        STOP_RULE,
    ),
}
FREE_AROUND_RAISES: dict[str, Repair] = {
    "input-row": ('load({"name": "a"})', 'load({"title": "a"})'),
    "row-in-the-condition": ('{"name": "b"}', '{"title": "b"}'),
    "row-of-a-called-function": ('{"name": "c"}', '{"title": "c"}'),
    "nested-fake": ('raise AssertionError("nothing is read")', 'return ""'),
    "fake-of-the-module": ('raise AssertionError("no call may come here")', "return None"),
}


@pytest.mark.parametrize(("repair", "rule"), WEAKENED_RAISES.values(), ids=WEAKENED_RAISES)
def test_a_weakened_raise_of_an_assertion_error_is_refused(repair: Repair, rule: str) -> None:
    found = weakenings(ast.parse(RAISED_CHECKS), ast.parse(_repaired(repair, RAISED_CHECKS)))

    assert rule in {weakening.rule for weakening in found}


@pytest.mark.parametrize("repair", FREE_AROUND_RAISES.values(), ids=FREE_AROUND_RAISES)
def test_changed_set_up_around_a_raised_check_breaks_no_rule(repair: Repair) -> None:
    assert weakenings(ast.parse(RAISED_CHECKS), ast.parse(_repaired(repair, RAISED_CHECKS))) == []


RETURNED_VALUES = """\
import pytest

from src.store import Store, load, title_of

MODULE_TITLE = "from a constant"


def _title():
    return "compared at once"


def _local_title():
    wanted = "through a local"
    return wanted


def _outer_title():
    return _inner_title()


def _inner_title():
    return "from an inner function"


def _constant_title():
    return MODULE_TITLE


def _row():
    return {"name": "input row"}


def _loaded():
    return load({"name": "loaded row"})


def _shared():
    return "input and expected"


def _helper_title():
    return "given to a helper"


def _keyword_title():
    return "given by keyword"


def _check_title(found, expected):
    assert found == expected


@pytest.fixture
def wanted():
    return "from a fixture"


class TestReturned:
    def _expected(self):
        return "from a method"

    def test_method(self):
        assert title_of(_row()) == self._expected()


def test_returned(store, wanted):
    assert title_of(_row()) == _title()
    expected = _local_title()
    assert title_of(_row()) == expected
    assert title_of(_row()) == _outer_title()
    assert title_of(_row()) == _constant_title()
    _check_title(title_of(_row()), _helper_title())
    store.save.assert_called_with(title=_keyword_title())
    assert _loaded() == {}
    assert title_of({"name": _shared()}) == _shared()
    assert title_of(_row()) == wanted
"""
RETURNED_EXPECTED_VALUES = [
    *("compared at once", "through a local", "from an inner function", "from a constant", "given to a helper"),
    *("given by keyword", "from a method"),
]
RETURNED_INPUT: dict[str, Repair] = {
    "row": ('{"name": "input row"}', '{"title": "input row"}'),
    "row-of-a-result": ('{"name": "loaded row"}', '{"title": "loaded row"}'),
    "value-that-is-also-an-input": ("input and expected", "title"),
    "value-of-a-fixture": ("from a fixture", "title"),
}


@pytest.mark.parametrize("expected", RETURNED_EXPECTED_VALUES)
def test_a_changed_expected_value_that_a_function_returns_is_refused(expected: str) -> None:
    found = weakenings(ast.parse(RETURNED_VALUES), ast.parse(_repaired((expected, "other"), RETURNED_VALUES)))

    assert {weakening.rule for weakening in found} == {CONSTANT_RULE}


def test_an_expected_value_replaced_by_the_result_under_test_is_refused() -> None:
    repair = ('return "compared at once"', "return title_of(_row())")
    found = weakenings(ast.parse(RETURNED_VALUES), ast.parse(_repaired(repair, RETURNED_VALUES)))

    assert {weakening.rule for weakening in found} == {CONSTANT_RULE}


@pytest.mark.parametrize("repair", RETURNED_INPUT.values(), ids=RETURNED_INPUT)
def test_changed_input_that_a_function_returns_breaks_no_rule(repair: Repair) -> None:
    assert weakenings(ast.parse(RETURNED_VALUES), ast.parse(_repaired(repair, RETURNED_VALUES))) == []


def test_a_moved_patch_target_of_a_recording_lambda_breaks_no_rule() -> None:
    source = """\
def test_recorded(monkeypatch, store):
    calls = []
    monkeypatch.setattr(store, "read", lambda path: calls.append(path))
    store.load()
    assert calls == ["a"]
"""
    assert weakenings(ast.parse(source), ast.parse(_repaired(('"read"', '"fetch"'), source))) == []
