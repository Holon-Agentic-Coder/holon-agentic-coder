from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor.flow import FlowContext, run_review_loop
from sandbox_executor.flow.review.adjudication import _filter_adjudicated_findings, record_nit_rejections
from sandbox_executor.flow.review.adjudication_turn import _begin_pass, _begin_turn, _blockers_allow_turn
from sandbox_executor.flow.review.approval_revision import _PASS_INTENT_REVISION_KEY
from sandbox_executor.flow.review.delta_review import (
    SCOPED_CHAIN_LIMIT,
    addressed_findings,
    current_decision,
    delta_state_of,
)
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
from sandbox_executor.review_intent_section import intent_section_revision, render_intent_section
from sandbox_executor.review_report import FindingDisposition, with_reviewer_detail
from sandbox_executor.review_target import ReviewTarget

from tests.flow.helpers import _git
from tests.process_helpers import assert_log_lines
from tests.review_fakes import FakeEnsemble, clean_reviewer, install_fake_reviewers
from tests.review_flow_repo import build_flow_worktree
from tests.test_review_dispatch import EXEC_TARGET
from tests.test_review_loop import _ensemble_ctx, _LoopStubs

_NIT = ReviewFinding("nit", "src/app.py", 1, "Rename the helper.")
_REASON = "inaccurate"
_HALT = "no resolver pass applicable"
_TURN_LINE = "Adjudication turn after iteration 2: reviewer(s) 1 raised only finding(s) the resolver already rejected"
_KEEP_LINE = "re-running only them, keeping the approvals of reviewer(s) 2, 3."
_CLOSED_LINE = "closed the finding(s); consensus is recomputed with the kept approvals of reviewer(s) 2, 3."
_DROPPED_LINE = "Adjudication turn dropped: the reviewed diff moved; the full ensemble runs."
_PRIOR_HEADING = "### Previous Finding Dispositions (For Context — Still Raise If The Code Still Shows Them)"
_REJECTED_NIT_HEADING = "### Adjudicated Rejected Nit Findings (Already Adjudicated — Do Not Re-Raise)"

Round = Callable[[], list[ReviewerResult]]


def _nit_reviewer(index: int) -> ReviewerResult:
    parsed = ParsedTrailer(ReviewerVerdict.CHANGES_REQUESTED, ReviewCounts(nit=1), (_NIT,))
    return ReviewerResult.completed(index, "fake-agent", "fake-model", reviewer_report_rel(1, index), "report", parsed)


def _with_role(reviewer: ReviewerResult, role: str) -> ReviewerResult:
    roles = [{"role": role, "verdict": "CHANGES", "review": "Objects."}]
    return with_reviewer_detail(reviewer, {"roles": roles, "findings": [], "verified": []})


def _all_raise_nit() -> list[ReviewerResult]:
    return [_nit_reviewer(1), _nit_reviewer(2), _nit_reviewer(3)]


def _only_first_re_raises() -> list[ReviewerResult]:
    return [_nit_reviewer(1), clean_reviewer(2), clean_reviewer(3)]


def _single_clean() -> list[ReviewerResult]:
    return [clean_reviewer(1)]


def _single_re_raise() -> list[ReviewerResult]:
    return [_nit_reviewer(1)]


def _rejecting_resolver(calls: list[list[str]]):
    def resolver(target, iteration, findings, action_ids, rejected_findings):
        calls.append([row.summary for row in findings])
        rejection = {"disposition": "rejected", "rejection_reason": _REASON, "evidence": "src/app.py:1 is unchanged"}
        dispositions = [{"id": row.id, **rejection} for row in findings]
        return {"dispositions": dispositions, "head_sha": target.head_sha, "pushed": False}

    return resolver


def _run_rounds(tmp_path: Path, monkeypatch, rounds: Sequence[Round], ensemble_size: int = 3):
    pending = iter(rounds)
    fake = FakeEnsemble(lambda size: next(pending)())
    install_fake_reviewers(monkeypatch, fake)
    calls: list[list[str]] = []
    ctx = _ensemble_ctx(tmp_path)
    with _LoopStubs():
        res = run_review_loop(
            ctx,
            target=EXEC_TARGET,
            max_iterations=len(rounds) + 1,
            ensemble_size=ensemble_size,
            run_ensemble_fn=fake,
            run_resolver_fn=_rejecting_resolver(calls),
        )
    return res, ctx, [call["size"] for call in fake.calls], calls


