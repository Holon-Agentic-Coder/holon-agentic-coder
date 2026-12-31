from __future__ import annotations

import pytest
from sandbox_executor.acceptance_contract import MET, CriterionVerdict, normalised_criterion
from sandbox_executor.flow.issue_criteria import is_superseded
from sandbox_executor.flow.review.acceptance_gate_rules import (
    RECORDED_MET_REASON,
    PullRequestEvidence,
    evaluate_boxes,
)


def _evaluate(criterion: str, changed_paths: tuple[str, ...]) -> dict[str, object]:
    verdict = CriterionVerdict(criterion, MET, "ok", changed_paths)
    evidence = PullRequestEvidence(
        changed_paths=changed_paths,
        ci_green=True,
        recorded={normalised_criterion(criterion): verdict},
        path_exists_at_head=lambda path: path in changed_paths,
        file_exists_at_head=lambda path: path in changed_paths,
    )
    box = {"source": "body", "comment_id": None, "line_index": 0, "checked": False, "text": criterion}
    [result] = evaluate_boxes([box], evidence, {})
    return result


def test_bracketed_prose_paths_are_read_without_the_bracket() -> None:
    criterion = "Update [src/other.py and src/b.py]"

    both = _evaluate(criterion, ("src/other.py", "src/b.py"))
    assert both["met"] is True
    assert both["reason"] == RECORDED_MET_REASON

    missing_first = _evaluate(criterion, ("src/b.py",))
    assert missing_first["met"] is False
    assert missing_first["reason"] == "open for a person: src/other.py"

    missing_last = _evaluate(criterion, ("src/other.py",))
    assert missing_last["met"] is False
    assert missing_last["reason"] == "open for a person: src/b.py"


@pytest.mark.parametrize(
    ("criterion", "present", "missing"),
    [
        ("Update [src/a.py, src/b.py]", ("src/b.py",), "src/a.py"),
        ("Update [src/a.py, src/b.py]", ("src/a.py",), "src/b.py"),
        ("Update [src/a.py]", ("src/other.py",), "src/a.py"),
        ("Update ([src/a.py and src/b.py])", ("src/b.py",), "src/a.py"),
        ("Update ([src/a.py and src/b.py])", ("src/a.py",), "src/b.py"),
    ],
)
def test_bracketed_prose_never_keeps_a_bracket_in_a_reported_path(
    criterion: str, present: tuple[str, ...], missing: str
) -> None:
    unmet = _evaluate(criterion, present)
    assert unmet["met"] is False
    assert unmet["reason"] == f"open for a person: {missing}"

    met = _evaluate(criterion, (*present, missing))
    assert met["met"] is True
    assert met["reason"] == RECORDED_MET_REASON


@pytest.mark.parametrize(
    ("criterion", "present", "missing"),
    [
        ("Update src/[id]/page.py", ("src/b.py",), "src/[id]/page.py"),
        ("Update [id]/page.py", ("src/b.py",), "[id]/page.py"),
        ("Update [src/[id]/page.py and src/b.py]", ("src/b.py",), "src/[id]/page.py"),
        ("Update [src/[id]/page.py and src/b.py]", ("src/[id]/page.py",), "src/b.py"),
        ("Update [src/a.py and src/[id]/page.py]", ("src/a.py",), "src/[id]/page.py"),
        ("Update [[id]/page.py and src/b.py]", ("src/b.py",), "[id]/page.py"),
        ("Update [src/[id]/page.py]", ("src/b.py",), "src/[id]/page.py"),
    ],
)
def test_bracketed_path_segments_keep_their_brackets(
    criterion: str, present: tuple[str, ...], missing: str
) -> None:
    unmet = _evaluate(criterion, present)
    assert unmet["met"] is False
    assert unmet["reason"] == f"open for a person: {missing}"

    met = _evaluate(criterion, (*present, missing))
    assert met["met"] is True
    assert met["reason"] == RECORDED_MET_REASON


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("~~Old criterion~~ [superseded by #123]", True),
        ("~~Old criterion~~ [superseded by #123", True),
        ("~~Old criterion~~ (superseded by PR #123)", True),
        ("~~Old criterion~~ [not superseded]", False),
    ],
)
def test_superseded_criterion_reading_is_unchanged(text: str, expected: bool) -> None:
    assert is_superseded(text) is expected
