from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from sandbox_executor.flow import run_review_loop
from sandbox_executor.flow.review.iteration_history import collect_iteration_history
from sandbox_executor.review_ensemble import (
    ParsedTrailer,
    ReviewCounts,
    ReviewerResult,
    ReviewerVerdict,
    ReviewFinding,
    reviewer_report_rel,
)
from sandbox_executor.review_report import FindingDisposition

from tests.review_fakes import FakeEnsemble, clean_reviewer, objecting_reviewer
from tests.test_review_dispatch import EXEC_TARGET
from tests.test_review_loop import _ensemble_ctx, _LoopStubs, _rows

FIX_SHA_1 = "11223344556677889900aabbccddeeff00112233"
FIX_SHA_2 = "aabbccddeeff00112233445566778899aabbccdd"


def _two_finding_reviewer(index: int = 1) -> ReviewerResult:
    findings = (
        ReviewFinding("important", "src/app.py", 12, "Missing null guard on input."),
        ReviewFinding("nit", "src/utils.py", 44, "Unneeded alias."),
    )
    parsed = ParsedTrailer(ReviewerVerdict.CHANGES_REQUESTED, ReviewCounts(important=1, nit=1), findings)
    return ReviewerResult.completed(index, "fake-agent", "fake-model", reviewer_report_rel(1, index), "report", parsed)


def _iter_ensemble(per_iteration: list[list[ReviewerResult]]) -> FakeEnsemble:
    calls = {"count": 0}

    def _select(_size: int) -> list[ReviewerResult]:
        idx = min(calls["count"], len(per_iteration) - 1)
        calls["count"] += 1
        return per_iteration[idx]

    return FakeEnsemble(_select)


def _write_jsonl(path: Path, lines: list[str | dict[str, Any]]) -> None:
    rendered = [item if isinstance(item, str) else json.dumps(item) for item in lines]
    path.write_text("\n".join(rendered) + "\n", encoding="utf-8")


def test_two_iteration_approval_includes_prior_iteration_history(tmp_path: Path) -> None:
    ensemble = _iter_ensemble(
        [
            [_two_finding_reviewer(1), clean_reviewer(2), clean_reviewer(3)],
            [clean_reviewer(1), clean_reviewer(2), clean_reviewer(3)],
        ]
    )
    ctx = _ensemble_ctx(tmp_path)
    with _LoopStubs() as stubs:

        def resolver(target, iteration, findings, action_ids, rejected_findings):
            del action_ids, rejected_findings
            if iteration == 1:
                stubs.github.head_sha = FIX_SHA_1
                return {
                    "dispositions": [
                        {"id": findings[0].id, "disposition": "applied"},
                        {
                            "id": findings[1].id,
                            "disposition": "rejected",
                            "rejection_reason": "inaccurate",
                            "evidence": "Alias is exported publicly.",
                        },
                    ],
                    "head_sha": FIX_SHA_1,
                    "pushed": True,
                }
            return {"dispositions": [], "head_sha": target.head_sha, "pushed": False}

        res = run_review_loop(
            ctx,
            target=EXEC_TARGET,
            max_iterations=2,
            ensemble_size=3,
            run_ensemble_fn=ensemble,
            run_resolver_fn=resolver,
        )

    assert res["consensus"]["approved"] is True
    assert len(ensemble.calls) == 2
    assert len(stubs.posts()) == 1
    assert len(_rows(tmp_path, "ACT-POST")) == 1
    ((_, _, body),) = stubs.posts()
    assert "### Prior Iteration History" in body
    assert "#### Iteration 1" in body
    assert "FIND-R1-001-01" in body
    assert "src/app.py:12" in body
    assert "Missing null guard on input." in body
    assert f"applied (`{FIX_SHA_1[:8]}`)" in body
    assert "FIND-R1-001-02" in body
    assert "src/utils.py:44" in body
    assert "Unneeded alias." in body
    assert "rejected (inaccurate)" in body


def test_two_iteration_budget_exhaustion_includes_prior_iteration_history_and_posts_once(tmp_path: Path) -> None:
    ensemble = _iter_ensemble([[_two_finding_reviewer()], [objecting_reviewer(1, severity="important")]])

    def resolver(target, iteration, findings, action_ids, rejected_findings):
        del action_ids, rejected_findings
        if iteration == 1:
            return {
                "dispositions": [
                    {"id": findings[0].id, "disposition": "applied"},
                    {
                        "id": findings[1].id,
                        "disposition": "rejected",
                        "rejection_reason": "out of scope",
                    },
                ],
                "head_sha": FIX_SHA_2,
                "pushed": True,
            }
        return {"dispositions": [], "head_sha": target.head_sha, "pushed": False}

    ctx = _ensemble_ctx(tmp_path)
    with _LoopStubs() as stubs:
        res = run_review_loop(
            ctx,
            target=EXEC_TARGET,
            max_iterations=2,
            ensemble_size=1,
            run_ensemble_fn=ensemble,
            run_resolver_fn=resolver,
        )

    assert res["consensus"]["approved"] is False
    assert len(ensemble.calls) == 2
    assert len(stubs.posts()) == 1
    assert len(_rows(tmp_path, "ACT-POST")) == 1
    ((_, flag, body),) = stubs.posts()
    assert flag == "--comment"
    assert "**Ensemble Consensus Verdict**: `CHANGES_REQUESTED`" in body
    assert "### Prior Iteration History" in body
    assert "#### Iteration 1" in body
    assert f"applied (`{FIX_SHA_2[:8]}`)" in body
    assert "rejected (out of scope)" in body


