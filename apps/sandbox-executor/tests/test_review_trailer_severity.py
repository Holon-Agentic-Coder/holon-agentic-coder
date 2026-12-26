from __future__ import annotations

import json
from typing import Any

import pytest
from sandbox_executor.review_ensemble_trailer import parse_review_trailer, render_review_trailer
from sandbox_executor.review_ensemble_types import (
    TRAILER_CLOSE,
    TRAILER_OPEN,
    ReviewCounts,
    ReviewerVerdict,
    ReviewFinding,
    TrailerError,
)


def _wrap_trailer(payload: dict[str, Any]) -> str:
    return f"# Review\n\nSummary.\n\n{TRAILER_OPEN}\n{json.dumps(payload)}\n{TRAILER_CLOSE}\n"


def _finding(
    severity: Any,
    path: str = "src/app.py",
    line: int | None = 10,
    summary: str = "Fix issue.",
) -> dict[str, Any]:
    return {"severity": severity, "file": path, "line": line, "summary": summary}


@pytest.mark.parametrize(
    ("raw_severity", "expected_severity"),
    [
        ("Critical", "critical"),
        ("CRITICAL", "critical"),
        ("CrItIcAl", "critical"),
        ("  critical  ", "critical"),
        ("Important", "important"),
        ("IMPORTANT", "important"),
        ("ImPoRtAnT", "important"),
        ("  Important  ", "important"),
        ("Nit", "nit"),
        ("NIT", "nit"),
        ("nIt", "nit"),
        ("  NIT  ", "nit"),
    ],
)
def test_finding_severity_case_and_whitespace_normalized(raw_severity: str, expected_severity: str) -> None:
    counts_payload = {"critical": 0, "important": 0, "nit": 0}
    counts_payload[expected_severity] = 1
    payload = {
        "verdict": "CHANGES_REQUESTED",
        **counts_payload,
        "findings": [_finding(raw_severity)],
    }

    parsed = parse_review_trailer(_wrap_trailer(payload))

    assert parsed.verdict is ReviewerVerdict.CHANGES_REQUESTED
    assert parsed.counts == ReviewCounts(**counts_payload)
    assert parsed.findings == (ReviewFinding(expected_severity, "src/app.py", 10, "Fix issue."),)


def test_capitalised_findings_round_trip_render_and_reparse() -> None:
    payload = {
        "verdict": "CHANGES_REQUESTED",
        "critical": 1,
        "important": 1,
        "nit": 1,
        "findings": [
            _finding("CRITICAL", "src/a.py", 1, "Critical issue."),
            _finding("  Important ", "src/b.py", 2, "Important issue."),
            _finding("Nit", "src/c.py", None, "Nit issue."),
        ],
    }

    parsed = parse_review_trailer(_wrap_trailer(payload))
    rendered = render_review_trailer(parsed)
    reparsed = parse_review_trailer(rendered)

    expected_findings = (
        ReviewFinding("critical", "src/a.py", 1, "Critical issue."),
        ReviewFinding("important", "src/b.py", 2, "Important issue."),
        ReviewFinding("nit", "src/c.py", None, "Nit issue."),
    )
    assert parsed.findings == expected_findings
    assert reparsed == parsed
    assert reparsed.counts == ReviewCounts(critical=1, important=1, nit=1)


@pytest.mark.parametrize(
    ("verdict", "counts_payload", "raw_severity"),
    [
        ("CHANGES_REQUESTED", {"critical": 0, "important": 0, "nit": 0}, "Important"),
        ("CHANGES_REQUESTED", {"critical": 0, "important": 2, "nit": 0}, "Important"),
        ("CHANGES_REQUESTED", {"critical": 0, "important": 0, "nit": 1}, "Important"),
        ("APPROVED", {"critical": 0, "important": 1, "nit": 0}, "Important"),
        ("APPROVED", {"critical": 0, "important": 0, "nit": 0}, "Critical"),
    ],
)
def test_consistency_enforced_after_severity_normalization(
    verdict: str,
    counts_payload: dict[str, int],
    raw_severity: str,
) -> None:
    payload = {
        "verdict": verdict,
        **counts_payload,
        "findings": [_finding(raw_severity)],
    }

    with pytest.raises(TrailerError):
        parse_review_trailer(_wrap_trailer(payload))


@pytest.mark.parametrize(
    "bad_severity",
    [
        "Major",
        "minor",
        "nits",
        "importan t",
        "",
        "   ",
        None,
        1,
        ["important"],
        {"severity": "important"},
    ],
)
def test_invalid_finding_severity_rejected_with_name(bad_severity: Any) -> None:
    payload = {
        "verdict": "CHANGES_REQUESTED",
        "critical": 0,
        "important": 1,
        "nit": 0,
        "findings": [_finding(bad_severity)],
    }

    with pytest.raises(TrailerError) as exc_info:
        parse_review_trailer(_wrap_trailer(payload))

    assert repr(bad_severity) in str(exc_info.value)


@pytest.mark.parametrize(
    "bad_verdict",
    [
        "approved",
        "Approved",
        "changes_requested",
        " APPROVED ",
    ],
)
def test_verdict_parsing_remains_strict(bad_verdict: str) -> None:
    payload = {
        "verdict": bad_verdict,
        "critical": 0,
        "important": 0,
        "nit": 0,
        "findings": [],
    }

    with pytest.raises(TrailerError):
        parse_review_trailer(_wrap_trailer(payload))