def test_744_shape_runs_one_adjudication_turn_and_approves(tmp_path, monkeypatch):
    rounds = [_all_raise_nit, _only_first_re_raises, _single_clean]

    res, ctx, sizes, resolver_calls = _run_rounds(tmp_path, monkeypatch, rounds)

    assert sizes == [3, 3, 1]
    assert len(resolver_calls) == 1
    assert res["consensus"]["approved"] is True
    assert [reviewer["index"] for reviewer in res["reviewers"]] == [1, 2, 3]
    closed_line = f"Adjudication turn at iteration 3 {_CLOSED_LINE}"
    assert_log_lines(ctx.logs, _TURN_LINE, _KEEP_LINE, closed_line, absent=[_HALT])


def test_upheld_finding_reaches_the_resolver_and_a_second_re_raise_halts(tmp_path, monkeypatch):
    rounds = [_all_raise_nit, _only_first_re_raises, _single_re_raise, _only_first_re_raises]

    res, ctx, sizes, resolver_calls = _run_rounds(tmp_path, monkeypatch, rounds)

    assert sizes == [3, 3, 1, 3]
    assert resolver_calls == [[_NIT.summary], [_NIT.summary]]
    assert_log_lines(ctx.logs, "Adjudication turn at iteration 3 upheld 1 finding(s), sent to the resolver")
    assert sum("Adjudication turn after iteration" in line for line in ctx.logs) == 1
    assert_log_lines(ctx.logs, f"Halting review loop at iteration 4: verdict CHANGES_REQUESTED ({_HALT}")
    assert res["consensus"]["approved"] is False


@pytest.mark.parametrize(
    "second_round",
    [
        lambda: [_nit_reviewer(1), clean_reviewer(2), _with_role(clean_reviewer(3), "Security")],
        lambda: [_nit_reviewer(1), clean_reviewer(2), _with_role(clean_reviewer(3), "Correctness")],
        lambda: [_with_role(clean_reviewer(1), "Correctness"), clean_reviewer(2), clean_reviewer(3)],
    ],
    ids=["security-role-objects", "kept-role-objects", "role-without-finding"],
)
def test_no_turn_while_another_objection_stands(tmp_path, monkeypatch, second_round):
    res, ctx, sizes, _calls = _run_rounds(tmp_path, monkeypatch, [_all_raise_nit, second_round])

    assert sizes == [3, 3]
    halt_line = f"Halting review loop at iteration 2: verdict CHANGES_REQUESTED ({_HALT}"
    assert_log_lines(ctx.logs, halt_line, absent=["Adjudication turn"])
    assert res["consensus"]["approved"] is False


def test_an_ensemble_of_one_reviewer_never_takes_a_turn(tmp_path, monkeypatch):
    _res, ctx, sizes, _calls = _run_rounds(tmp_path, monkeypatch, [_single_re_raise, _single_re_raise], 1)

    assert sizes == [1, 1]
    halt_line = f"Halting review loop at iteration 2: verdict CHANGES_REQUESTED ({_HALT}"
    assert_log_lines(ctx.logs, halt_line, absent=["Adjudication turn"])


def test_an_unreadable_role_table_or_a_stranger_blocker_allows_no_turn():
    container = f"reviewer container reported ensemble verdict {ConsensusVerdict.CHANGES_REQUESTED}"
    assert _blockers_allow_turn(["reviewer 1 returned CHANGES_REQUESTED", container], [1])
    assert not _blockers_allow_turn(["reviewer 1 role table unreadable"], [1])
    assert not _blockers_allow_turn(["reviewer 2 Security role CHANGES"], [1])
    assert not _blockers_allow_turn(["2 reviewer verdict(s) returned; approval needs exactly 3"], [1])


def _container_rounds(sizes: list[str]):
    rounds = iter(
        [
            (_all_raise_nit(), ConsensusVerdict.CHANGES_REQUESTED),
            (_only_first_re_raises(), ConsensusVerdict.CHANGES_REQUESTED),
            (_single_clean(), ConsensusVerdict.CHANGES_REQUESTED),
        ]
    )

    def fake_dispatch(role, runner, model, args, **kwargs):
        sizes.extend(arg for arg in args if arg.startswith("--ensemble-size="))
        reviewers, verdict = next(rounds)
        Path(kwargs["result_file"]).write_text(json.dumps(serialize_review_outcome(reviewers, verdict)), "utf-8")
        return 1

    return fake_dispatch


