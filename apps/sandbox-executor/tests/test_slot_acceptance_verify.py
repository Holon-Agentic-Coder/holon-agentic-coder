from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow.github.issues import GitHubIssues
from sandbox_executor.orchestration.card_moves import COLUMN_IN_PROGRESS, COLUMN_IN_REVIEW
from sandbox_executor.orchestration.slot_lifecycle import READY_TO_MERGE_HEADING
from sandbox_executor.slot_acceptance_signals import AcceptanceVerificationError
from sandbox_executor.slot_acceptance_verify import verify_and_promote_acceptance

_PRE_CAL_SHA = "1111aaaa2222bbbb"
_HEAD_SHA = "9999cccc8888dddd"
_CAL_PATH = "plans/I-1798876822/P-1798876877_calibration.md"
_CODE_PATH = "apps/sandbox-executor/src/sandbox_executor/example.py"
_CONSENSUS_APPROVED_BODY = (
    "## \u2705 Ensemble Consensus Review \u2014 APPROVED (2/2)\n\n"
    "- **Ensemble Consensus Verdict**: `APPROVED`\n"
    f"- **Evaluated Commit**: `{_PRE_CAL_SHA}`\n"
)


def _real_pr_diff(evaluated_sha: str | None = _PRE_CAL_SHA) -> str:
    cal_lines = f"diff --git a/{_CAL_PATH} b/{_CAL_PATH}\nnew file mode 100644\n+# Calibration Report\n" + (
        f"+- **Evaluated Commit SHA:** `{evaluated_sha}`\n" if evaluated_sha is not None else "+No sha\n"
    )
    return f"diff --git a/{_CODE_PATH} b/{_CODE_PATH}\n+VALUE = 1\n{cal_lines}"


def _real_pr(
    *,
    head_sha: str = _HEAD_SHA,
    reviews: list[dict[str, Any]] | None = None,
    review_decision: str = "",
    comments: list[dict[str, Any]] | None = None,
    files: list[dict[str, str]] | None = None,
    checks: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "number": 2434,
        "state": "OPEN",
        "isDraft": True,
        "headRefOid": head_sha,
        "statusCheckRollup": checks
        if checks is not None
        else [{"name": "ci/tests", "status": "COMPLETED", "conclusion": "SUCCESS", "commit": {"oid": head_sha}}],
        "reviews": reviews
        if reviews is not None
        else [
            {
                "author": {"login": "holon-bot"},
                "state": "COMMENTED",
                "body": _CONSENSUS_APPROVED_BODY,
                "commit": {"oid": _PRE_CAL_SHA},
                "submittedAt": "2027-01-01T10:00:00Z",
            }
        ],
        "reviewDecision": review_decision,
        "comments": comments if comments is not None else [],
        "files": files if files is not None else [{"path": _CODE_PATH}, {"path": _CAL_PATH}],
    }


def _board(column: str | None = COLUMN_IN_PROGRESS) -> dict[str, Any]:
    field_val = {"name": column} if column is not None else None
    options = [
        {"id": "opt-ready", "name": "Ready"},
        {"id": "opt-progress", "name": COLUMN_IN_PROGRESS},
        {"id": "opt-review", "name": COLUMN_IN_REVIEW},
        {"id": "opt-done", "name": "Done"},
    ]
    return {
        "data": {
            "repository": {
                "issue": {
                    "projectItems": {
                        "nodes": [{"id": "item-1", "project": {"number": 2}, "fieldValueByName": field_val}]
                    }
                },
                "owner": {"projectV2": {"id": "project-1", "field": {"id": "field-1", "options": options}}},
            }
        }
    }


