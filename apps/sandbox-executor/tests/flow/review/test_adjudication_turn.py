from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext, run_review_loop
from sandbox_executor.flow.review.adjudication import _filter_adjudicated_findings
from sandbox_executor.flow.review.adjudication_turn import (
    _begin_pass,
    _begin_turn,
    _merge_turn_reviewers,
    _settle_and_adjudicate,
)
from sandbox_executor.flow.review.delta_review import SCOPED_CHAIN_LIMIT, current_decision, delta_state_of
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.review.verdict import consensus_blockers
from sandbox_executor.review_ensemble import (
    ConsensusVerdict,
    ParsedTrailer,
    ReviewCounts,
    ReviewerResult,
    ReviewerVerdict,
    ReviewFinding,
    reviewer_report_rel,
    serialize_review_outcome,
)
from sandbox_executor.review_report import FindingDisposition, finding_signature, with_reviewer_detail
from sandbox_executor.review_target import ReviewTarget

from tests.flow.helpers import _git
from tests.review_fakes import FakeEnsemble, clean_reviewer, install_fake_reviewers
from tests.review_loop_stubs import EXEC_TARGET, _ensemble_ctx, _LoopStubs

APP = "src/app.py"
NIT_SUMMARY = "Rename the helper."
REJECTION = "inaccurate"
HALT = "no resolver pass applicable"
TURN_LOG = "[Review Loop] Adjudication turn after iteration 2: reviewer(s) 1 raised only finding(s) the resolver"
RECHECK_REASON = "unchanged diff; recheck 1 finding file(s), 3 lines; adjudication turn"


def _nit_reviewer(index: int = 1) -> ReviewerResult:
    finding = ReviewFinding("nit", APP, 3, NIT_SUMMARY)
    parsed = ParsedTrailer(ReviewerVerdict.CHANGES_REQUESTED, ReviewCounts(nit=1), (finding,))
    return ReviewerResult.completed(index, "fake-agent", "fake-model", reviewer_report_rel(1, index), "report", parsed)


def _with_role(result: ReviewerResult, role: str, verdict: str) -> ReviewerResult:
    roles = [{"role": role, "verdict": verdict, "review": "Checked the handler."}]
    return with_reviewer_detail(result, {"roles": roles, "findings": [], "verified": []})


def _disputed() -> list[ReviewerResult]:
    return [_nit_reviewer(1), clean_reviewer(2), clean_reviewer(3)]


def _scripted(*rounds: list[ReviewerResult]) -> FakeEnsemble:
    queue = list(rounds)
    return FakeEnsemble(lambda size: queue.pop(0) if queue else [clean_reviewer(i) for i in range(1, size + 1)])


def _rejecting_resolver(calls: list[dict[str, Any]]):
    def resolver(target, iteration, findings, action_ids, rejected_findings):
        calls.append({"iteration": iteration, "findings": list(findings)})
        dispositions = [{"id": row.id, "disposition": "rejected", "rejection_reason": REJECTION} for row in findings]
        return {"dispositions": dispositions, "head_sha": target.head_sha, "pushed": False}

    return resolver


def _run_loop(tmp_path: Path, monkeypatch, fake: FakeEnsemble | None, max_iterations: int, **kwargs: Any):
    if fake is not None:
        install_fake_reviewers(monkeypatch, fake)
    calls: list[dict[str, Any]] = []
    ctx = _ensemble_ctx(tmp_path, **kwargs.pop("ctx_kwargs", {}))
    with _LoopStubs():
        res = run_review_loop(
            ctx,
            target=EXEC_TARGET,
            max_iterations=max_iterations,
            ensemble_size=kwargs.pop("ensemble_size", 3),
            run_ensemble_fn=fake,
            run_resolver_fn=_rejecting_resolver(calls),
        )
    return res, calls, ctx


def _sizes(fake: FakeEnsemble) -> list[int]:
    return [call["size"] for call in fake.calls]


