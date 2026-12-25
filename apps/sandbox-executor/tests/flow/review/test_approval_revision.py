from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.cli.commands._flow_resume_guard import choose_resume_stage
from sandbox_executor.cli.commands._flow_terminal_gate import GateSeams, evaluate_terminal_gate
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.calibrate_staleness import head_move_since_calibration
from sandbox_executor.flow.child_progress import MERGED, PROGRESS_KEY
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.pr_halt import hold_halted_pr, is_flow_approved
from sandbox_executor.flow.review.adjudication_turn import _reviewed_diff_unchanged
from sandbox_executor.flow.review.approval_carry_over import decide_carry_over, merged_head_coverage
from sandbox_executor.flow.review.approval_coverage import BOOKKEEPING, approval_covers
from sandbox_executor.flow.review.approval_fingerprint import (
    _own_amendment_branches,
    approval_fingerprint_of,
    approval_record,
    is_bookkeeping_only_move,
)
from sandbox_executor.flow.review.approval_gates import (
    DiffGate,
    IterationGates,
    diff_gate_holds,
    gates_summary,
    record_diff_gate,
    record_iteration_gates,
    reusable_approved_reviewers,
)
from sandbox_executor.flow.review.approval_revision import (
    _AMENDED,
    _UNKNOWN_REVISION,
    _approval_counts,
    _Ledger,
    _newest_amendment_revision,
    _seen_intent_revision,
)
from sandbox_executor.flow.review.consensus_withdrawal import WithdrawalSeams
from sandbox_executor.flow.review.merged_head_gate import MergedHeadSeams
from sandbox_executor.flow.review.stall_guard import _flow_model_stall_seconds, _stall_retry_refusal
from sandbox_executor.flow.review_restart import _REVISION_WITHDRAWALS, _git_bookkeeping_move, stage5_merged_head_gate
from sandbox_executor.flow.stages.split_resume_stage import _amendment_newer_than_approval

from tests.cli.test_flow_terminal_gate import CALIBRATION_PATH, EXECUTION_BRANCH, FakeGh, _view_payload
from tests.flow.helpers import _git
from tests.review_fakes import clean_reviewer

LEDGER = "holon-knowledge/ledger/intents.jsonl"
INTENT_BRANCH = "I-1-greet"
PLAN_BRANCH = f"{INTENT_BRANCH}/P-2-AAA-BBB/_"
FIRST, SECOND = "2026-01-01T00:00:00Z@2", "2026-01-02T00:00:00Z@3"
UNFETCHED = "1" * 40


@dataclass
class ApprovedFlow:
    repo: Path
    context: FlowContext

    @property
    def host(self) -> str:
        return str(self.repo)

    @property
    def head(self) -> str:
        return _git(self.repo, "rev-parse", "HEAD")

    def code(self, text: str) -> str:
        (self.repo / "src" / "app.py").write_text(text, encoding="utf-8")
        _git(self.repo, "commit", "-q", "-am", f"code {text.strip()}")
        return self.head

    def row(self, **fields: Any) -> str:
        with (self.repo / LEDGER).open("a", encoding="utf-8") as ledger:
            ledger.write(json.dumps({"branch": INTENT_BRANCH, **fields}) + "\n")
        _git(self.repo, "add", LEDGER)
        _git(self.repo, "commit", "-q", "-m", "intent: record a row")
        return self.head

    def amend(self, revision: str) -> str:
        amended_at, _, number = revision.partition("@")
        return self.row(status="amended", amended_at=amended_at, ledger_revision=int(number), goal=f"goal {number}")

    def record(self, head: str, **stored: Any) -> dict[str, Any]:
        fingerprint = approval_fingerprint_of(self.host, head, "main")
        return {"reviewed_head": head, "fingerprint": fingerprint, "base_branch": "main", **stored}

    def counts(self, record: dict[str, Any], head: str | None = None) -> tuple[bool, str]:
        standing = _approval_counts(self.context, self.host, head or self.head, record)
        return standing.counts, standing.how


def _split_execute_result() -> StageResult:
    progress = [{"index": 1, "slug": "lexer", "intent_branch": f"{PLAN_BRANCH[:-2]}--1-lexer/_", "status": MERGED}]
    payload = {"decomposed": True, "plan_branch": PLAN_BRANCH, PROGRESS_KEY: progress}
    return StageResult(FlowStage.EXECUTE, StageStatus.SUCCESS, payload=payload)


