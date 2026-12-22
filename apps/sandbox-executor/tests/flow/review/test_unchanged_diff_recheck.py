from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.review.delta_review import (
    SCOPED_CHAIN_LIMIT,
    addressed_findings,
    begin_review_pass,
    current_decision,
    decide_review_mode,
    delta_state_of,
    end_review_pass,
    record_addressed_findings,
    set_current,
)
from sandbox_executor.flow.review.delta_review_mode import FULL, SCOPED
from sandbox_executor.flow.review.delta_review_request import build_delta_request
from sandbox_executor.review_accounting import accounting_of
from sandbox_executor.review_report import FindingRow
from sandbox_executor.review_target import ReviewTarget

from tests.flow.helpers import _git
from tests.review_fakes import clean_reviewer
from tests.review_flow_repo import decide_at_head

APP, LIB, README = "src/app.py", "src/lib.py", "README.md"
LEDGER = "holon-knowledge/ledger/ledger.jsonl"
ADJUDICATED = "Adjudicated without a code change"
ONE_FILE_REASON = "unchanged diff; recheck 1 finding file(s), 3 lines"


APP_LINES = "".join(f"app {n}\n" for n in range(10))
LIB_LINES = "".join(f"lib {n}\n" for n in range(10))
NIT = FindingRow("NIT-1", "nit", APP, 3, (1,), "Nit rejected.", "")
RENAME_NIT = dataclasses.replace(NIT, summary="Rename app 3.")


def _commit(repo: Path, files: dict[str, str], message: str = "change") -> str:
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    _commit(work, {APP: APP_LINES, LIB: LIB_LINES}, "base")
    _commit(work, {README: "readme\n"}, "readme on main")
    _git(work, "checkout", "-q", "-b", "feature")
    app = APP_LINES.replace("app 3\n", "app 3 changed\napp 3 added\n")
    _commit(work, {APP: app, LIB: LIB_LINES.replace("lib 5", "lib 5 changed")}, "feature")
    return work


def _reviewed(repo: Path, **state: object) -> FlowContext:
    context = FlowContext(repo_dir=str(repo))
    context.intent_data["target_branch"] = "main"
    head = _git(repo, "rev-parse", "HEAD")
    delta_state_of(context).update(last_reviewed_head=head, anchor_head=head, scoped_chain=0, last_critical=False)
    delta_state_of(context).update(state)
    return context


def _record_findings_then_commit_ledger(
    context: FlowContext, repo: Path, findings: list[FindingRow], row: str = "{}"
) -> str:
    record_addressed_findings(context, findings)
    return _commit(repo, {LEDGER: f"{row}\n"}, "ledger")


def test_fixture_finding_file_changes_three_lines(repo):
    numstat = _git(repo, "diff", "--numstat", _git(repo, "merge-base", "main", "HEAD"), "HEAD", "--", APP)
    assert numstat.split()[:2] == ["2", "1"]


def test_ledger_only_commit_after_rejected_nit_is_a_scoped_recheck(repo):
    context = _reviewed(repo)
    head = _record_findings_then_commit_ledger(context, repo, [NIT])
    decision = decide_at_head(context, repo)
    assert (decision.mode, decision.reason) == (SCOPED, ONE_FILE_REASON)
    assert (decision.base, decision.head, decision.paths, decision.delta_lines) == (
        _git(repo, "merge-base", "main", "HEAD"),
        head,
        (APP,),
        3,
    )


def test_unmoved_head_with_findings_on_two_files_rechecks_both(repo):
    context = _reviewed(repo)
    record_addressed_findings(
        context, [NIT, dataclasses.replace(NIT, id="NIT-2", path=LIB), dataclasses.replace(NIT, id="NIT-3")]
    )
    decision = decide_at_head(context, repo)
    assert (decision.mode, decision.paths) == (SCOPED, (APP, LIB))
    assert decision.reason == "unchanged diff; recheck 2 finding file(s), 5 lines"


def test_recheck_honours_the_context_bytes_setting(repo):
    context = _reviewed(repo)
    record_addressed_findings(context, [NIT])
    decision = decide_at_head(context, repo, {"HOLON_SCOPED_REVIEW_CONTEXT_BYTES": "2048"})
    assert (decision.mode, decision.context_bytes) == (SCOPED, 2048)


