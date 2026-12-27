from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from sandbox_executor.flow import host_remote
from sandbox_executor.flow.review import published_answers, streaming_dispatch
from sandbox_executor.flow.review.consolidated_verification import _ConsolidatedTreeVerdict
from sandbox_executor.review_ensemble import ConsensusVerdict, ReviewerResult, reviewer_report_rel
from sandbox_executor.review_ensemble_serialization import serialize_review_outcome

from tests.cli.test_flow_background_fail_closed_cli import PASSING_CHECK, REVIEWER_FINDING, ReviewResumeRun, flow
from tests.flow.helpers import _git
from tests.flow.sleep_patch import scoped_sleep_patch
from tests.review_fakes import clean_reviewer, objecting_reviewer

__all__ = ["flow"]


class Answer(NamedTuple):
    disposition: dict[str, str]
    commits_a_fix: bool = False


LEFT_OPEN = Answer({"disposition": "open"})
ONLY_CLAIMED = Answer({"disposition": "applied"})
FIXED = Answer({"disposition": "applied"}, commits_a_fix=True)
QUOTA_SPENT = (
    "the reviewer exited with code 1 (quota (resets 2099-12-09T18:00Z): 429 rate limit reached for this model.)"
)
REJECTED = Answer({"disposition": "rejected", "rejection_reason": "inaccurate", "evidence": "src/app.py:12"})


class ScriptedAgents:
    def __init__(self) -> None:
        self.quota_spent_at: tuple[int, ...] = ()
        self.objecting = True
        self.objects_only_at_first = False
        self.answer = LEFT_OPEN
        self.reviews = 0
        self.fixes = 0
        self.handed: list[list[str]] = []

    def __call__(self, _role: str, runner: str, model: str, role_args: list[str], **kwargs: Any) -> int:
        result_file = Path(kwargs["result_file"])
        if "--resolve" in role_args:
            findings = json.loads(result_file.read_text(encoding="utf-8"))["findings"]
            result_file.write_text(
                json.dumps(self._resolved(findings, Path(kwargs["target_worktree"]))), encoding="utf-8"
            )
            return 0
        self.reviews += 1
        if self.reviews in self.quota_spent_at:
            spent = [
                ReviewerResult.failed(index, runner, model, reviewer_report_rel(1, index), QUOTA_SPENT)
                for index in (1, 2, 3)
            ]
            failed = serialize_review_outcome(spent, ConsensusVerdict.FAILED)
            result_file.write_text(json.dumps(failed), encoding="utf-8")
            return 0
        objecting = self.objecting and not (self.objects_only_at_first and self.reviews > 1)
        first = objecting_reviewer(1) if objecting else clean_reviewer(1, runner, model)
        reviewers = [first, *(clean_reviewer(index, runner, model) for index in (2, 3))]
        verdict = ConsensusVerdict.CHANGES_REQUESTED if objecting else ConsensusVerdict.APPROVED
        result_file.write_text(json.dumps(serialize_review_outcome(reviewers, verdict)), encoding="utf-8")
        return 0

    def _resolved(self, findings: list[dict[str, Any]], worktree: Path) -> dict[str, Any]:
        self.handed.append([finding["summary"] for finding in findings])
        answer = LEFT_OPEN if "CI" in findings[0]["id"] and self.answer.commits_a_fix else self.answer
        if answer.commits_a_fix:
            self.fixes += 1
            (worktree / "src" / "app.py").write_text(f"print('fixed {self.fixes}')\n", encoding="utf-8")
            _git(worktree, "commit", "-q", "-am", "fix(review): handle the problem")
        head = _git(worktree, "rev-parse", "HEAD")
        named = {"commit_sha": head} if answer.commits_a_fix else {}
        dispositions = [{"id": finding["id"], **answer.disposition, **named} for finding in findings]
        passed = {"lint_passed": True, "tests_passed": True}
        return {"resolver": True, "dispositions": dispositions, "head_sha": head, "error": None, **passed}


