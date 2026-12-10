from __future__ import annotations

from typing import Any

import pytest
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.verdict import _ci_at_verdict_line
from sandbox_executor.flow.stages.review import _review_loop_with_step_down


def _stage_log_lines(monkeypatch: pytest.MonkeyPatch, ci_checks: dict[str, Any]) -> list[str]:
    loop_res = {"consensus": {"approved": True}, "reviewers": [], "ci_checks": ci_checks}
    monkeypatch.setattr("sandbox_executor.flow.stages.review.GitHubAdapter", lambda *_a, **_kw: object())
    monkeypatch.setattr("sandbox_executor.flow.stages.review._run_engine_review_loop", lambda *_a, **_kw: loop_res)
    monkeypatch.setattr(
        "sandbox_executor.flow.stages.review.hold_superseded_prs", lambda _ctx, _pr, *, github=None: None
    )
    ctx = FlowContext(target_worktree="/repo", execution_branch="feature/ci-at-verdict", token_reduce=False)
    _review_loop_with_step_down(ctx)
    return [entry.split("] ", 1)[1] for entry in ctx.logs]


def test_settled_ci_is_logged_after_the_accounting_line(monkeypatch: pytest.MonkeyPatch) -> None:
    ci_checks = {"total": 13, "passed": 13, "failed": 0, "pending": 0, "source": "github_cli"}

    assert _stage_log_lines(monkeypatch, ci_checks) == [
        "[Review Loop]  Review churn   : not recorded",
        "[Review Loop]  CI at verdict  : 13 total, 13 passed, 0 failed, 0 pending (github_cli)",
    ]


def test_unmeasured_ci_logs_its_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    ci_checks = {"measured": False, "reason": "approval carried over"}

    assert _stage_log_lines(monkeypatch, ci_checks)[-1] == (
        "[Review Loop]  CI at verdict  : not measured (approval carried over)"
    )


@pytest.mark.parametrize(
    ("loop_res", "expected"),
    [
        pytest.param({}, "  CI at verdict  : 0 total, 0 passed, 0 failed, 0 pending (unknown)", id="missing"),
        pytest.param(
            {"ci_checks": None}, "  CI at verdict  : 0 total, 0 passed, 0 failed, 0 pending (unknown)", id="none"
        ),
        pytest.param(
            {"ci_checks": {"measured": False}}, "  CI at verdict  : not measured (no reason recorded)", id="no-reason"
        ),
        pytest.param(
            {"ci_checks": {"total": 13, "passed": 1, "failed": 0, "pending": 11, "source": "github_cli"}},
            "  CI at verdict  : 13 total, 1 passed, 0 failed, 11 pending (github_cli)",
            id="pending",
        ),
    ],
)
def test_ci_at_verdict_line(loop_res: dict[str, Any], expected: str) -> None:
    assert _ci_at_verdict_line(loop_res) == expected