def test_recheck_request_shows_the_pull_request_change_of_the_finding_file_only(repo):
    context = _reviewed(repo)
    head = _record_findings_then_commit_ledger(context, repo, [RENAME_NIT], '{"row": "ledger-row"}')
    decision = decide_at_head(context, repo)
    set_current(context, decision)
    target = ReviewTarget(raw="feature", head_branch="feature", head_sha=head)

    request = build_delta_request(context, target, current_decision(context), 2, ("Title", "PR body"))

    assert "+app 3 changed" in request.diff_text and "-app 3" in request.diff_text
    assert "lib 5" not in request.diff_text and "ledger-row" not in request.diff_text
    assert "readme" not in request.diff_text
    assert request.base_ref == _git(repo, "merge-base", "main", "HEAD")
    assert f"- `NIT-1` (nit, `src/app.py:3`): {ADJUDICATED}" in request.pr_body
    assert "Rename app 3." in request.pr_body


def test_ordinary_delta_rows_carry_no_adjudication_note(repo):
    context = _reviewed(repo)
    record_addressed_findings(context, [RENAME_NIT])
    _commit(repo, {APP: APP_LINES}, "fix")
    decision = decide_at_head(context, repo)
    set_current(context, decision)
    assert decision.reason.startswith("delta ")
    assert [row["summary"] for row in addressed_findings(context)] == ["Rename app 3."]


def test_recheck_note_is_added_once_to_the_stored_rows(repo):
    context = _reviewed(repo)
    record_addressed_findings(context, [RENAME_NIT])
    set_current(context, decide_at_head(context, repo))
    assert delta_state_of(context)["current"]["addressed"][0]["summary"] == "Rename app 3."
    assert [row["summary"].count(ADJUDICATED) for row in addressed_findings(context)] == [1]


def test_begin_review_pass_logs_and_counts_the_recheck(repo):
    context = _reviewed(repo)
    head = _record_findings_then_commit_ledger(context, repo, [NIT])
    begin_review_pass(context, str(repo), head, 2)
    assert any(f"Review mode at iteration 2: scoped ({ONE_FILE_REASON})." in line for line in context.logs)
    assert (accounting_of(context)["scoped_reviews"], accounting_of(context)["full_reviews"]) == (1, 0)


@pytest.mark.parametrize("ledger_commit", [False, True])
def test_no_addressed_finding_stays_full(repo, ledger_commit):
    context = _reviewed(repo)
    if ledger_commit:
        _commit(repo, {LEDGER: "{}\n"}, "ledger")
    expected = "no reviewable change" if ledger_commit else "head not moved"
    assert (decide_at_head(context, repo).mode, decide_at_head(context, repo).reason) == (FULL, expected)


@pytest.mark.parametrize(
    "findings",
    [
        [NIT, dataclasses.replace(NIT, id="CI-1", path="")],
        [dataclasses.replace(NIT, path=README)],
        [dataclasses.replace(NIT, path="src/absent.py")],
    ],
    ids=["finding-without-path", "file-changed-only-on-main", "file-not-in-repository"],
)
def test_findings_outside_the_pull_request_change_stay_full(repo, findings):
    context = _reviewed(repo)
    _record_findings_then_commit_ledger(context, repo, findings)
    assert (decide_at_head(context, repo).mode, decide_at_head(context, repo).reason) == (FULL, "no reviewable change")


@pytest.mark.parametrize(
    ("ledger_commit", "last_critical", "expected"),
    [
        (False, True, "head not moved"),
        (False, None, "head not moved"),
        (True, True, "critical finding on last pass"),
        (True, None, "critical finding on last pass"),
    ],
)
def test_critical_or_unrecorded_last_pass_stays_full(repo, ledger_commit, last_critical, expected):
    context = _reviewed(repo)
    if last_critical is None:
        delta_state_of(context).pop("last_critical")
    else:
        delta_state_of(context)["last_critical"] = last_critical
    record_addressed_findings(context, [NIT])
    if ledger_commit:
        _commit(repo, {LEDGER: "{}\n"}, "ledger")
    decision = decide_at_head(context, repo)
    assert (decision.mode, decision.reason) == (FULL, expected)


