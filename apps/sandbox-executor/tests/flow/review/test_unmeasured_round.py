from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext, run_review_loop
from sandbox_executor.flow.review import ensemble as ensemble_module
from sandbox_executor.flow.review.delta_review import current_decision, delta_state_of
from sandbox_executor.review_accounting import accounting_of
from sandbox_executor.review_ensemble import (
    ReviewerResult,
    ReviewerStatus,
    deserialize_review_outcome,
    serialize_review_outcome,
)
from sandbox_executor.review_scoped_hand_back import retry_or_hand_back
from sandbox_executor.review_target import ReviewTarget
from sandbox_executor.review_turn_trace import REFUSED_TWICE, full_suite_refusal
from sandbox_executor.turns import TurnResult

from tests.flow.helpers import _git
from tests.process_helpers import assert_log_lines
from tests.review_fakes import (
    FakeEnsemble,
    clean_reviewer,
    failed_reviewers,
    install_fake_reviewers,
    objecting_reviewer,
)
from tests.review_flow_repo import build_flow_worktree
from tests.review_loop_stubs import EXEC_TARGET, _ensemble_ctx, _LoopStubs

APP = "src/app.py"
ENSEMBLE, CONTAINER = "ensemble", "container"
PATHS = (ENSEMBLE, CONTAINER)
UNMEASURED = "its commands were not measured"
STARTS = "one full review of head"
Round = Sequence[ReviewerResult]


def _twice_refused(index: int, reason: str | None = None) -> ReviewerResult:
    refusal = reason or full_suite_refusal([TurnResult(0)])
    assert refusal is not None
    (first,) = failed_reviewers(index, reason=refusal)
    refused = retry_or_hand_back(lambda **_: first, first, lambda: None, "Review.")
    (restored,), _verdict, _error = deserialize_review_outcome(serialize_review_outcome([refused], None))
    return restored


def _all_refused(size: int = 3) -> list[ReviewerResult]:
    return [_twice_refused(index) for index in range(1, size + 1)]


def _all_clean(size: int = 3) -> list[ReviewerResult]:
    return [clean_reviewer(index) for index in range(1, size + 1)]


@dataclass
class _Call:
    scoped: bool
    iteration: int
    size: int
    args: list[str] = field(default_factory=list)


class _Reviews:
    def __init__(self, path: str, *rounds: Round | BaseException, on_call: Callable[[int], None] = lambda _: None):
        self.path, self.rounds, self.on_call = path, list(rounds), on_call
        self.calls: list[_Call] = []
        self.head = ""

    @property
    def shape(self) -> list[tuple[bool, int, int]]:
        return [(call.scoped, call.iteration, call.size) for call in self.calls]

    def _next_round(self, call: _Call) -> list[ReviewerResult]:
        self.calls.append(call)
        self.on_call(len(self.calls))
        answer = self.rounds.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return list(answer)

    def _review(self, request: Any, *, size: int, **_: Any) -> list[ReviewerResult]:
        return self._next_round(_Call(request.scoped_inputs is not None, request.iteration, size))

    def _dispatch(self, _context: FlowContext, role: str, args: list[str], result_file: str) -> int:
        assert role == "review-loop"
        values = dict(arg.split("=", 1) for arg in args if arg.startswith("--") and "=" in arg)
        call = _Call("--delta-request" in values, int(values["--iteration"]), int(values["--ensemble-size"]), args)
        outcome = serialize_review_outcome(self._next_round(call), None)
        Path(result_file).write_text(json.dumps(outcome), encoding="utf-8")
        return 1

    def run(self, monkeypatch: pytest.MonkeyPatch, context: FlowContext, **options: Any) -> dict[str, Any]:
        self.head = self.head or _git(Path(context.target_worktree), "rev-parse", "HEAD")
        target = ReviewTarget(EXEC_TARGET, EXEC_TARGET, self.head, base_branch="main")
        install_fake_reviewers(monkeypatch, FakeEnsemble())
        monkeypatch.setattr(
            "sandbox_executor.flow.review.loop_iteration._resolve_reviewed_target", lambda *_: (target, None)
        )
        monkeypatch.setattr(ensemble_module, "_dispatch_role", self._dispatch)
        if self.path == CONTAINER:
            monkeypatch.delenv("HOLON_IN_SANDBOX", raising=False)
            monkeypatch.delenv("HOLON_ROLE", raising=False)
        else:
            options["run_ensemble_fn"] = self._review
        with _LoopStubs():
            return run_review_loop(
                context, target=EXEC_TARGET, **{"max_iterations": 1, "ensemble_size": 3, "auto_pr": False, **options}
            )


@pytest.fixture(autouse=True)
def on_the_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sandbox_executor.workspace_mount.workspace_mounted", lambda: False)


@pytest.fixture
def work(tmp_path: Path) -> Path:
    return build_flow_worktree(tmp_path)[1]


def _commit(work: Path, text: str) -> str:
    (work / APP).write_text(text, encoding="utf-8")
    _git(work, "commit", "-q", "-am", "fix")
    return _git(work, "rev-parse", "HEAD")


def _scoped_context(work: Path) -> FlowContext:
    context = _ensemble_ctx(work)
    reviewed = _git(work, "rev-parse", "HEAD")
    delta_state_of(context).update(
        last_reviewed_head=reviewed, anchor_head=reviewed, scoped_chain=0, last_critical=False
    )
    _commit(work, "x = 2\n")
    return context


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize(
    "scoped_round",
    [_all_refused(), [objecting_reviewer(1), clean_reviewer(2), _twice_refused(3)]],
    ids=["three-refused", "one-refused"],
)
def test_an_unmeasured_scoped_round_is_followed_by_one_full_review_of_the_head(work, monkeypatch, path, scoped_round):
    context = _scoped_context(work)
    reviews = _Reviews(path, scoped_round, _all_clean())

    result = reviews.run(monkeypatch, context)

    assert reviews.shape == [(True, 1, 3), (False, 1, 3)]
    assert [reviewer["status"] for reviewer in result["reviewers"]] == [ReviewerStatus.COMPLETED] * 3
    assert result["findings"] == []
    assert result["consensus"]["approved"] is True
    refused = ", ".join(str(r.index) for r in scoped_round if r.status is ReviewerStatus.FAILED)
    assert_log_lines(
        context.logs,
        f"refused as unmeasured for reviewer(s) {refused} ({REFUSED_TWICE}{UNMEASURED}",
        f"{STARTS} {reviews.head} starts",
    )
    accounting = accounting_of(context)
    assert accounting is not None
    assert (accounting["scoped_reviews"], accounting["full_reviews"]) == (1, 1)
    decision = current_decision(context)
    assert (decision.mode, decision.head) == ("full", reviews.head)
    assert delta_state_of(context)["anchor_head"] == reviews.head


def test_the_container_returns_a_refused_round_without_an_error_and_starts_no_second_pass(work, monkeypatch):
    monkeypatch.setattr("sandbox_executor.workspace_mount.workspace_mounted", lambda: True)
    context = _scoped_context(work)
    reviews = _Reviews(ENSEMBLE, _all_refused())

    result = reviews.run(monkeypatch, context, skip_post=True, defer_ci_settle=True)

    reviewers, _verdict, error = deserialize_review_outcome(json.loads(json.dumps(result)))
    assert reviews.shape == [(True, 1, 3)]
    assert error is None
    assert [reviewer.failure_reason for reviewer in reviewers] == [r.failure_reason for r in _all_refused()]
    assert_log_lines(context.logs, absent=[STARTS])
