from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from sandbox_executor.flow import host_remote
from sandbox_executor.review_ensemble import ConsensusVerdict
from sandbox_executor.review_ensemble_serialization import serialize_review_outcome

from tests.cli.test_flow_background_fail_closed_cli import REVIEWER_FINDING, ReviewResumeRun, flow
from tests.flow.helpers import _git
from tests.review_fakes import clean_reviewer, objecting_reviewer

__all__ = ["flow"]


class Answer(NamedTuple):
    disposition: dict[str, str]
    commits_a_fix: bool = False


LEFT_OPEN = Answer({"disposition": "open"})
ONLY_CLAIMED = Answer({"disposition": "applied"})
FIXED = Answer({"disposition": "applied"}, commits_a_fix=True)
REJECTED = Answer({"disposition": "rejected", "rejection_reason": "inaccurate", "evidence": "src/app.py:12"})


class ScriptedAgents:
    def __init__(self, flow: ReviewResumeRun) -> None:
        self._flow = flow
        self.objecting = True
        self.answer = LEFT_OPEN
        self.reviews = 0
        self.fixes = 0
        self.handed: list[list[str]] = []

    def __call__(self, _role: str, runner: str, model: str, role_args: list[str], **kwargs: Any) -> int:
        result_file = Path(kwargs["result_file"])
        if "--resolve" in role_args:
            findings = json.loads(result_file.read_text(encoding="utf-8"))["findings"]
            result_file.write_text(json.dumps(self._resolved(findings)), encoding="utf-8")
            return 0
        self.reviews += 1
        first = objecting_reviewer(1) if self.objecting else clean_reviewer(1, runner, model)
        reviewers = [first, *(clean_reviewer(index, runner, model) for index in (2, 3))]
        verdict = ConsensusVerdict.CHANGES_REQUESTED if self.objecting else ConsensusVerdict.APPROVED
        result_file.write_text(json.dumps(serialize_review_outcome(reviewers, verdict)), encoding="utf-8")
        return 0

    def _resolved(self, findings: list[dict[str, Any]]) -> dict[str, Any]:
        self.handed.append([finding["summary"] for finding in findings])
        host = self._flow.host
        if self.answer.commits_a_fix:
            self.fixes += 1
            (host / "src" / "app.py").write_text(f"print('fixed {self.fixes}')\n", encoding="utf-8")
            _git(host, "commit", "-q", "-am", "fix(review): handle the problem")
        dispositions = [{"id": finding["id"], **self.answer.disposition} for finding in findings]
        head = _git(host, "rev-parse", "HEAD")
        return {"resolver": True, "dispositions": dispositions, "head_sha": head, "error": None}


class ResumedReview:
    def __init__(self, flow: ReviewResumeRun, monkeypatch: pytest.MonkeyPatch) -> None:
        self.flow = flow
        self.agents = ScriptedAgents(flow)
        self.iterations = 0
        flow.arrange()
        monkeypatch.setattr("sandbox_executor.launcher.role_dispatch.dispatch_role_agent", self.agents)
        monkeypatch.setattr(host_remote, "PUSH_BACKOFF_SECONDS", 0.0)

    def run(self, answer: Answer, *, objecting: bool, iterations: int = 2) -> str:
        self.agents.answer, self.agents.objecting = answer, objecting
        self.iterations += iterations
        self.agents.reviews, self.agents.handed = 0, []
        return self.flow.run("--max-review-iterations", str(self.iterations), switch=False).review_status

    def saved(self) -> list[str]:
        context = json.loads(self.flow.repo.checkpoint.read_bytes())["context"]
        return [finding["summary"] for finding in context["carried_review_findings"]]


@pytest.fixture
def review(flow: ReviewResumeRun, monkeypatch: pytest.MonkeyPatch) -> ResumedReview:
    return ResumedReview(flow, monkeypatch)


def halt_at_the_limit(review: ResumedReview) -> str:
    return review.run(ONLY_CLAIMED, objecting=True, iterations=1)


def halt_on_a_refused_push(review: ResumedReview) -> str:
    origin = review.flow.repo.origin
    hook = origin / "refusing-hooks" / "pre-receive"
    hook.parent.mkdir()
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    _git(origin, "config", "core.hooksPath", str(hook.parent))
    status = review.run(FIXED, objecting=True, iterations=1)
    hook.unlink()
    return status


def halt_without_convergence(review: ResumedReview) -> str:
    return review.run(ONLY_CLAIMED, objecting=True, iterations=4)


@pytest.mark.parametrize("halt", [halt_at_the_limit, halt_on_a_refused_push, halt_without_convergence])
@pytest.mark.parametrize("answer", [FIXED, REJECTED], ids=["fixed", "rejected"])
def test_a_resumed_review_approves_only_once_the_saved_finding_has_an_answer(
    review: ResumedReview, halt: Callable[[ResumedReview], str], answer: Answer
) -> None:
    assert halt(review) == "failed"
    assert review.saved() == [REVIEWER_FINDING]

    assert review.run(LEFT_OPEN, objecting=False) == "failed"
    assert review.agents.reviews > 0
    assert review.agents.handed[0] == [REVIEWER_FINDING]
    assert review.saved() == [REVIEWER_FINDING]

    assert review.run(answer, objecting=False) == "approved"
    assert review.agents.handed == [[REVIEWER_FINDING]]
    assert review.saved() == []


@pytest.mark.parametrize("answer", [FIXED, REJECTED], ids=["fixed", "rejected"])
def test_a_finding_answered_before_the_halt_is_neither_saved_nor_handed_over_again(
    review: ResumedReview, answer: Answer
) -> None:
    assert review.run(answer, objecting=True, iterations=1) == "failed"
    assert review.saved() == []

    assert review.run(LEFT_OPEN, objecting=False) == "approved"
    assert review.agents.handed == []


def test_a_fix_whose_push_was_refused_counts_once_the_resumed_review_has_published_it(review: ResumedReview) -> None:
    origin, branch = review.flow.repo.origin, _git(review.flow.host, "rev-parse", "--abbrev-ref", "HEAD")
    assert halt_on_a_refused_push(review) == "failed"
    assert _git(origin, "log", "--format=%s", "-1", branch, "--", "src/app.py") == "execute"

    assert review.run(ONLY_CLAIMED, objecting=False) == "approved"

    assert review.agents.handed == [[REVIEWER_FINDING]]
    assert _git(origin, "log", "--format=%s", "-1", branch, "--", "src/app.py") == "fix(review): handle the problem"
    assert review.saved() == []