class ResumedReview:
    def __init__(self, flow: ReviewResumeRun) -> None:
        self.flow = flow
        self.agents = ScriptedAgents()
        self.iterations = 0

    def run(self, answer: Answer, *, objecting: bool, iterations: int = 2) -> str:
        self.agents.answer, self.agents.objecting = answer, objecting
        self.iterations += iterations
        self.agents.reviews, self.agents.handed = 0, []
        return self.flow.run("--max-review-iterations", str(self.iterations), switch=False).review_status

    def saved(self) -> list[str]:
        context = json.loads(self.flow.repo.checkpoint.read_bytes())["context"]
        return [finding["summary"] for finding in context["carried_review_findings"]]

    def logged(self, text: str) -> bool:
        context = json.loads(self.flow.repo.checkpoint.read_bytes())["context"]
        return any(text in line for line in context["logs"])

    def published(self) -> str:
        branch = _git(self.flow.host, "rev-parse", "--abbrev-ref", "HEAD")
        return _git(self.flow.repo.origin, "show", f"{branch}:src/app.py")


@pytest.fixture
def review(flow: ReviewResumeRun, monkeypatch: pytest.MonkeyPatch) -> ResumedReview:
    flow.arrange()
    resumed = ResumedReview(flow)
    monkeypatch.setattr("sandbox_executor.launcher.role_dispatch.dispatch_role_agent", resumed.agents)
    monkeypatch.setattr(host_remote, "PUSH_BACKOFF_SECONDS", 0.0)
    return resumed


def refuse_pushes(review: ResumedReview) -> Path:
    origin = review.flow.repo.origin
    hook = origin / "refusing-hooks" / "pre-receive"
    hook.parent.mkdir()
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    _git(origin, "config", "core.hooksPath", str(hook.parent))
    return hook


def halt_on_a_refused_push(review: ResumedReview) -> str:
    hook = refuse_pushes(review)
    status = review.run(FIXED, objecting=True, iterations=1)
    hook.unlink()
    return status


