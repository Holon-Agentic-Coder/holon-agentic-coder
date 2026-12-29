from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext, review_summary_lines, run_review_loop
from sandbox_executor.flow.checkpoint import load_checkpoint
from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.flow.review.delta_review import current_decision, delta_state_of, set_pass_reviewers
from sandbox_executor.review_accounting import accounting_of
from sandbox_executor.review_ensemble import (
    ReviewerResult,
    ReviewerStatus,
    deserialize_review_outcome,
    serialize_review_outcome,
)
from sandbox_executor.review_full_suite_command import FULL_SUITE
from sandbox_executor.review_isolation_failure import CONCURRENT_ISOLATION_PREFIX, isolation_failure_reason
from sandbox_executor.review_scoped_guard import BEYOND_LIMIT, REMOVED_GUARD
from sandbox_executor.review_scoped_hand_back import retry_or_hand_back
from sandbox_executor.review_target import ReviewTarget
from sandbox_executor.review_turn_trace import REFUSED_TWICE, REWRITTEN_REQUEST_REFUSAL, full_suite_refusal
from sandbox_executor.turns import TurnResult

from tests.flow.helpers import _git
from tests.flow.review.test_adjudication_turn import _all_raise_nit, _only_first_re_raises, _rejecting_resolver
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
from tests.review_scoped_fixtures import claude_event, recorded_calls
from tests.test_review_scoped_guard import WIDE_RUN

APP = "src/app.py"
ENSEMBLE, CONTAINER = "ensemble", "container"
PATHS = (ENSEMBLE, CONTAINER)
UNMEASURED = "its commands were not measured"
STARTS = "one full review of head"
RECORD = "unmeasured_full_review_heads"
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

    def _dispatch(self, role: str, _runner: str, _model: str, args: list[str], *, result_file: str, **_: Any) -> int:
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
        if self.path == CONTAINER:
            context.dispatcher = self._dispatch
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


class _Crash(BaseException):
    pass


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("own_path", [True, False], ids=["own-checkpoint", "default-checkpoint"])
def test_a_head_gets_one_full_review_even_when_it_crashed_and_the_flow_resumed(
    work, monkeypatch, tmp_path, path, own_path
):
    context = _scoped_context(work)
    context.checkpoint_path = str(tmp_path / "flow.json") if own_path else None
    saved = Path(context.checkpoint_path or get_default_checkpoint_path(str(work), "default"))
    saved_heads: dict[int, Any] = {}

    def keep_saved_heads(call: int) -> None:
        saved_heads[call] = load_checkpoint(saved).context.review_state.get(RECORD) if saved.exists() else None

    crashed = _Reviews(path, _all_refused(), _Crash(), on_call=keep_saved_heads)
    with pytest.raises(_Crash):
        crashed.run(monkeypatch, context)
    resumed = _Reviews(path, _all_refused())
    resumed.head = crashed.head
    loaded = load_checkpoint(saved).context

    result = resumed.run(monkeypatch, loaded, max_iterations=2)

    assert crashed.shape == [(True, 1, 3), (False, 1, 3)]
    assert saved_heads == {1: None, 2: [crashed.head]}
    assert resumed.shape == [(True, 1, 3)]
    assert result["consensus"]["approved"] is False
    assert f"{REFUSED_TWICE}{UNMEASURED}" in "\n".join(review_summary_lines(result))
    already = f"Head {crashed.head} already had its one full review"
    assert_log_lines(loaded.logs, already, f"stands ({REFUSED_TWICE}{UNMEASURED}", "Halting review loop")


def test_a_new_head_gets_its_own_full_review(work, monkeypatch):
    context = _scoped_context(work)
    first = _Reviews(CONTAINER, _all_refused(), _all_clean())
    first.run(monkeypatch, context)
    _commit(work, "x = 3\n")
    second = _Reviews(CONTAINER, _all_refused(), _all_clean())

    result = second.run(monkeypatch, context)

    assert [call.scoped for call in (*first.calls, *second.calls)] == [True, False, True, False]
    assert context.review_state[RECORD] == [first.head, second.head]
    assert result["consensus"]["approved"] is True


@pytest.mark.parametrize("path", PATHS)
def test_no_full_review_starts_when_its_head_cannot_be_saved(work, monkeypatch, tmp_path, path):
    context = _scoped_context(work)
    (tmp_path / "file").write_text("", encoding="utf-8")
    context.checkpoint_path = str(tmp_path / "file" / "flow.json")
    reviews = _Reviews(path, _all_refused())

    result = reviews.run(monkeypatch, context)

    assert reviews.shape == [(True, 1, 3)]
    assert result["consensus"]["approved"] is False
    assert current_decision(context).scoped
    assert not context.review_state[RECORD]
    assert_log_lines(context.logs, "the checkpoint could not be saved", absent=[STARTS])


def _bash_refusal(command: str, expected: str, *records: dict[str, Any]) -> str:
    calls = recorded_calls(claude_event("Bash", command=command))
    refusal = full_suite_refusal([TurnResult(0, tool_calls=calls)], records)
    assert refusal is not None and expected in refusal
    return refusal