def test_turn_over_the_review_loop_container_dispatches_one_reviewer(tmp_path, monkeypatch):
    install_fake_reviewers(monkeypatch)
    monkeypatch.delenv("HOLON_IN_SANDBOX", raising=False)
    monkeypatch.delenv("HOLON_ROLE", raising=False)
    sizes: list[str] = []
    ctx = _ensemble_ctx(tmp_path, dispatcher=_container_rounds(sizes))
    calls: list[list[str]] = []
    with _LoopStubs():
        res = run_review_loop(
            ctx, target=EXEC_TARGET, max_iterations=4, ensemble_size=3, run_resolver_fn=_rejecting_resolver(calls)
        )

    assert sizes == ["--ensemble-size=3", "--ensemble-size=3", "--ensemble-size=1"]
    assert res["consensus"]["approved"] is True
    assert res["consensus_blockers"] == []


def _turn_fixture(tmp_path: Path) -> tuple[Path, SimpleNamespace, _ReviewLoopState]:
    _origin, work = build_flow_worktree(tmp_path)
    head = _git(work, "rev-parse", "HEAD")
    context = FlowContext(repo_dir=str(work))
    context.intent_data["target_branch"] = "main"
    delta_state_of(context).update(
        last_reviewed_head=head, anchor_head=head, scoped_chain=SCOPED_CHAIN_LIMIT, last_critical=False
    )
    rt = SimpleNamespace(
        context=context,
        repo_dir=str(work),
        resolver_enabled=True,
        effective_dry_run=False,
        ensemble_size=3,
        pr_text=("Title", "Body"),
    )
    state = _ReviewLoopState.create(1, 5, False, review_target=EXEC_TARGET)
    state.iteration = 2
    state.resolved_target = ReviewTarget(EXEC_TARGET, EXEC_TARGET, head, base_branch="main")
    state.reviewers = _only_first_re_raises()
    rejection = FindingDisposition("R1-F1", "nit", _NIT.path, _NIT.line, _NIT.summary, rejection_reason=_REASON)
    record_nit_rejections(state.rejected_history, [rejection])
    return work, rt, state


def _take_turn(rt: SimpleNamespace, state: _ReviewLoopState) -> bool:
    adjudication = _filter_adjudicated_findings(state.reviewers, state.rejected_history)
    state.blockers = consensus_blockers(state.reviewers, None, adjudication)
    return _begin_turn(rt, state, adjudication, False)


def _commit_on(work: Path, rel: str, text: str) -> str:
    path = work / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    _git(work, "add", rel)
    _git(work, "commit", "-q", "-m", f"change {rel}")
    return _git(work, "rev-parse", "HEAD")


def _move_head(state: _ReviewLoopState, head: str) -> None:
    assert state.resolved_target is not None
    state.resolved_target = ReviewTarget(EXEC_TARGET, EXEC_TARGET, head, base_branch="main")


def test_turn_survives_a_ledger_only_commit_as_a_scoped_recheck_past_the_chain_limit(tmp_path):
    work, rt, state = _turn_fixture(tmp_path)
    assert _take_turn(rt, state)
    _move_head(state, _commit_on(work, "holon-knowledge/ledger/pending/turn.jsonl", "{}\n"))

    size, pr_text = _begin_pass(rt, state)

    decision = current_decision(rt.context)
    assert size == 1
    assert _REASON in pr_text[1]
    assert (decision.mode, decision.paths) == ("scoped", (_NIT.path,))
    assert decision.reason == "unchanged diff; recheck 1 finding file(s), 1 lines; adjudication turn"
    assert delta_state_of(rt.context)["scoped_chain"] == SCOPED_CHAIN_LIMIT
    assert f"rejected by the resolver ({_REASON})" in addressed_findings(rt.context)[0]["summary"]


def test_a_code_change_after_the_turn_drops_it(tmp_path):
    work, rt, state = _turn_fixture(tmp_path)
    assert _take_turn(rt, state)
    _move_head(state, _commit_on(work, "src/app.py", "x = 2\n"))

    size, _pr_text = _begin_pass(rt, state)

    assert size == 3
    assert "adjudication_turn" not in rt.context.review_state
    assert_log_lines(rt.context.logs, _DROPPED_LINE)


def test_a_finding_is_adjudicated_once(tmp_path):
    _work, rt, state = _turn_fixture(tmp_path)
    assert _take_turn(rt, state)
    rt.context.review_state.pop("adjudication_turn")

    assert not _take_turn(rt, state)


def test_pending_turn_survives_a_checkpoint_round_trip(tmp_path):
    _work, rt, state = _turn_fixture(tmp_path)
    assert _take_turn(rt, state)

    restored = FlowContext.from_dict(json.loads(json.dumps(rt.context.to_dict())))

    for key in ("adjudication_turn", "adjudicated_findings"):
        assert restored.review_state[key] == rt.context.review_state[key]
    assert restored.review_state["adjudication_turn"]["challenged"] == [1]