def test_collect_iteration_history_short_circuits_and_handles_missing_file(tmp_path: Path) -> None:
    missing = tmp_path / "missing.jsonl"
    assert collect_iteration_history(missing, EXEC_TARGET, 1) == []
    assert collect_iteration_history(missing, EXEC_TARGET, 2) == []


def test_collect_iteration_history_filters_and_handles_malformed_and_legacy_rows(tmp_path: Path) -> None:
    ledger = tmp_path / "executions.jsonl"
    _write_jsonl(
        ledger,
        [
            "",
            "{not valid json",
            json.dumps(["not", "a", "dict"]),
            {
                "action_id": "ACT-FIND-OTHER",
                "entry_type": "action",
                "action_origin": "pr_review",
                "target": "other-branch",
                "review_iteration": 1,
                "review_severity": "critical",
                "review_finding_ids": ["FIND-OTHER-1"],
                "error_context": "Unrelated target finding",
            },
            {
                "action_id": "ACT-FIND-CURR",
                "entry_type": "action",
                "action_origin": "pr_review",
                "target": EXEC_TARGET,
                "review_iteration": 2,
                "review_severity": "important",
                "review_finding_ids": ["FIND-R1-002-01"],
                "error_context": "Current iteration finding must be excluded",
            },
            {
                "action_id": "ACT-FIND-LEGACY",
                "entry_type": "action",
                "action_origin": "pr_review",
                "target": EXEC_TARGET,
                "review_iteration": 1,
                "review_severity": "important",
                "review_finding_ids": ["FIND-CI-001"],
                "labels": ["review", "finding", "iteration-1"],
                "error_context": "Legacy finding without file or line",
            },
        ],
    )

    history = collect_iteration_history(ledger, EXEC_TARGET, 2)

    assert len(history) == 1
    assert history[0]["iteration"] == 1
    (entry,) = history[0]["findings"]
    assert entry == {
        "id": "FIND-CI-001",
        "severity": "important",
        "path": "",
        "line": None,
        "summary": "Legacy finding without file or line",
        "disposition": "open",
    }


def test_collect_iteration_history_matches_dispositions_with_different_ids_and_deduplicates(tmp_path: Path) -> None:
    ledger = tmp_path / "executions.jsonl"
    _write_jsonl(
        ledger,
        [
            {
                "action_id": "ACT-FIND-1",
                "entry_type": "action",
                "action_origin": "pr_review",
                "target": EXEC_TARGET,
                "review_iteration": 1,
                "review_severity": "important",
                "review_finding_ids": ["FIND-R1-001-01"],
                "review_file": "src/a.py",
                "review_line": 10,
                "error_context": "Drop error in handler",
            },
            {
                "action_id": "ACT-FIND-1-DUP",
                "entry_type": "action",
                "action_origin": "pr_review",
                "target": EXEC_TARGET,
                "review_iteration": 1,
                "review_severity": "important",
                "review_finding_ids": ["FIND-R2-001-01"],
                "review_file": "src/a.py",
                "review_line": 10,
                "error_context": "Drop error in handler",
            },
            {
                "action_id": "ACT-FIND-2",
                "entry_type": "action",
                "action_origin": "pr_review",
                "target": EXEC_TARGET,
                "review_iteration": 1,
                "review_severity": "nit",
                "review_finding_ids": ["FIND-R1-001-02"],
                "review_file": "src/b.py",
                "review_line": 22,
                "error_context": "Rename helper",
            },
            {
                "action_id": "ACT-FIND-3",
                "entry_type": "action",
                "action_origin": "pr_review",
                "target": EXEC_TARGET,
                "review_iteration": 2,
                "review_severity": "critical",
                "review_finding_ids": ["FIND-R1-002-01"],
                "review_file": "src/c.py",
                "review_line": 5,
                "error_context": "Leaked handle",
            },
            {
                "action_id": "ACT-RES-3",
                "entry_type": "action",
                "action_origin": "pr_review",
                "target": EXEC_TARGET,
                "review_iteration": 2,
                "review_finding_ids": ["R1-F9"],
                "review_disposition": "rejected",
                "rejection_reason": "not diff-grounded",
                "introduced_by_action_id": "ACT-FIND-3",
            },
        ],
    )
    dispositions = [
        FindingDisposition(
            id="R1-F1",
            severity="important",
            path="src/a.py",
            line=10,
            summary="Drop error in handler",
            disposition="applied",
            commit_sha=FIX_SHA_1,
            introduced_by_action_id="ACT-FIND-1",
        ),
        FindingDisposition(
            id="R1-F2",
            severity="nit",
            path="src/b.py",
            line=22,
            summary="Rename helper",
            disposition="rejected",
            rejection_reason="inaccurate",
            evidence="Matches public API.",
        ),
    ]

    history = collect_iteration_history(ledger, EXEC_TARGET, 3, dispositions)

    assert [item["iteration"] for item in history] == [1, 2]
    assert len(history[0]["findings"]) == 2
    assert history[0]["findings"][0]["id"] == "FIND-R1-001-01"
    assert history[0]["findings"][0]["disposition"] == "applied"
    assert history[0]["findings"][0]["commit_sha"] == FIX_SHA_1
    assert history[0]["findings"][1]["id"] == "FIND-R1-001-02"
    assert history[0]["findings"][1]["disposition"] == "rejected"
    assert history[0]["findings"][1]["rejection_reason"] == "inaccurate"
    assert history[0]["findings"][1]["evidence"] == "Matches public API."
    assert history[1]["findings"][0]["id"] == "FIND-R1-002-01"
    assert history[1]["findings"][0]["disposition"] == "rejected"
    assert history[1]["findings"][0]["rejection_reason"] == "not diff-grounded"