_REFUSALS = {
    "full-suite": _bash_refusal("uv run task test", FULL_SUITE),
    "removed-guard": _bash_refusal("env -u PYTEST_PLUGINS pytest", REMOVED_GUARD),
    "too-many-files": _bash_refusal("pytest tests/test_app.py", BEYOND_LIMIT, WIDE_RUN),
    "rewritten-request": REWRITTEN_REQUEST_REFUSAL,
}
_FAILURES = {
    "stall": "the reviewer was stopped (stall budget of 300 s exceeded)",
    "quota": "the reviewer exited with code 1 (quota: You've hit your monthly spend limit.)",
    "no-isolated-copy": isolation_failure_reason(CONCURRENT_ISOLATION_PREFIX, "no space left"),
}


def _other_failure(name: str, index: int) -> ReviewerResult:
    if name in _REFUSALS:
        return _twice_refused(index, _REFUSALS[name])
    return failed_reviewers(index, reason=_FAILURES[name])[0]


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("beside_unmeasured", [False, True], ids=["alone", "beside-unmeasured"])
@pytest.mark.parametrize("name", [*_REFUSALS, *_FAILURES])
def test_any_other_failure_ends_the_scoped_round_as_before(work, monkeypatch, path, name, beside_unmeasured):
    context = _scoped_context(work)
    alone = [_other_failure(name, index) for index in (1, 2, 3)]
    mixed = [_twice_refused(1), _other_failure(name, 2), clean_reviewer(3)]
    reviews = _Reviews(path, mixed if beside_unmeasured else alone)

    result = reviews.run(monkeypatch, context)

    assert reviews.shape == [(True, 1, 3)]
    assert result["consensus"]["approved"] is False
    assert RECORD not in context.review_state
    assert_log_lines(context.logs, absent=[STARTS])


@pytest.mark.parametrize("path", PATHS)
def test_a_failed_full_review_halts_with_its_own_result(work, monkeypatch, path):
    context = _scoped_context(work)
    reviews = _Reviews(path, _all_refused(), failed_reviewers(1, 2, 3))

    result = reviews.run(monkeypatch, context, max_iterations=2)

    assert reviews.shape == [(True, 1, 3), (False, 1, 3)]
    assert result["consensus"]["approved"] is False
    assert UNMEASURED not in " ".join(result["consensus_blockers"])
    assert_log_lines(context.logs, "Halting review loop")


@pytest.mark.parametrize(
    ("path", "scoped_round", "scoped_size"),
    [
        (ENSEMBLE, [_twice_refused(1)], 1),
        (CONTAINER, [clean_reviewer(1), clean_reviewer(2), _twice_refused(3)], 3),
    ],
    ids=PATHS,
)
def test_kept_approvals_of_a_selective_round_do_not_decide_the_full_review(
    work, monkeypatch, path, scoped_round, scoped_size
):
    context = _scoped_context(work)
    set_pass_reviewers(context, [clean_reviewer(1), clean_reviewer(2), objecting_reviewer(3)])
    reviews = _Reviews(path, scoped_round, [objecting_reviewer(1), clean_reviewer(2), clean_reviewer(3)])
    selective: list[bool] = []
    reviews.on_call = lambda _: selective.append(bool(delta_state_of(context).get("selective")))

    result = reviews.run(monkeypatch, context, first_iteration=2)

    assert reviews.shape == [(True, 2, scoped_size), (False, 2, 3)]
    assert selective == [True, False]
    assert [reviewer["verdict"] for reviewer in result["reviewers"]] == ["CHANGES_REQUESTED", "APPROVED", "APPROVED"]
    assert result["consensus"]["approved"] is False


@pytest.mark.parametrize("path", PATHS)
def test_the_full_review_of_an_adjudication_turn_keeps_its_size_and_the_kept_approvals(work, monkeypatch, path):
    context = _scoped_context(work)
    reviews = _Reviews(path, _all_raise_nit(), _only_first_re_raises(), _all_refused(1), _all_clean(1))

    result = reviews.run(monkeypatch, context, max_iterations=4, run_resolver_fn=_rejecting_resolver([]))

    assert reviews.shape[2:] == [(True, 3, 1), (False, 3, 1)]
    assert [reviewer["index"] for reviewer in result["reviewers"]] == [1, 2, 3]
    assert result["consensus"]["approved"] is True
    assert_log_lines(context.logs, "consensus is recomputed with the kept approvals of reviewer(s) 2, 3.")


def test_the_full_review_is_dispatched_with_the_test_selection_of_the_run(work, monkeypatch):
    context = _scoped_context(work)
    context.targeted_review_tests, context.review_scope_paths = True, [APP]
    reviews = _Reviews(CONTAINER, _all_refused(), _all_clean())

    reviews.run(monkeypatch, context)

    scoped, full = (call.args for call in reviews.calls)
    assert [arg for arg in scoped if not arg.startswith("--delta-request=")] == full
    assert {"--targeted-review-tests", f"--review-paths={APP}"} <= set(full)