@contextmanager
def streamed_fixes(review: ResumedReview, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    hosting = review.flow.hosting
    answered = hosting._answer
    failing = {**PASSING_CHECK, "bucket": "fail", "state": "FAILURE", "name": "lint"}

    def one_failed_and_one_pending_check(args: list[str]) -> tuple[int, str]:
        if args[:2] == ["run", "view"]:
            return 0, ""
        if args[:2] != ["pr", "checks"] or hosting.number is None:
            return answered(args)
        pending = {} if review.agents.handed else {"bucket": "pending", "state": "IN_PROGRESS"}
        return 0, json.dumps([failing, {**PASSING_CHECK, **pending}])

    with monkeypatch.context() as streamed, scoped_sleep_patch("sandbox_executor.flow.review.loop"):
        streamed.setattr(hosting, "_answer", one_failed_and_one_pending_check)
        verdict = _ConsolidatedTreeVerdict(True, True)
        streamed.setattr(streaming_dispatch, "_consolidated_tree_verifier", lambda *_args: lambda _tree: verdict)
        yield
    assert len(review.agents.handed) == 2


def halt_on_a_refused_push_of_a_streamed_fix(review: ResumedReview, monkeypatch: pytest.MonkeyPatch) -> str:
    with streamed_fixes(review, monkeypatch):
        return halt_on_a_refused_push(review)


def halt_on_a_refused_push_before_every_model_is_out_of_quota(
    review: ResumedReview, _monkeypatch: pytest.MonkeyPatch
) -> str:
    hook = refuse_pushes(review)
    review.agents.quota_spent_at = tuple(range(2, 30))
    status = review.run(FIXED, objecting=True, iterations=3)
    assert review.agents.reviews == 3
    assert review.logged("blocked at iteration 2: 1 finding(s) without a resolver outcome")
    hook.unlink()
    review.agents.quota_spent_at = ()
    return status


def halt_on_a_second_refused_push_of_a_fix_called_done(review: ResumedReview, _monkeypatch: pytest.MonkeyPatch) -> str:
    hook = refuse_pushes(review)
    assert review.run(FIXED, objecting=True, iterations=1) == "failed"
    status = review.run(ONLY_CLAIMED, objecting=False, iterations=3)
    hook.unlink()
    return status


UNPUBLISHED_FIXES = {
    "streamed": halt_on_a_refused_push_of_a_streamed_fix,
    "model-switch-on-quota": halt_on_a_refused_push_before_every_model_is_out_of_quota,
    "refused-twice": halt_on_a_second_refused_push_of_a_fix_called_done,
}


HALTS = {
    "at-the-limit": partial(ResumedReview.run, answer=ONLY_CLAIMED, objecting=True, iterations=1),
    "on-a-refused-push": halt_on_a_refused_push,
    "without-convergence": partial(ResumedReview.run, answer=ONLY_CLAIMED, objecting=True, iterations=4),
}


@pytest.mark.parametrize("halt", list(HALTS.values()), ids=list(HALTS))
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
    assert halt_on_a_refused_push(review) == "failed"
    assert "fixed" not in review.published()

    assert review.run(ONLY_CLAIMED, objecting=False) == "approved"

    assert review.agents.handed == [[REVIEWER_FINDING]]
    assert "fixed 1" in review.published()
    assert review.saved() == []


@pytest.mark.parametrize("halt", list(UNPUBLISHED_FIXES.values()), ids=list(UNPUBLISHED_FIXES))
def test_no_review_approves_a_fix_that_is_not_on_origin(
    review: ResumedReview,
    monkeypatch: pytest.MonkeyPatch,
    halt: Callable[[ResumedReview, pytest.MonkeyPatch], str],
) -> None:
    assert halt(review, monkeypatch) == "failed"
    assert "fixed" not in review.published()
    assert review.saved() == [REVIEWER_FINDING]

    assert review.run(LEFT_OPEN, objecting=False, iterations=3) == "failed"
    assert REVIEWER_FINDING in review.saved()

    assert review.run(ONLY_CLAIMED, objecting=False, iterations=3) == "approved"
    assert "fixed" in review.published()
    assert review.saved() == []


UNREADABLE = {
    "refused": host_remote.HostRemoteError("fetch", "branch", "origin", "no answer"),
    "timed-out": TimeoutError("git fetch ran for 300 s"),
}


@pytest.mark.parametrize("failure", list(UNREADABLE.values()), ids=list(UNREADABLE))
def test_a_healthy_review_outlives_one_failed_read_of_origin(
    review: ResumedReview, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    failures = [failure]

    def unreadable_once(*args: Any) -> None:
        if failures:
            raise failures.pop()
        host_remote.fetch_base(*args)

    monkeypatch.setattr(published_answers, "fetch_base", unreadable_once)
    review.agents.objects_only_at_first = True

    assert review.run(FIXED, objecting=True, iterations=4) == "approved"

    assert failures == []
    assert "fixed" in review.published()
    assert review.saved() == []


@pytest.mark.parametrize("failure", list(UNREADABLE.values()), ids=list(UNREADABLE))
def test_a_published_fix_waits_for_a_read_of_origin_and_is_not_asked_for_again(
    review: ResumedReview, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    def unreadable(*_args: Any) -> None:
        raise failure

    with monkeypatch.context() as offline:
        offline.setattr(published_answers, "fetch_base", unreadable)
        assert review.run(FIXED, objecting=True, iterations=1) == "failed"
    assert "fixed 1" in review.published()
    assert review.saved() == [REVIEWER_FINDING]

    assert review.run(LEFT_OPEN, objecting=False) == "approved"
    assert review.agents.handed == []
    assert review.saved() == []


def test_a_streamed_fix_that_reached_origin_is_neither_saved_nor_handed_over_again(
    review: ResumedReview, monkeypatch: pytest.MonkeyPatch
) -> None:
    with streamed_fixes(review, monkeypatch):
        assert review.run(FIXED, objecting=True, iterations=1) == "failed"
    assert "fixed 1" in review.published()
    assert REVIEWER_FINDING not in review.saved()

    review.run(LEFT_OPEN, objecting=False)
    assert REVIEWER_FINDING not in [summary for handed in review.agents.handed for summary in handed]
