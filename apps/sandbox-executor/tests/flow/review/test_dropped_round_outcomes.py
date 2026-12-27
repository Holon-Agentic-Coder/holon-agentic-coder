from __future__ import annotations

import dataclasses
import json
import subprocess
from collections.abc import Callable, Sequence
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import serialize_open
from sandbox_executor.flow.review import consolidated_verification, loop_iteration, streaming_dispatch
from sandbox_executor.flow.review.carried_findings import deserialize_carried, merge_findings
from sandbox_executor.flow.review.resolver_normalize import ResolverOutcome, landed_dispositions
from sandbox_executor.review_ensemble import (
    ParsedTrailer,
    ReviewCounts,
    ReviewerResult,
    ReviewerVerdict,
    ReviewFinding,
    reviewer_report_rel,
)
from sandbox_executor.review_report import FindingDisposition, FindingRow, serialize_finding_for_resolver
from sandbox_executor.review_target import resolve_review_target

from tests.flow.github.fake_github import ci_checks_payload
from tests.flow.review.test_acceptance_check import LoopSetup, ScriptedCheck, run_loop, verdicts_reply
from tests.flow.review.test_carried_finding_clean_tree import (
    CODE_FINDING,
    HEAD_B,
    RED_CI,
    _applied_clean_tree_dispatcher,
    _run_with_seams,
)
from tests.process_helpers import checked_git
from tests.review_fakes import FakeEnsemble, with_clean_peers
from tests.review_flow_repo import flow_worktree_copy
from tests.review_loop_stubs import EXEC_TARGET, _LoopStubs
from tests.test_review_dispatch import _make_context

FAILING_WITH_ONE_PENDING = ci_checks_payload(failed=1, pending=1)
GREEN = ci_checks_payload(passed=2)
DROPPED_ROUNDS = (1, 2)
SUMMARIES = {n: f"The value is wrong in round {n}" for n in (1, 2, 3)}


def _objection(round_number: int) -> ReviewerResult:
    finding = ReviewFinding("important", "src/app.py", round_number, SUMMARIES[round_number])
    trailer = ParsedTrailer(ReviewerVerdict.CHANGES_REQUESTED, ReviewCounts(important=1), (finding,))
    path = reviewer_report_rel(round_number, 1)
    return ReviewerResult.completed(1, "fake-agent", "fake-model", path, "report", trailer)