def _finding_reviewer(index: int, *findings: ReviewFinding) -> ReviewerResult:
    counts = ReviewCounts(
        critical=sum(1 for f in findings if f.severity == "critical"),
        important=sum(1 for f in findings if f.severity == "important"),
        nit=sum(1 for f in findings if f.severity == "nit"),
    )
    parsed = ParsedTrailer(ReviewerVerdict.CHANGES_REQUESTED, counts, tuple(findings))
    return ReviewerResult.completed(index, "fake-agent", "fake-model", reviewer_report_rel(1, index), "report", parsed)


def test_begin_pass_surfaces_prior_important_critical_and_applied_dispositions(tmp_path):
    _work, rt, state = _turn_fixture(tmp_path)
    state.rejected_history.clear()
    state.all_dispositions = [
        FindingDisposition(
            "R1-F1",
            "important",
            "src/auth.py",
            42,
            "Check token expiry.",
            disposition="rejected",
            rejection_reason="already validated in middleware",
        ),
        FindingDisposition(
            "R1-F2",
            "critical",
            "src/db.py",
            None,
            "Guard transaction rollback.",
            disposition="rejected",
            rejection_reason="handled by context manager",
        ),
        FindingDisposition(
            "R1-F3",
            "important",
            "src/api.py",
            10,
            "Return 404 on missing item.",
            disposition="applied",
        ),
    ]

    _size, pr_text = _begin_pass(rt, state)

    assert pr_text[0] == "Title"
    assert _PRIOR_HEADING in pr_text[1]
    assert (
        "- `R1-F1` (important, `src/auth.py:42`): Check token expiry. — rejected: `already validated in middleware`"
        in pr_text[1]
    )
    assert (
        "- `R1-F2` (critical, `src/db.py`): Guard transaction rollback. — rejected: `handled by context manager`"
        in pr_text[1]
    )
    assert "- `R1-F3` (important, `src/api.py:10`): Return 404 on missing item. — applied" in pr_text[1]


def test_begin_pass_does_not_duplicate_rejected_nits_in_prior_dispositions(tmp_path):
    _work, rt, state = _turn_fixture(tmp_path)
    rejected_nit = FindingDisposition(
        "R1-F1", "nit", _NIT.path, _NIT.line, _NIT.summary, disposition="rejected", rejection_reason=_REASON
    )
    important_rejected = FindingDisposition(
        "R1-F2",
        "important",
        "src/auth.py",
        12,
        "Check scope.",
        disposition="rejected",
        rejection_reason="enforced upstream",
    )

    state.all_dispositions = [rejected_nit]
    _size, pr_text_only_nit = _begin_pass(rt, state)
    assert _REJECTED_NIT_HEADING in pr_text_only_nit[1]
    assert _PRIOR_HEADING not in pr_text_only_nit[1]

    state.all_dispositions = [rejected_nit, important_rejected]
    _size, pr_text = _begin_pass(rt, state)
    before, after = pr_text[1].split(_PRIOR_HEADING, 1)
    assert _REJECTED_NIT_HEADING in before
    assert _NIT.summary in before
    assert pr_text[1].count(_NIT.summary) == 1
    assert _NIT.summary not in after
    assert "Check scope." in after
    assert "Check scope." not in before


def test_begin_pass_leaves_pr_text_byte_identical_when_all_dispositions_empty(tmp_path):
    _work, rt, state = _turn_fixture(tmp_path)
    state.rejected_history.clear()
    state.all_dispositions = []
    rt.pr_text = ("Title", "  Body with surrounding whitespace.\n\n")

    _size, pr_text = _begin_pass(rt, state)

    assert pr_text == rt.pr_text


def test_begin_pass_omits_backticks_for_blank_or_none_rejection_reason(tmp_path):
    _work, rt, state = _turn_fixture(tmp_path)
    state.rejected_history.clear()
    state.all_dispositions = [
        FindingDisposition(
            "R1-F1", "important", "src/a.py", 1, "First.", disposition="rejected", rejection_reason=None
        ),
        FindingDisposition("R1-F2", "important", "src/b.py", 2, "Second.", disposition="rejected", rejection_reason=""),
        FindingDisposition(
            "R1-F3", "critical", "src/c.py", 3, "Third.", disposition="rejected", rejection_reason="   "
        ),
    ]

    _size, pr_text = _begin_pass(rt, state)
    lines = pr_text[1].splitlines()

    assert ": ``" not in pr_text[1]
    assert "- `R1-F1` (important, `src/a.py:1`): First. — rejected" in lines
    assert "- `R1-F2` (important, `src/b.py:2`): Second. — rejected" in lines
    assert "- `R1-F3` (critical, `src/c.py:3`): Third. — rejected" in lines