@dataclass
class _StubGh:
    pr_view: dict[str, Any] = field(default_factory=_real_pr)
    pr_diff: str = field(default_factory=_real_pr_diff)
    compare_files: list[dict[str, str]] = field(
        default_factory=lambda: [
            {"filename": _CAL_PATH},
            {"filename": "holon-knowledge/ledger/executions.jsonl"},
        ]
    )
    compare_status: str = "ahead"
    fail_compare: bool = False
    board: dict[str, Any] = field(default_factory=_board)
    calls: list[list[str]] = field(default_factory=list)

    def _dispatch(self, argv: list[str]) -> tuple[int, str, str]:
        cmd = tuple(argv[1:3])
        if cmd == ("api", "graphql"):
            if any(arg.startswith("query=mutation") for arg in argv):
                return (
                    0,
                    json.dumps({"data": {"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": "item-1"}}}}),
                    "",
                )
            return 0, json.dumps(self.board), ""
        if argv[1] == "api" and "/compare/" in argv[2]:
            if self.fail_compare:
                return 1, "", "compare failed"
            return 0, json.dumps({"status": self.compare_status, "files": self.compare_files}), ""
        answers: dict[tuple[str, ...], tuple[int, str, str]] = {
            ("pr", "list"): (
                0,
                json.dumps(
                    [
                        {
                            "number": 2434,
                            "state": "OPEN",
                            "isDraft": True,
                            "headRefOid": _HEAD_SHA,
                            "title": "Fix #4242",
                            "body": "Closes #4242",
                            "closingIssuesReferences": [{"number": 4242}],
                        }
                    ]
                ),
                "",
            ),
            ("pr", "view"): (0, json.dumps(self.pr_view), ""),
            ("pr", "diff"): (0, self.pr_diff, ""),
            ("pr", "ready"): (0, "", ""),
            ("pr", "comment"): (0, "", ""),
            ("repo", "view"): (0, json.dumps({"owner": {"login": "owner"}, "name": "repo"}), ""),
        }
        return answers.get(cmd, (1, "", f"unexpected command: {argv}"))

    def __call__(self, argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        rc, out, err = self._dispatch(argv)
        return subprocess.CompletedProcess(argv, rc, out, err)


def _mutating_calls(gh: _StubGh) -> list[list[str]]:
    return [
        argv
        for argv in gh.calls
        if argv[1:3] in (["pr", "ready"], ["pr", "comment"])
        or (argv[1:3] == ["api", "graphql"] and any(a.startswith("query=mutation") for a in argv))
    ]


def _verify(tmp_path: Path, gh: _StubGh, job: dict[str, Any] | None = None) -> str:
    issues = GitHubIssues(str(tmp_path), run=gh, which=lambda _name: "/usr/bin/gh")
    return verify_and_promote_acceptance(4242, (f"update `{_CODE_PATH}`",), job or {"payload": {}}, issues)


def test_real_finished_holon_pr_shape_verifies_promotes_and_moves_in_review(tmp_path: Path) -> None:
    gh = _StubGh()
    detail = _verify(tmp_path, gh)
    assert _HEAD_SHA in detail
    assert COLUMN_IN_REVIEW in detail
    (pr_list_call,) = [argv for argv in gh.calls if argv[1:3] == ["pr", "list"]]
    assert "--limit" in pr_list_call
    assert ["gh", "pr", "ready", "2434"] in gh.calls
    (comment_call,) = [argv for argv in gh.calls if argv[1:3] == ["pr", "comment"]]
    body = comment_call[comment_call.index("--body") + 1]
    assert READY_TO_MERGE_HEADING in body and _HEAD_SHA in body
    assert any(a == "option=opt-review" for argv in _mutating_calls(gh) for a in argv)


@pytest.mark.parametrize(
    ("reviews", "decision", "comments", "expected"),
    [
        (
            [{"author": {"login": "rev"}, "state": "CHANGES_REQUESTED", "commit": {"oid": _HEAD_SHA}}],
            "CHANGES_REQUESTED",
            [],
            "changes requested",
        ),
        (
            [
                {
                    "author": {"login": "holon-bot"},
                    "state": "COMMENTED",
                    "body": "## Ensemble Consensus Review \u2014 CHANGES REQUESTED\n- **Ensemble Consensus Verdict**: `CHANGES_REQUESTED`",
                    "commit": {"oid": _PRE_CAL_SHA},
                }
            ],
            "",
            [],
            "changes requested",
        ),
        (
            [
                {
                    "author": {"login": "holon-bot"},
                    "state": "COMMENTED",
                    "body": "## Ensemble Consensus Review \u2014 APPROVED (PENDING CI)",
                    "commit": {"oid": _PRE_CAL_SHA},
                }
            ],
            "",
            [],
            "lacks review approval",
        ),
        (
            [
                {
                    "author": {"login": "holon-bot"},
                    "state": "COMMENTED",
                    "body": _CONSENSUS_APPROVED_BODY,
                    "commit": {"oid": _PRE_CAL_SHA},
                    "submittedAt": "2027-01-01T10:00:00Z",
                }
            ],
            "",
            [
                {
                    "body": "## \u26a0\ufe0f Ensemble Consensus Approval withdrawn\n<!-- holon-consensus-withdrawn:abc -->",
                    "createdAt": "2027-01-01T10:05:00Z",
                }
            ],
            "withdrawn",
        ),
        (
            [
                {
                    "author": {"login": "holon-bot"},
                    "state": "COMMENTED",
                    "body": _CONSENSUS_APPROVED_BODY,
                    "commit": {"oid": _PRE_CAL_SHA},
                    "submittedAt": "2027-01-01T10:00:00Z",
                }
            ],
            "",
            [
                {
                    "body": "## \u26a0\ufe0f Ensemble Consensus Approval no longer stands\n<!-- holon-approval-invalidated:1 -->",
                    "createdAt": "2027-01-01T10:05:00Z",
                }
            ],
            "withdrawn",
        ),
        (
            [
                {"author": {"login": "rev"}, "state": "APPROVED", "commit": {"oid": _HEAD_SHA}},
                {"author": {"login": "rev"}, "state": "DISMISSED", "commit": {"oid": _HEAD_SHA}},
            ],
            "",
            [],
            "withdrawn",
        ),
    ],
)
def test_consensus_review_refusal_cases_fail_closed_without_mutating_github(
    tmp_path: Path,
    reviews: list[dict[str, Any]],
    decision: str,
    comments: list[dict[str, Any]],
    expected: str,
) -> None:
    gh = _StubGh(pr_view=_real_pr(reviews=reviews, review_decision=decision, comments=comments))
    with pytest.raises(AcceptanceVerificationError, match=expected):
        _verify(tmp_path, gh)
    assert _mutating_calls(gh) == []


def test_non_bookkeeping_code_commit_after_review_is_refused(tmp_path: Path) -> None:
    gh = _StubGh(compare_files=[{"filename": "apps/sandbox-executor/src/sandbox_executor/foo.py"}])
    with pytest.raises(AcceptanceVerificationError, match="non-bookkeeping code commits"):
        _verify(tmp_path, gh)
    assert _mutating_calls(gh) == []


def test_unreadable_compare_after_review_fails_closed(tmp_path: Path) -> None:
    gh = _StubGh(fail_compare=True)
    with pytest.raises(AcceptanceVerificationError, match="could not read compare"):
        _verify(tmp_path, gh)
    assert _mutating_calls(gh) == []


def test_missing_calibration_markdown_is_refused_even_with_legacy_check_and_comment(tmp_path: Path) -> None:
    pr = _real_pr(
        files=[{"path": _CODE_PATH}],
        checks=[
            {"name": "ci/tests", "status": "COMPLETED", "conclusion": "SUCCESS", "commit": {"oid": _HEAD_SHA}},
            {"name": "calibration", "status": "COMPLETED", "conclusion": "SUCCESS", "commit": {"oid": _HEAD_SHA}},
        ],
        comments=[{"body": f"Calibration complete at `{_HEAD_SHA}`"}],
    )
    gh = _StubGh(pr_view=pr, pr_diff=f"diff --git a/{_CODE_PATH} b/{_CODE_PATH}\n+VALUE = 1\n")
    with pytest.raises(AcceptanceVerificationError, match="lacks committed plans"):
        _verify(tmp_path, gh)
    assert _mutating_calls(gh) == []


def test_calibration_markdown_missing_evaluated_sha_is_refused(tmp_path: Path) -> None:
    gh = _StubGh(pr_diff=_real_pr_diff(evaluated_sha=None))
    with pytest.raises(AcceptanceVerificationError, match="lacks Evaluated Commit SHA"):
        _verify(tmp_path, gh)
    assert _mutating_calls(gh) == []


def test_non_bookkeeping_code_commit_after_calibration_is_refused(tmp_path: Path) -> None:
    pr = _real_pr(
        reviews=[{"author": {"login": "rev"}, "state": "APPROVED", "commit": {"oid": _HEAD_SHA}}],
        review_decision="APPROVED",
    )
    gh = _StubGh(pr_view=pr, compare_files=[{"filename": "apps/sandbox-executor/src/sandbox_executor/bar.py"}])
    with pytest.raises(AcceptanceVerificationError, match="non-bookkeeping code commits"):
        _verify(tmp_path, gh)
    assert _mutating_calls(gh) == []


def test_unreadable_compare_after_calibration_fails_closed(tmp_path: Path) -> None:
    pr = _real_pr(
        reviews=[{"author": {"login": "rev"}, "state": "APPROVED", "commit": {"oid": _HEAD_SHA}}],
        review_decision="APPROVED",
    )
    gh = _StubGh(pr_view=pr, fail_compare=True)
    with pytest.raises(AcceptanceVerificationError, match="could not read compare"):
        _verify(tmp_path, gh)
    assert _mutating_calls(gh) == []


@pytest.mark.parametrize("column", ["Ready", COLUMN_IN_REVIEW, "Done", None])
def test_move_card_in_review_refuses_when_card_is_not_in_progress(tmp_path: Path, column: str | None) -> None:
    gh = _StubGh(board=_board(column))
    with pytest.raises(AcceptanceVerificationError, match=f"not {COLUMN_IN_PROGRESS}"):
        _verify(tmp_path, gh)
    mutations = [
        argv
        for argv in gh.calls
        if argv[1:3] == ["api", "graphql"] and any(a.startswith("query=mutation") for a in argv)
    ]
    assert mutations == []


def test_negated_ready_comment_does_not_suppress_posting_real_ready_comment(tmp_path: Path) -> None:
    gh = _StubGh(pr_view=_real_pr(comments=[{"body": f"not {READY_TO_MERGE_HEADING} at {_HEAD_SHA}"}]))
    _verify(tmp_path, gh)
    comment_calls = [argv for argv in gh.calls if argv[1:3] == ["pr", "comment"]]
    assert len(comment_calls) == 1