class _Rounds:
    def __init__(
        self, stubs: _LoopStubs, streamed: Sequence[int], verified: subprocess.CompletedProcess[str], objections: int
    ) -> None:
        self.stubs, self.streamed, self.verified, self.objections = stubs, streamed, verified, objections
        self.current = 0

    def __call__(self, _size: int) -> list[ReviewerResult]:
        self.current += 1
        self.stubs.github.checks = FAILING_WITH_ONE_PENDING if self.current in self.streamed else GREEN
        return with_clean_peers([_objection(self.current)] if self.current <= self.objections else [])

    def verification(self, *_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return self.verified


Answers = Callable[[list[FindingRow], str], list[dict[str, Any]]]


class _Resolver:
    def __init__(self, work: Path, answers: Answers) -> None:
        self.work, self.answers = work, answers
        self.handed: list[list[str]] = []
        self.fixed: set[str] = set()
        self.only_claims: bool | tuple[int, ...] = False

    def __call__(
        self, *, target: Any, iteration: int, findings: list[FindingRow], worktree: str = "", **_kwargs: Any
    ) -> dict[str, Any]:
        cwd = Path(worktree or self.work)
        self.handed.append([row.summary for row in findings])
        if not findings[0].path:
            return {"dispositions": [], "head_sha": target.head_sha, "pushed": False}
        claims = iteration in self.only_claims if isinstance(self.only_claims, tuple) else self.only_claims
        if claims and not worktree:
            return {"dispositions": self.answers(findings, "c" * 40), "head_sha": target.head_sha, "pushed": False}
        if self.fixed.issuperset(self.handed[-1]):
            return {"dispositions": self.answers(findings, ""), "head_sha": target.head_sha, "pushed": False}
        (cwd / "src" / "app.py").write_text(f"x = {iteration + 1}\n", encoding="utf-8")
        checked_git(cwd, "commit", "-qam", f"fix(review): round {iteration}")
        fixed = checked_git(cwd, "rev-parse", "HEAD")
        if not worktree:
            self.fixed.update(self.handed[-1])
            checked_git(cwd, "push", "-q", "origin", f"HEAD:refs/heads/{EXEC_TARGET}")
        return {"dispositions": self.answers(findings, fixed), "head_sha": fixed, "pushed": not worktree}


def _answers_like_the_container(findings: list[FindingRow], commit_sha: str) -> list[dict[str, Any]]:
    applied = {"disposition": "applied", "commit_sha": commit_sha}
    return [{**serialize_finding_for_resolver(row), **applied} for row in findings]


def _second_round_left_open(findings: list[FindingRow], commit_sha: str) -> list[dict[str, Any]]:
    answers = _answers_like_the_container(findings, commit_sha)
    return [{**item, "disposition": "open"} if item["summary"] == SUMMARIES[2] else item for item in answers]


def _second_round_not_answered(findings: list[FindingRow], commit_sha: str) -> list[dict[str, Any]]:
    answers = _answers_like_the_container(findings, commit_sha)
    return [item for item in answers if item["summary"] != SUMMARIES[2]]


def _by_id_only(answers: Answers, findings: list[FindingRow], commit_sha: str) -> list[dict[str, Any]]:
    keys = ("id", "disposition", "commit_sha")
    first_of_each_id: dict[str, dict[str, Any]] = {}
    for item in answers(findings, commit_sha):
        first_of_each_id.setdefault(item["id"], {key: item[key] for key in keys})
    return list(first_of_each_id.values())


def _first_round_left_open_later(findings: list[FindingRow], commit_sha: str) -> list[dict[str, Any]]:
    answers = _answers_like_the_container(findings, commit_sha)
    later = len(findings) > 1
    return [{**item, "disposition": "open"} if later and item["summary"] == SUMMARIES[1] else item for item in answers]


def _first_round_not_answered_later(findings: list[FindingRow], commit_sha: str) -> list[dict[str, Any]]:
    answers = _answers_like_the_container(findings, commit_sha)
    return [item for item in answers if len(findings) == 1 or item["summary"] != SUMMARIES[1]]


@pytest.fixture
def review(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., Any]:
    _origin, work = flow_worktree_copy(tmp_path_factory, tmp_path)
    monkeypatch.setattr(
        loop_iteration, "_resolve_reviewed_target", lambda repo, branch: (resolve_review_target(repo, branch), None)
    )

    def run(answers: Answers, streamed: Sequence[int] = DROPPED_ROUNDS, **options: Any) -> Any:
        stubs = _LoopStubs()
        verdict = subprocess.CompletedProcess[str]([], options.get("verified", 1), "the combined tree fails", "")
        rounds = _Rounds(stubs, streamed, verdict, options.get("objections", 3))
        resolver = _Resolver(work, answers)
        resolver.only_claims = options.get("only_claims", False)
        monkeypatch.setattr(consolidated_verification, "_runner", rounds.verification)
        iterations = options.get("max_iterations", 6)
        setup = LoopSetup(ensemble=FakeEnsemble(rounds), resolver=resolver, max_iterations=iterations, stubs=stubs)
        result, context = run_loop(work, ScriptedCheck(verdicts_reply()), setup)
        return result, context, resolver, work

    return run


@pytest.mark.parametrize(
    "answers",
    [_answers_like_the_container, partial(_by_id_only, _answers_like_the_container)],
    ids=["full-answers", "answers-with-the-id-only"],
)
def test_fixes_that_land_after_two_dropped_rounds_end_in_an_approval(review: Any, answers: Answers) -> None:
    result, context, resolver, work = review(answers)

    log = "\n".join(context.logs)
    assert (result["consensus"]["approved"], result["total_iterations"]) == (True, 4), log
    assert [SUMMARIES[1], SUMMARIES[2]] in [handed[:2] for handed in resolver.handed], log
    assert checked_git(work, "log", "--format=%s", "-1", "--", "src/app.py") == "fix(review): round 3"


@pytest.mark.parametrize(
    "answers",
    [_second_round_left_open, _second_round_not_answered, partial(_by_id_only, _second_round_left_open)],
    ids=["left-open", "not-answered", "left-open-by-id-only"],
)
def test_a_dropped_fix_that_nothing_covers_blocks_although_every_reviewer_approves(
    review: Any, answers: Answers
) -> None:
    result, context, resolver, _work = review(answers)

    assert result["consensus"]["approved"] is False
    assert [item["verdict"] for item in result["reviewers"]] == ["APPROVED"] * 3
    assert resolver.handed[-1] == [SUMMARIES[2]]
    blocked = [line for line in context.logs if "Consensus blocked at iteration 6: 1 finding(s) without" in line]
    assert len(blocked) == 1 and blocked[0].endswith(": R1-F1-2.")


@pytest.mark.parametrize("streamed", [(1,), ()], ids=["the-push-of-the-fix-is-refused", "the-commit-is-only-claimed"])
def test_an_applied_answer_whose_commit_is_not_on_the_branch_is_no_outcome(
    review: Any, monkeypatch: pytest.MonkeyPatch, streamed: tuple[int, ...]
) -> None:
    refused = (False, "Resolver push failed: the remote refused it")
    monkeypatch.setattr(streaming_dispatch, "_push_resolver_head", lambda *_a, **_k: refused)

    result, context, _resolver, work = review(
        _answers_like_the_container, streamed, verified=0, objections=1, max_iterations=2, only_claims=True
    )

    on_origin = checked_git(work, "ls-remote", "origin", f"refs/heads/{EXEC_TARGET}").split()[0]
    assert checked_git(work, "log", "--format=%s", "-1", on_origin, "--", "src/app.py") == "feature"
    assert result["consensus"]["approved"] is False
    assert any("iteration 2: 1 finding(s) without a resolver outcome" in line for line in context.logs)
    assert [row["summary"] for row in result["open_findings"]] == [SUMMARIES[1]]


def test_a_claimed_commit_in_the_first_pass_of_a_resumed_review_is_no_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HOLON_IN_SANDBOX", raising=False)
    monkeypatch.delenv("HOLON_ROLE", raising=False)
    answer = _applied_clean_tree_dispatcher([])

    def claiming(*args: Any, **kwargs: Any) -> int:
        code, result_file = answer(*args, **kwargs), Path(kwargs["result_file"])
        payload = json.loads(result_file.read_text(encoding="utf-8"))
        for disposition in payload.get("dispositions", []):
            disposition["commit_sha"] = "c" * 40
        result_file.write_text(json.dumps(payload), encoding="utf-8")
        return code

    context = _make_context(tmp_path, dispatcher=claiming, intent_data={"slug": "claimed-commit"})
    context.carried_review_findings = serialize_open([CODE_FINDING], {})
    context.max_review_iterations = 1

    result = _run_with_seams(context, monkeypatch, head_sha=HEAD_B, ci_statuses=[RED_CI])

    assert any("1 finding(s) without a resolver outcome" in blocker for blocker in result["consensus_blockers"])


@pytest.mark.parametrize("answers", [_first_round_left_open_later, _first_round_not_answered_later])
@pytest.mark.parametrize("streamed", [(1,), ()], ids=["the-push-was-refused", "the-commit-does-not-exist"])
def test_a_later_push_for_another_finding_never_covers_an_earlier_applied_answer(
    review: Any, monkeypatch: pytest.MonkeyPatch, streamed: tuple[int, ...], answers: Answers
) -> None:
    refused = (False, "Resolver push failed: the remote refused it")
    monkeypatch.setattr(streaming_dispatch, "_push_resolver_head", lambda *_a, **_k: refused)

    result, context, resolver, work = review(
        answers, streamed, verified=0, objections=2, max_iterations=3, only_claims=() if streamed else (1,)
    )

    assert checked_git(work, "log", "--format=%s", "-1", "--", "src/app.py") == "fix(review): round 2"
    assert [item["verdict"] for item in result["reviewers"]] == ["APPROVED"] * 3
    assert result["consensus"]["approved"] is False
    assert resolver.handed[-1] == [SUMMARIES[1]]
    assert any("iteration 3: 1 finding(s) without a resolver outcome" in line for line in context.logs)


def test_an_unpushed_answer_names_no_landed_commit_even_when_it_names_the_head_of_the_resolver() -> None:
    applied, rejected = (
        FindingDisposition("R1-F1", "important", "src/app.py", 1, "wrong", disposition=decided, commit_sha="a" * 40)
        for decided in ("applied", "rejected")
    )
    refused = ResolverOutcome((applied, rejected), head_sha="a" * 40, pushed=False)

    assert [item.commit_sha for item in landed_dispositions(refused)] == [None, "a" * 40]
    assert landed_dispositions(dataclasses.replace(refused, pushed=True)) == (applied, rejected)


FIRST, SECOND, THIRD, FOURTH = (
    FindingRow(ident, "important", "src/app.py", number, (1,), f"wrong in round {number}", "fix it")
    for number, ident in enumerate(("R1-F1", "R1-F1", "R1-F1", "R1-F1-3"), start=1)
)


def test_each_finding_keeps_an_id_of_its_own_from_round_to_round() -> None:
    second = merge_findings([SECOND], [FIRST])
    third = merge_findings([THIRD, FOURTH], second)

    assert [(row.id, row.line) for row in second] == [("R1-F1", 1), ("R1-F1-2", 2)]
    assert [(row.id, row.line) for row in third] == [("R1-F1", 1), ("R1-F1-2", 2), ("R1-F1-4", 3), ("R1-F1-3", 4)]
    assert merge_findings([SECOND], third) == third


def test_findings_saved_with_a_shared_id_get_ids_of_their_own_on_resume() -> None:
    rows, _action_ids = deserialize_carried(serialize_open([FIRST, SECOND], {}))

    assert [(row.id, row.line) for row in rows] == [("R1-F1", 1), ("R1-F1-2", 2)]