def _logged(ctx: FlowContext, text: str) -> list[str]:
    return [line for line in ctx.logs if text in line]


def test_a_nit_only_dispute_runs_one_reviewer_and_keeps_the_other_approvals(tmp_path, monkeypatch):
    fake = _scripted(_disputed(), _disputed(), [clean_reviewer(1)])
    res, calls, ctx = _run_loop(tmp_path, monkeypatch, fake, 3)

    assert _sizes(fake) == [3, 3, 1]
    assert len(calls) == 1
    assert not _logged(ctx, HALT)
    assert _logged(
        ctx, f"{TURN_LOG} already rejected (R1-F1); re-running only them, keeping the approvals of reviewer(s) 2, 3."
    )
    assert _logged(ctx, "Adjudication turn at iteration 3 closed the finding(s); consensus is recomputed")
    assert [reviewer["index"] for reviewer in res["reviewers"]] == [1, 2, 3]
    assert res["ensemble_verdict"] == "APPROVED"
    assert res["consensus"]["approved"] is True


def test_an_upheld_finding_reaches_the_resolver_and_a_second_re_raise_halts(tmp_path, monkeypatch):
    fake = _scripted(_disputed(), _disputed(), [_nit_reviewer(1)], _disputed())
    res, calls, ctx = _run_loop(tmp_path, monkeypatch, fake, 5)

    assert _sizes(fake) == [3, 3, 1, 3]
    assert _logged(ctx, "Adjudication turn at iteration 3 upheld 1 finding(s), sent to the resolver")
    assert [call["iteration"] for call in calls] == [1, 3]
    assert [row.summary for row in calls[1]["findings"]] == [NIT_SUMMARY]
    assert len(_logged(ctx, "Adjudication turn after iteration")) == 1
    assert _logged(ctx, f"Halting review loop at iteration 4: verdict CHANGES_REQUESTED ({HALT}")
    assert res["consensus"]["approved"] is False


@pytest.mark.parametrize(
    "second",
    [
        [_nit_reviewer(1), _with_role(clean_reviewer(2), "Security", "CHANGES"), clean_reviewer(3)],
        [_nit_reviewer(1), _with_role(clean_reviewer(2), "Correctness", "CHANGES"), clean_reviewer(3)],
        [_with_role(clean_reviewer(1), "Correctness", "CHANGES"), clean_reviewer(2), clean_reviewer(3)],
        [_nit_reviewer(1), _nit_reviewer(2), _nit_reviewer(3)],
    ],
    ids=["security-role-objects", "kept-role-objects", "role-objects-without-finding", "no-kept-approval-left"],
)
def test_no_turn_while_another_objection_stands(tmp_path, monkeypatch, second):
    fake = _scripted(_disputed(), second)
    res, _calls, ctx = _run_loop(tmp_path, monkeypatch, fake, 3)

    assert _sizes(fake)[:2] == [3, 3]
    assert not _logged(ctx, "Adjudication turn")
    assert _logged(ctx, f"Halting review loop at iteration 2: verdict CHANGES_REQUESTED ({HALT}")
    assert res["consensus"]["approved"] is False


def test_an_ensemble_of_one_reviewer_never_takes_a_turn(tmp_path, monkeypatch):
    fake = _scripted([_nit_reviewer(1)], [_nit_reviewer(1)])
    res, _calls, ctx = _run_loop(tmp_path, monkeypatch, fake, 3, ensemble_size=1)

    assert _sizes(fake) == [1, 1]
    assert not _logged(ctx, "Adjudication turn")
    assert _logged(ctx, HALT)
    assert res["consensus"]["approved"] is False