@pytest.mark.parametrize(
    ("state", "env", "intent", "expected"),
    [
        ({"scoped_chain": SCOPED_CHAIN_LIMIT}, {}, "main", "head not moved"),
        ({"scoped_chain": "many"}, {}, "main", "head not moved"),
        ({}, {"HOLON_SCOPED_REVIEW_MAX_LINES": "2"}, "main", "head not moved"),
        ({}, {"HOLON_SCOPED_REVIEW_MAX_LINES": "0"}, "main", "disabled"),
        ({}, {}, "missing", "head not moved"),
    ],
    ids=["chain-limit", "chain-unknown", "over-max-lines", "disabled", "target-unresolvable"],
)
def test_guards_keep_the_full_decision_on_an_unmoved_head(repo, state, env, intent, expected):
    context = _reviewed(repo, **state)
    context.intent_data["target_branch"] = intent
    record_addressed_findings(context, [NIT])
    decision = decide_at_head(context, repo, env)
    assert (decision.mode, decision.reason) == (FULL, expected)


def test_unresolvable_target_keeps_no_reviewable_change(repo):
    context = _reviewed(repo)
    context.intent_data["target_branch"] = "missing"
    _record_findings_then_commit_ledger(context, repo, [NIT])
    assert decide_at_head(context, repo).reason == "no reviewable change"


def test_missing_target_branch_defaults_to_main(repo):
    context = _reviewed(repo)
    context.intent_data.pop("target_branch")
    record_addressed_findings(context, [NIT])
    assert decide_at_head(context, repo).base == _git(repo, "merge-base", "main", "HEAD")


def test_origin_target_is_preferred_over_the_local_branch(repo):
    older = _git(repo, "rev-list", "--max-parents=0", "main")
    _git(repo, "update-ref", "refs/remotes/origin/main", older)
    context = _reviewed(repo)
    record_addressed_findings(context, [NIT])
    decision = decide_at_head(context, repo)
    assert (decision.mode, decision.base) == (SCOPED, older)
    assert decision.base != _git(repo, "merge-base", "main", "HEAD")


def test_real_code_change_after_the_resolver_is_the_ordinary_delta(repo):
    context = _reviewed(repo)
    last_reviewed = _git(repo, "rev-parse", "HEAD")
    record_addressed_findings(context, [NIT])
    _commit(repo, {LIB: LIB_LINES}, "fix")
    decision = decide_at_head(context, repo)
    assert (decision.mode, decision.reason) == (SCOPED, "delta 2 lines")
    assert (decision.base, decision.paths) == (last_reviewed, (LIB,))


def test_rechecks_count_towards_the_scoped_chain_limit(repo):
    context = _reviewed(repo)
    for iteration in range(2, 2 + SCOPED_CHAIN_LIMIT):
        head = _record_findings_then_commit_ledger(context, repo, [NIT], f'{{"iteration": {iteration}}}')
        assert begin_review_pass(context, str(repo), head, iteration).reason == ONE_FILE_REASON
        end_review_pass(context, head, [clean_reviewer(1)], 1)
        assert delta_state_of(context)["scoped_chain"] == iteration - 1
    head = _record_findings_then_commit_ledger(context, repo, [NIT], '{"iteration": "last"}')
    decision = begin_review_pass(context, str(repo), head, 2 + SCOPED_CHAIN_LIMIT)
    assert (decision.mode, decision.reason) == (FULL, "scoped chain limit")
    assert accounting_of(context)["scoped_reviews"] == SCOPED_CHAIN_LIMIT


def test_adjudication_turn_rechecks_the_finding_file_past_the_chain_limit(repo):
    context = _reviewed(repo, scoped_chain=SCOPED_CHAIN_LIMIT)
    record_addressed_findings(context, [NIT])
    plain = decide_at_head(context, repo)
    turn = decide_review_mode(context, str(repo), _git(repo, "rev-parse", "HEAD"), env={}, adjudication_turn=True)
    assert (plain.mode, plain.reason) == (FULL, "head not moved")
    assert (turn.mode, turn.reason) == (SCOPED, f"{ONE_FILE_REASON}; adjudication turn")
    assert (turn.base, turn.paths) == (_git(repo, "merge-base", "main", "HEAD"), (APP,))


def test_adjudication_turn_after_a_critical_finding_stays_full(repo):
    context = _reviewed(repo, scoped_chain=SCOPED_CHAIN_LIMIT, last_critical=True)
    record_addressed_findings(context, [NIT])
    turn = decide_review_mode(context, str(repo), _git(repo, "rev-parse", "HEAD"), env={}, adjudication_turn=True)
    assert (turn.mode, turn.reason) == (FULL, "head not moved")