def test_begin_pass_keeps_only_latest_disposition_for_same_signature(tmp_path):
    _work, rt, state = _turn_fixture(tmp_path)
    state.rejected_history.clear()
    state.all_dispositions = [
        FindingDisposition(
            "R1-F1",
            "important",
            "src/a.py",
            9,
            "Validate input.",
            disposition="rejected",
            rejection_reason="initial reason",
        ),
        FindingDisposition("R2-F4", "important", "src/a.py", 9, "Validate input.", disposition="applied"),
    ]

    _size, pr_text = _begin_pass(rt, state)

    assert "R1-F1" not in pr_text[1]
    assert "initial reason" not in pr_text[1]
    assert "- `R2-F4` (important, `src/a.py:9`): Validate input. — applied" in pr_text[1]


def test_important_and_critical_rejected_findings_are_never_suppressed(tmp_path):
    _work, _rt, state = _turn_fixture(tmp_path)
    state.rejected_history.clear()
    important_finding = ReviewFinding("important", "src/auth.py", 15, "Enforce permission check.")
    critical_finding = ReviewFinding("critical", "src/db.py", 88, "Prevent SQL injection.")
    dispositions = [
        FindingDisposition(
            "R1-F1",
            "important",
            important_finding.path,
            important_finding.line,
            important_finding.summary,
            disposition="rejected",
            rejection_reason="claimed safe",
        ),
        FindingDisposition(
            "R1-F2",
            "critical",
            critical_finding.path,
            critical_finding.line,
            critical_finding.summary,
            disposition="rejected",
            rejection_reason="claimed safe",
        ),
    ]
    state.all_dispositions.extend(dispositions)
    record_nit_rejections(state.rejected_history, dispositions)
    reviewers = [_finding_reviewer(1, important_finding, critical_finding), clean_reviewer(2), clean_reviewer(3)]

    adjudication = _filter_adjudicated_findings(reviewers, state.rejected_history)

    assert adjudication.suppressed == ()
    assert {row.summary for row in adjudication.actionable} == {important_finding.summary, critical_finding.summary}


def test_begin_pass_and_record_turn_bind_to_prompt_captured_revision_not_head_ledger(tmp_path):
    work, rt, state = _turn_fixture(tmp_path)
    rt.context.intent_branch = "I-1-turn"
    rt.context.intent_data.update({"branch": "I-1-turn", "goal": "Old goal"})
    amended_row = {
        "branch": "I-1-turn",
        "status": "amended",
        "amended_at": "2026-01-01T00:00:00Z",
        "ledger_revision": 2,
        "goal": "New goal",
    }
    head = _commit_on(work, "holon-knowledge/ledger/intents.jsonl", json.dumps(amended_row) + "\n")
    _move_head(state, head)
    expected_old = intent_section_revision(render_intent_section(rt.context.intent_data, str(work)))

    _begin_pass(rt, state)
    assert rt.context.review_state[_PASS_INTENT_REVISION_KEY] == expected_old
    assert _take_turn(rt, state)
    assert rt.context.review_state["adjudication_turn"]["intent_revision"] == expected_old

    size, _pr_text = _begin_pass(rt, state)
    assert size == 3
    assert "adjudication_turn" not in rt.context.review_state


def test_pending_turn_dropped_when_checkpoint_intent_text_changes(tmp_path):
    work, rt, state = _turn_fixture(tmp_path)
    rt.context.intent_branch = "I-1-turn"
    rt.context.intent_data.update({"branch": "I-1-turn", "goal": "First goal"})
    amended_row = {
        "branch": "I-1-turn",
        "status": "amended",
        "amended_at": "2026-01-01T00:00:00Z",
        "ledger_revision": 2,
        "goal": "First goal",
    }
    head = _commit_on(work, "holon-knowledge/ledger/intents.jsonl", json.dumps(amended_row) + "\n")
    _move_head(state, head)

    _begin_pass(rt, state)
    assert _take_turn(rt, state)
    rt.context.intent_data["goal"] = "Changed goal"

    size, _pr_text = _begin_pass(rt, state)
    assert size == 3
    assert "adjudication_turn" not in rt.context.review_state