def _container_rounds(single_verdict: ConsensusVerdict, dispatched: list[list[str]]):
    rounds = [
        (_disputed(), ConsensusVerdict.CHANGES_REQUESTED),
        (_disputed(), ConsensusVerdict.CHANGES_REQUESTED),
        ([clean_reviewer(1)], single_verdict),
    ]

    def fake_dispatch(role, runner, model, args, **kwargs):
        dispatched.append(list(args))
        reviewers, verdict = rounds.pop(0)
        payload = serialize_review_outcome(reviewers, verdict)
        Path(kwargs["result_file"]).write_text(json.dumps(payload), encoding="utf-8")
        return 1

    return fake_dispatch


@pytest.mark.parametrize("single_verdict", [ConsensusVerdict.CHANGES_REQUESTED, ConsensusVerdict.PENDING_CI])
def test_the_turn_runs_over_the_review_loop_container(tmp_path, monkeypatch, single_verdict):
    install_fake_reviewers(monkeypatch)
    monkeypatch.delenv("HOLON_IN_SANDBOX", raising=False)
    monkeypatch.delenv("HOLON_ROLE", raising=False)
    dispatched: list[list[str]] = []
    dispatcher = _container_rounds(single_verdict, dispatched)
    res, calls, ctx = _run_loop(tmp_path, monkeypatch, None, 3, ctx_kwargs={"dispatcher": dispatcher})

    sizes = [arg for args in dispatched for arg in args if arg.startswith("--ensemble-size=")]
    assert sizes == ["--ensemble-size=3", "--ensemble-size=3", "--ensemble-size=1"]
    assert len(calls) == 1
    assert _logged(ctx, TURN_LOG)
    assert [reviewer["index"] for reviewer in res["reviewers"]] == [1, 2, 3]
    assert res["consensus"]["approved"] is True


def _rejected_nit() -> FindingDisposition:
    return FindingDisposition("R1-F1", "nit", APP, 3, NIT_SUMMARY, rejection_reason=REJECTION)


def _disputed_state(head: str, reviewers: list[ReviewerResult] | None = None) -> tuple[_ReviewLoopState, Any]:
    state = _ReviewLoopState.create(1, 5, False, review_target="feature")
    state.iteration = 2
    state.resolved_target = ReviewTarget(raw="feature", head_branch="feature", head_sha=head)
    state.reviewers = reviewers or _disputed()
    disposition = _rejected_nit()
    state.rejected_history = {finding_signature("nit", APP, 3, NIT_SUMMARY): disposition}
    adjudication = _filter_adjudicated_findings(state.reviewers, state.rejected_history)
    state.blockers = consensus_blockers(state.reviewers, None, adjudication)
    return state, adjudication


def _runtime(context: FlowContext, repo_dir: str) -> SimpleNamespace:
    return SimpleNamespace(
        context=context,
        repo_dir=repo_dir,
        ensemble_size=3,
        pr_text=("Title", "Body"),
        resolver_enabled=True,
        effective_dry_run=False,
    )


def _commit(repo: Path, files: dict[str, str], message: str) -> str:
    for rel, content in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _app(changed: str = "app 3 changed\napp 3 added\n") -> str:
    return "".join(f"app {n}\n" for n in range(10)).replace("app 3\n", changed)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    _commit(work, {APP: _app("app 3\n")}, "base")
    _git(work, "update-ref", "refs/remotes/origin/main", "main")
    _git(work, "checkout", "-q", "-b", "feature")
    _commit(work, {APP: _app()}, "feature")
    return work


def _turn_on(repo: Path) -> tuple[SimpleNamespace, _ReviewLoopState]:
    context = FlowContext(repo_dir=str(repo))
    context.intent_data["target_branch"] = "main"
    head = _git(repo, "rev-parse", "HEAD")
    delta_state_of(context).update(
        last_reviewed_head=head, anchor_head=head, scoped_chain=SCOPED_CHAIN_LIMIT, last_critical=False
    )
    rt = _runtime(context, str(repo))
    state, adjudication = _disputed_state(head)
    assert _begin_turn(rt, state, adjudication, False)
    return rt, state