@pytest.fixture(params=["unsplit", "split"])
def flow(request: pytest.FixtureRequest, tmp_path: Path) -> ApprovedFlow:
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "base.py").write_text("base = 1\n", encoding="utf-8")
    _git(tmp_path, "add", "src")
    _git(tmp_path, "commit", "-q", "-m", "base")
    _git(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(tmp_path, "checkout", "-q", "-b", "work")
    (tmp_path / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / LEDGER).parent.mkdir(parents=True)
    (tmp_path / LEDGER).write_text(json.dumps({"branch": INTENT_BRANCH, "status": "created"}) + "\n", encoding="utf-8")
    _git(tmp_path, "add", "src", LEDGER)
    _git(tmp_path, "commit", "-q", "-m", "work")
    intent = {"branch": INTENT_BRANCH, "target_branch": "main", "goal": "Greet"}
    context = FlowContext(intent_data=intent, target_worktree=str(tmp_path), intent_branch=INTENT_BRANCH)
    if request.param == "split":
        context.plan_branch = PLAN_BRANCH
        context.stage_results[FlowStage.EXECUTE.value] = _split_execute_result()
    return ApprovedFlow(tmp_path, context)


def test_an_approval_of_the_original_intent_counts_while_no_amendment_row_is_added(flow: ApprovedFlow) -> None:
    approved = flow.record(flow.head)

    assert _newest_amendment_revision(flow.context, flow.host, flow.head) is None
    assert flow.counts(approved) == (True, "same_head")
    flow.row(status="review")
    assert flow.counts(approved) == (True, "bookkeeping_only")
    flow.row(status="amended", branch="I-9-other", amended_at="2026-01-05T00:00:00Z", ledger_revision=2)
    assert flow.counts(approved) == (True, "bookkeeping_only")


def test_an_amendment_row_added_after_the_approval_withdraws_it_on_an_equal_fingerprint(flow: ApprovedFlow) -> None:
    approved = flow.record(flow.head)

    amended_head = flow.amend(FIRST)

    assert approved["fingerprint"] == approval_fingerprint_of(flow.host, amended_head, "main")
    assert flow.counts(approved) == (False, "amended")
    assert _newest_amendment_revision(flow.context, flow.host, amended_head) == FIRST


def test_a_stored_revision_counts_only_while_it_is_the_newest_amendment_row(flow: ApprovedFlow) -> None:
    reviewed = flow.amend(FIRST)
    approved = flow.record(reviewed, intent_revision=FIRST)

    assert flow.counts(approved) == (True, "same_head")
    flow.row(status="review")
    assert flow.counts(approved) == (True, "bookkeeping_only")
    changed_head = flow.code("x = 2\n")
    assert flow.counts(approved) == (False, "changed")
    assert flow.counts(flow.record(changed_head, intent_revision=FIRST)) == (True, "same_head")
    flow.amend(SECOND)
    assert flow.counts(approved) == (False, "amended")
    assert flow.counts(flow.record(changed_head, intent_revision=FIRST)) == (False, "amended")


def test_an_approval_without_a_stored_revision_counts_when_the_only_amendment_row_is_older(flow: ApprovedFlow) -> None:
    approved = flow.record(flow.amend(FIRST))

    flow.row(status="review")

    assert flow.counts(approved) == (True, "bookkeeping_only")


@pytest.mark.parametrize("stored", [{}, {"intent_revision": FIRST}], ids=["no-stored-revision", "stored-revision"])
def test_an_unreadable_ledger_never_lets_an_approval_count(flow: ApprovedFlow, stored: dict[str, str]) -> None:
    approved = flow.record(flow.amend(FIRST), **stored)

    assert _newest_amendment_revision(flow.context, flow.host, UNFETCHED) is _Ledger.UNREADABLE
    assert flow.counts(approved, UNFETCHED) == (False, _UNKNOWN_REVISION)
    unfetched_approval = {**approved, "reviewed_head": UNFETCHED}
    assert flow.counts(unfetched_approval) == ((True, "same_fingerprint") if stored else (False, _UNKNOWN_REVISION))


def test_an_approval_naming_an_unfetched_commit_counts_only_when_the_head_holds_no_amendment_row(
    flow: ApprovedFlow,
) -> None:
    approved = {**flow.record(flow.head), "reviewed_head": UNFETCHED}

    assert flow.counts(approved) == (True, "same_fingerprint")
    flow.amend(FIRST)
    assert flow.counts(approved) == (False, _UNKNOWN_REVISION)


def test_the_stored_revision_survives_the_gate_record_and_reaches_the_gates_summary(flow: ApprovedFlow) -> None:
    head = flow.amend(FIRST)
    gate = DiffGate(True, head, approval_fingerprint_of(flow.host, head, "main"), "main", intent_revision=FIRST)

    record_diff_gate(flow.context, gate)

    assert DiffGate.from_dict(gate.to_dict()) == gate
    assert gates_summary(flow.context)["diff"]["intent_revision"] == FIRST
    assert "intent_revision" not in DiffGate(True, head).to_dict()
    assert flow.counts(gates_summary(flow.context)["diff"]) == (True, "same_head")
    assert approval_record({"target_commit": head, "intent_revision": FIRST})["intent_revision"] == FIRST
    assert "intent_revision" not in approval_record({"target_commit": head})


def test_an_approving_pass_stores_the_revision_only_when_an_amendment_row_was_seen(flow: ApprovedFlow) -> None:
    reviewers = [clean_reviewer(1), clean_reviewer(2)]

    record_iteration_gates(flow.context, IterationGates(flow.head, 1, reviewers, 2, True, (), True), None)
    assert "intent_revision" not in flow.context.review_state["gates"]["diff"]
    assert _seen_intent_revision(flow.context, flow.host, flow.head) == {}

    amended_head = flow.amend(FIRST)
    record_iteration_gates(flow.context, IterationGates(amended_head, 2, reviewers, 2, True, (), True), None)
    assert flow.context.review_state["gates"]["diff"]["intent_revision"] == FIRST
    assert _seen_intent_revision(flow.context, flow.host, amended_head) == {"intent_revision": FIRST}


def _approved_everywhere(flow: ApprovedFlow) -> str:
    head, context = flow.head, flow.context
    fingerprint = approval_fingerprint_of(flow.host, head, "main")
    consensus = {"approved": True, "target_commit": head, "approval_fingerprint": fingerprint, "base_branch": "main"}
    context.execution_branch = "work"
    context.stage_results["review"] = StageResult(
        FlowStage.REVIEW, StageStatus.APPROVED, payload={"consensus": consensus, "pr": {"pr_number": 7}}
    )
    reviewers = [clean_reviewer(1), clean_reviewer(2)]
    facts = IterationGates(head, 1, reviewers, 2, True, (), True, base_branch="main")
    record_iteration_gates(context, facts, None)
    stalled = {"head_sha": head, "stall_budget_seconds": _flow_model_stall_seconds(context), "message": "stalled"}
    context.review_state["review_stall_stop"] = stalled
    return head


def _reviewer_reuse(flow: ApprovedFlow, _approved: str) -> bool:
    return reusable_approved_reviewers(flow.context, flow.host, flow.head, 2) is not None


def _adjudication_turn(flow: ApprovedFlow, approved: str) -> bool:
    runtime = SimpleNamespace(context=flow.context, repo_dir=flow.host)
    turn = {"head": approved, "fingerprint": approval_fingerprint_of(flow.host, approved, "main")}
    return _reviewed_diff_unchanged(runtime, SimpleNamespace(effective_base_branch="main"), turn, flow.head)


def _carry_over(flow: ApprovedFlow, _approved: str) -> bool:
    consensus = flow.context.stage_results["review"].payload["consensus"]
    return decide_carry_over(flow.context, consensus, flow.head, "main") is not None


def _merged_head_coverage(flow: ApprovedFlow, approved: str) -> bool:
    return merged_head_coverage(flow.context, approved, flow.head)[0] in ("same_head", "bookkeeping_only")


def _resume_coverage(flow: ApprovedFlow, _approved: str) -> bool:
    asked = SimpleNamespace(from_stage="review", checkpoint="saved.json", dry_run=False)
    return choose_resume_stage(asked, flow.context, head_reader=lambda *_: flow.head)[0] == "calibrate"


def _amended_split_resume(flow: ApprovedFlow, _approved: str) -> bool:
    _git(flow.repo, "update-ref", "refs/remotes/origin/work", "HEAD")
    return not _amendment_newer_than_approval(flow.context)


def _stall_retry(flow: ApprovedFlow, _approved: str) -> bool:
    state = SimpleNamespace(reviewed_head_sha=flow.head, first_label=1, last_label=3, review_target="work")
    return _stall_retry_refusal(flow.context, flow.host, state) is not None


def _calibration_head_move(flow: ApprovedFlow, approved: str) -> bool:
    return not head_move_since_calibration(flow.host, approved, flow.head, "main").moved


def _terminal_gate(flow: ApprovedFlow, approved: str) -> bool:
    gh = FakeGh(view=(0, _view_payload(headRefOid=flow.head)), diff=(0, f"{CALIBRATION_PATH}\nsrc/app.py\n"))
    adapter = GitHubAdapter(repo_dir=flow.host, run=gh)
    seams = GateSeams(adapter, read_carried_report=lambda *_: f"- **Evaluated Commit SHA:** {approved}\n")
    verdict = evaluate_terminal_gate(seams, EXECUTION_BRANCH, None)
    assert verdict.ready or "the intent was amended after the approval" in verdict.cause
    return verdict.ready


CONSUMERS: list[Any] = [
    pytest.param(lambda flow, _approved: diff_gate_holds(flow.context, flow.host, flow.head), id="diff_gate"),
    _reviewer_reuse,
    _adjudication_turn,
    _carry_over,
    _merged_head_coverage,
    _resume_coverage,
    _amended_split_resume,
    _stall_retry,
    _calibration_head_move,
    _terminal_gate,
]


@pytest.mark.parametrize("amended", [True, False], ids=["amendment-row-newer", "no-amendment-row"])
@pytest.mark.parametrize("consumer", CONSUMERS, ids=lambda consumer: consumer.__name__.strip("_"))
def test_every_consumer_of_an_approval_reads_the_one_answer(
    flow: ApprovedFlow, consumer: Callable[[ApprovedFlow, str], bool], amended: bool
) -> None:
    approved = _approved_everywhere(flow)
    assert consumer(flow, approved)

    if amended:
        flow.amend(FIRST)
    else:
        flow.row(status="review")

    assert consumer(flow, approved) is not amended


@pytest.mark.parametrize("amended", [True, False], ids=["amendment-row-newer", "no-amendment-row"])
def test_a_resume_sent_back_to_review_by_an_amendment_leaves_no_approval_for_the_hold_logic(
    flow: ApprovedFlow, amended: bool
) -> None:
    _approved_everywhere(flow)
    view = json.dumps({"number": 7, "state": "OPEN", "isDraft": True, "comments": []})
    gh_calls: list[list[str]] = []

    def gh(command: list[str], **_options: Any) -> SimpleNamespace:
        gh_calls.append(command[1:])
        return SimpleNamespace(returncode=0, stdout=view, stderr="")

    if amended:
        flow.amend(FIRST)
    else:
        flow.row(status="review")
    _resume_coverage(flow, "")
    hold_halted_pr(flow.context, github=GitHubAdapter(flow.host, run=gh, which=lambda _name: "/usr/bin/gh"))

    assert is_flow_approved(flow.context) is not amended
    assert (["pr", "ready", "7"] in gh_calls) is not amended
    assert (flow.context.review_state.get("delta", {}).get("last_reviewed_head") == "") is amended
    assert reusable_approved_reviewers(flow.context, flow.host, flow.head, 2) is None or not amended


def _approval_of_an_unfetched_head(flow: ApprovedFlow) -> str:
    flow.context.stage_results["review"].payload["consensus"]["target_commit"] = UNFETCHED
    return flow.amend(FIRST)


STAGE_5_STOPS: dict[str, tuple[Callable[[ApprovedFlow], str], str]] = {
    "amendment-row-newer": (lambda flow: flow.amend(FIRST), _AMENDED),
    "unreadable-ledger": (lambda _flow: UNFETCHED, _UNKNOWN_REVISION),
    "unreadable-reviewed-head": (_approval_of_an_unfetched_head, _UNKNOWN_REVISION),
}


@pytest.mark.parametrize("named", list(STAGE_5_STOPS))
def test_stage_5_sends_an_approval_whose_intent_revision_does_not_count_back_to_stage_4(
    flow: ApprovedFlow, named: str
) -> None:
    _approved_everywhere(flow)
    head_of, standing = STAGE_5_STOPS[named]
    head = head_of(flow)
    ci_probes: list[str] = []
    seams = MergedHeadSeams(
        head_reader=lambda: head,
        probe=ci_probes.append,
        withdrawal=WithdrawalSeams(lister=lambda _pr: [], poster=lambda *_: True),
    )

    assert approval_covers(flow.context, flow.host, head)[:2] == (False, standing)
    stopped, record = stage5_merged_head_gate(flow.context, seams, defer_ci_wait=True)

    assert stopped is not None and stopped.payload["review_restart"] is True
    assert (record["withdrawal_reason"], ci_probes) == (_REVISION_WITHDRAWALS[standing], [])
    assert not is_flow_approved(flow.context)
    assert "deferred_merged_head" not in flow.context.review_state


ROWS = [({"status": "amended"}, False), ({"status": "review"}, True), ({"status": "amended", "branch": "I-9-x"}, True)]


@pytest.mark.parametrize(("row", "covered"), ROWS, ids=["own-amended", "review", "foreign-amended"])
def test_an_amendment_row_is_never_a_bookkeeping_only_move(
    flow: ApprovedFlow, row: dict[str, Any], covered: bool
) -> None:
    approved = _approved_everywhere(flow)
    head, branches = flow.row(**row), _own_amendment_branches(flow.context)

    assert is_bookkeeping_only_move(flow.host, approved, head, branches) is covered
    assert _git_bookkeeping_move(flow.host, branches)(approved, head) is covered
    assert approval_covers(flow.context, flow.host, head)[:2] == (covered, BOOKKEEPING if covered else _AMENDED)
