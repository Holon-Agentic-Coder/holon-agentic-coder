from __future__ import annotations

from collections.abc import Callable, Sequence
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.git import run_git
from sandbox_executor.review_ensemble import (
    ParsedTrailer,
    ReviewCounts,
    ReviewerResult,
    ReviewerVerdict,
    ReviewFinding,
    ReviewRequest,
    reviewer_report_rel,
)
from sandbox_executor.review_target import ReviewTarget

FAKE_HEAD_SHA = "0123456789abcdef0123456789abcdef01234567"


def commit_reviewed_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    git = partial(run_git, cwd=str(repo_dir))
    git(["init", "--quiet", "--initial-branch=main"])
    (repo_dir / "app.py").write_text("x = 0\n", encoding="utf-8")
    git(["add", "app.py"])
    git(["commit", "--quiet", "-m", "base"])
    git(["update-ref", "refs/remotes/origin/main", "HEAD"])
    git(["commit", "--quiet", "--allow-empty", "-m", "local main moved on"])
    git(["checkout", "--quiet", "-b", "reviewed", "origin/main"])
    (repo_dir / "app.py").write_text("x = 1\n", encoding="utf-8")
    git(["commit", "--quiet", "--all", "-m", "change"])
    return git(["rev-parse", "HEAD"]).stdout.strip()


def clean_reviewer(index: int, agent: str = "fake-agent", model: str = "fake-model") -> ReviewerResult:
    parsed = ParsedTrailer(ReviewerVerdict.APPROVED, ReviewCounts())
    return ReviewerResult.completed(index, agent, model, reviewer_report_rel(1, index), "clean report", parsed)


def with_clean_peers(results: Sequence[ReviewerResult], size: int = 3) -> list[ReviewerResult]:
    return [*results, *(clean_reviewer(i) for i in range(len(results) + 1, size + 1))]


def objecting_reviewer(
    index: int, severity: str = "important", verdict: ReviewerVerdict = ReviewerVerdict.CHANGES_REQUESTED
) -> ReviewerResult:
    finding = ReviewFinding(severity, "src/app.py", 12, f"{severity} problem in the handler")
    counts = ReviewCounts(**{severity: 1})
    parsed = ParsedTrailer(verdict, counts, (finding,))
    return ReviewerResult.completed(index, "fake-agent", "fake-model", reviewer_report_rel(1, index), "report", parsed)


def failed_reviewers(*indexes: int, reason: str = "runner exited before writing a report") -> list[ReviewerResult]:
    return [
        ReviewerResult.failed(index, "fake-agent", "fake-model", reviewer_report_rel(1, index), reason)
        for index in indexes
    ]


class FakeEnsemble:
    def __init__(self, results: Sequence[ReviewerResult] | Callable[[int], Sequence[ReviewerResult]] | None = None):
        self._results = results
        self.calls: list[dict[str, Any]] = []

    def __call__(self, request: ReviewRequest, *, agent: str, model: str, size: int, **_: Any) -> list[ReviewerResult]:
        self.calls.append({"request": request, "agent": agent, "model": model, "size": size})
        if self._results is None:
            return [clean_reviewer(i, agent, model) for i in range(1, size + 1)]
        if callable(self._results):
            return list(self._results(size))
        return list(self._results)


def fake_resolved_target(repo_dir: str, review_target: str) -> tuple[ReviewTarget, None]:
    del repo_dir
    return ReviewTarget(raw=review_target, head_branch=review_target, head_sha=FAKE_HEAD_SHA), None


def fake_review_request(
    target: ReviewTarget, base_ref: str, iteration: int, *pr_title_body_repo: str, **_review_paths: Any
) -> ReviewRequest:
    pr_title, pr_body, repo_dir = pr_title_body_repo
    return ReviewRequest(repo_dir, target.head_sha, base_ref, pr_title, pr_body, "diff --git a/x b/x\n", iteration)


def install_fake_reviewers(monkeypatch: pytest.MonkeyPatch, ensemble: FakeEnsemble | None = None) -> FakeEnsemble:
    ensemble = ensemble or FakeEnsemble()
    monkeypatch.setenv("HOLON_IN_SANDBOX", "1")
    monkeypatch.setattr("sandbox_executor.flow.review.loop_iteration._resolve_reviewed_target", fake_resolved_target)
    monkeypatch.setattr(
        "sandbox_executor.flow.review.ensemble._review_base_ref",
        lambda repo_dir, target, target_branch: f"origin/{target_branch}",
    )
    monkeypatch.setattr("sandbox_executor.flow.review.ensemble.build_review_request", fake_review_request)
    monkeypatch.setattr("sandbox_executor.flow.review.loop_iteration.run_ensemble", ensemble)
    return ensemble