def _move_to(state: _ReviewLoopState, head: str) -> None:
    assert state.resolved_target is not None
    state.resolved_target = dataclasses.replace(state.resolved_target, head_sha=head)
    state.iteration += 1


def test_a_ledger_only_commit_keeps_the_turn_as_a_scoped_recheck_past_the_chain_limit(repo):
    rt, state = _turn_on(repo)
    _move_to(state, _commit(repo, {"holon-knowledge/ledger/ledger.jsonl": "{}\n"}, "ledger"))

    size, pr_text = _begin_pass(rt, state)

    decision = current_decision(rt.context)
    assert size == 1
    assert (decision.mode, decision.reason, decision.paths) == ("scoped", RECHECK_REASON, (APP,))
    addressed = delta_state_of(rt.context)["current"]["addressed"]
    assert addressed[0]["summary"].startswith(f"rejected by the resolver ({REJECTION}); uphold only if")
    assert "R1-F1" in pr_text[1]


def test_a_code_change_drops_the_turn_and_the_full_ensemble_runs(repo):
    rt, state = _turn_on(repo)
    _move_to(state, _commit(repo, {APP: _app("app 3 fixed\n")}, "fix"))

    size, _pr_text = _begin_pass(rt, state)

    assert size == 3
    assert "adjudication_turn" not in rt.context.review_state
    assert _logged(rt.context, "Adjudication turn dropped: the reviewed diff moved; the full ensemble runs.")


def test_the_pending_turn_survives_a_checkpoint_round_trip(tmp_path):
    context = FlowContext(repo_dir=str(tmp_path))
    state, adjudication = _disputed_state("a" * 40)
    assert _begin_turn(_runtime(context, str(tmp_path)), state, adjudication, False)

    restored = FlowContext.from_dict(json.loads(json.dumps(context.to_dict())))

    for key in ("adjudication_turn", "adjudicated_findings"):
        assert restored.review_state[key] == context.review_state[key]
    size, _pr_text = _begin_pass(_runtime(restored, str(tmp_path)), state)
    assert size == 1
    state.reviewers = [clean_reviewer(1)]
    assert _settle_and_adjudicate(restored, state).suppressed == ()
    assert [result.index for result in state.reviewers] == [1, 2, 3]


def test_a_finding_is_adjudicated_at_most_once(tmp_path):
    context = FlowContext(repo_dir=str(tmp_path))
    rt = _runtime(context, str(tmp_path))
    state, adjudication = _disputed_state("a" * 40)
    assert _begin_turn(rt, state, adjudication, False)
    context.review_state.pop("adjudication_turn")
    assert not _begin_turn(rt, state, adjudication, False)


@pytest.mark.parametrize(
    "change",
    [
        {"blockers": ["reviewer 1 role table unreadable"]},
        {"blockers": ["reviewer container reported ensemble verdict FAILED"]},
        {"tests_failed": True},
        {"is_dirty": True},
        {"iteration": 5},
    ],
    ids=["unreadable-role-table", "failed-container", "tests-failed", "dirty-tree", "last-iteration"],
)
def test_any_other_blocker_refuses_the_turn(tmp_path, change):
    state, adjudication = _disputed_state("a" * 40)
    blockers = change.pop("blockers", [])
    state.blockers.extend(blockers)
    for field, value in change.items():
        setattr(state, field, value)
    assert not _begin_turn(_runtime(FlowContext(repo_dir=str(tmp_path)), str(tmp_path)), state, adjudication, False)


def test_a_ci_finding_refuses_the_turn(tmp_path):
    state, adjudication = _disputed_state("a" * 40)
    assert not _begin_turn(_runtime(FlowContext(repo_dir=str(tmp_path)), str(tmp_path)), state, adjudication, True)


def test_a_partial_re_run_keeps_only_the_re_run_reviewers():
    turn = {"challenged": [1], "kept": []}
    rerun = [clean_reviewer(1), clean_reviewer(2)]
    assert _merge_turn_reviewers(turn, rerun) == rerun
