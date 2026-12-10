from __future__ import annotations

from pathlib import Path

import pytest
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.review.delta_review import (
    SCOPED_CHAIN_LIMIT,
    begin_review_pass,
    current_decision,
    decide_review_mode,
    delta_state_of,
    end_review_pass,
    record_addressed_findings,
    set_current,
)
from sandbox_executor.flow.review.delta_review_mode import FULL, SCOPED, ReviewMode
from sandbox_executor.flow.review.delta_review_request import build_delta_request
from sandbox_executor.review_accounting import accounting_of
from sandbox_executor.review_report import FindingRow
from sandbox_executor.review_target import ReviewTarget

from tests.flow.helpers import _git
from tests.review_fakes import clean_reviewer

APP, LIB = "src/app.py", "src/lib.py"
ENSEMBLE_SIZE = 3


def _commit(repo: Path, files: dict[str, str], message: str) -> str:
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _numbered(prefix: str, count: int) -> str:
    return "".join(f"{prefix} {n}\n" for n in range(count))


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    _commit(work, {APP: _numbered("app", 10), LIB: _numbered("lib", 10)}, "base")
    _git(work, "update-ref", "refs/remotes/origin/main", "refs/heads/main")
    _git(work, "checkout", "-q", "-b", "feature")
    _commit(work, {APP: _numbered("app", 10) + _numbered("added", 3)}, "app change")
    _commit(work, {LIB: _numbered("lib", 10) + _numbered("more", 2)}, "lib change")
    numstat = _git(work, "diff", "--numstat", "main", "HEAD", "--", APP)
    assert numstat.split()[:2] == ["3", "0"]
    return work


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD")


def _merge_base(repo: Path, ref: str = "main") -> str:
    return _git(repo, "merge-base", ref, "HEAD")


def _finding(finding_id: str, path: str) -> FindingRow:
    return FindingRow(finding_id, "nit", path, 1, (1,), "Rename.", "")


def _complete_pass(context: FlowContext, head: str) -> None:
    end_review_pass(context, head, [clean_reviewer(i) for i in range(1, ENSEMBLE_SIZE + 1)], ENSEMBLE_SIZE)


def _reviewed(repo: Path, *findings: FindingRow) -> FlowContext:
    context = FlowContext(repo_dir=str(repo))
    _complete_pass(context, _head(repo))
    record_addressed_findings(context, list(findings))
    return context


def _decide(context: FlowContext, repo: Path, env: dict[str, str] | None = None) -> ReviewMode:
    return decide_review_mode(context, str(repo), _head(repo), env=env or {})


def _ledger_commit(repo: Path) -> str:
    return _commit(repo, {"plans/P-1.md": "# bookkeeping\n"}, "ledger")


def test_ledger_only_commit_rechecks_the_finding_file_from_the_merge_base(repo):
    context = _reviewed(repo, _finding("F-1", APP))
    _ledger_commit(repo)
    decision = _decide(context, repo)
    assert decision.mode == SCOPED
    assert decision.base == _merge_base(repo)
    assert decision.paths == (APP,)
    assert decision.reason == "unchanged diff; recheck 1 finding file(s), 3 lines"


def test_unmoved_head_rechecks_every_finding_file(repo):
    context = _reviewed(repo, _finding("F-1", APP), _finding("F-2", LIB), _finding("F-3", APP))
    decision = _decide(context, repo)
    assert decision.mode == SCOPED
    assert decision.paths == (APP, LIB)
    assert decision.reason == "unchanged diff; recheck 2 finding file(s), 5 lines"


def test_recheck_honours_the_scoped_context_bytes(repo):
    context = _reviewed(repo, _finding("F-1", APP))
    decision = _decide(context, repo, {"HOLON_SCOPED_REVIEW_CONTEXT_BYTES": "4096"})
    assert decision.scoped and decision.context_bytes == 4096


def test_recheck_request_shows_only_the_pull_request_change_of_the_finding_file(repo):
    context = _reviewed(repo, _finding("NIT-9", APP))
    head = _ledger_commit(repo)
    decision = _decide(context, repo)
    set_current(context, decision)
    target = ReviewTarget(raw="feature", head_branch="feature", head_sha=head)
    request = build_delta_request(context, target, current_decision(context), 2, ("Title", "PR body"))
    assert "+added 0" in request.diff_text and "+added 2" in request.diff_text
    assert LIB not in request.diff_text and "more 0" not in request.diff_text
    assert "plans/P-1.md" not in request.diff_text
    assert "NIT-9" in request.pr_body
    assert request.base_ref == _merge_base(repo)


def test_begin_review_pass_logs_and_counts_the_recheck_as_scoped(repo):
    context = _reviewed(repo, _finding("F-1", APP))
    begin_review_pass(context, str(repo), _ledger_commit(repo), 2)
    expected = "Review mode at iteration 2: scoped (unchanged diff; recheck 1 finding file(s), 3 lines)."
    assert any(expected in line for line in context.logs)
    accounting = accounting_of(context)
    assert (accounting["full_reviews"], accounting["scoped_reviews"]) == (0, 1)


@pytest.mark.parametrize(("ledger", "reason"), [(True, "no reviewable change"), (False, "head not moved")])
def test_no_addressed_finding_stays_full(repo, ledger, reason):
    context = _reviewed(repo)
    if ledger:
        _ledger_commit(repo)
    assert _decide(context, repo) == ReviewMode(FULL, reason, _head(repo))


@pytest.mark.parametrize(
    "findings",
    [
        [_finding("F-1", APP), _finding("CI-1", "")],
        [_finding("F-1", "README.md")],
    ],
)
def test_finding_without_a_changed_file_stays_full(repo, findings):
    context = _reviewed(repo, *findings)
    assert _decide(context, repo) == ReviewMode(FULL, "head not moved", _head(repo))


@pytest.mark.parametrize("critical", [True, None])
def test_critical_or_unknown_last_pass_stays_full_on_an_unmoved_head(repo, critical):
    context = _reviewed(repo, _finding("F-1", APP))
    if critical is None:
        delta_state_of(context).pop("last_critical")
    else:
        delta_state_of(context)["last_critical"] = critical
    assert _decide(context, repo) == ReviewMode(FULL, "head not moved", _head(repo))


def test_unrecorded_last_pass_stays_full(repo):
    context = _reviewed(repo, _finding("F-1", APP))
    delta_state_of(context)["last_reviewed_head"] = ""
    assert _decide(context, repo) == ReviewMode(FULL, "last reviewed head unknown", _head(repo))


def test_chain_at_the_limit_stays_full_on_an_unmoved_head(repo):
    context = _reviewed(repo, _finding("F-1", APP))
    delta_state_of(context)["scoped_chain"] = SCOPED_CHAIN_LIMIT
    assert _decide(context, repo) == ReviewMode(FULL, "head not moved", _head(repo))


def test_finding_files_over_the_line_limit_stay_full(repo):
    context = _reviewed(repo, _finding("F-1", APP))
    _ledger_commit(repo)
    decision = _decide(context, repo, {"HOLON_SCOPED_REVIEW_MAX_LINES": "2"})
    assert decision.mode == FULL and decision.reason == "no reviewable change"


def test_disabled_scoped_review_stays_disabled(repo):
    context = _reviewed(repo, _finding("F-1", APP))
    decision = _decide(context, repo, {"HOLON_SCOPED_REVIEW_MAX_LINES": "0"})
    assert decision == ReviewMode(FULL, "disabled", _head(repo))


def test_unresolvable_target_branch_stays_full(repo):
    context = _reviewed(repo, _finding("F-1", APP))
    context.intent_data["target_branch"] = "release/never"
    assert _decide(context, repo) == ReviewMode(FULL, "head not moved", _head(repo))


def test_remote_target_branch_is_preferred_for_the_base(repo):
    first_feature_commit = _git(repo, "rev-parse", "HEAD~1")
    _git(repo, "update-ref", "refs/heads/main", first_feature_commit)
    context = _reviewed(repo, _finding("F-1", APP), _finding("F-2", LIB))
    decision = _decide(context, repo)
    assert decision.base == _merge_base(repo, "origin/main") != first_feature_commit
    assert decision.paths == (APP, LIB)


def test_real_code_change_after_the_resolver_is_the_ordinary_delta(repo):
    context = _reviewed(repo, _finding("F-1", APP))
    reviewed_head = _head(repo)
    _commit(repo, {APP: _numbered("app", 10) + _numbered("fixed", 3)}, "fix")
    decision = _decide(context, repo)
    assert decision.mode == SCOPED and decision.base == reviewed_head
    assert decision.reason == "delta 6 lines"


@pytest.mark.parametrize(("ledger", "reason"), [(True, "scoped chain limit"), (False, "head not moved")])
def test_rechecks_count_towards_the_scoped_chain_limit(repo, ledger, reason):
    context = _reviewed(repo)
    for iteration in range(2, 2 + SCOPED_CHAIN_LIMIT):
        record_addressed_findings(context, [_finding(f"F-{iteration}", APP)])
        decision = begin_review_pass(context, str(repo), _head(repo), iteration)
        assert decision.scoped, decision
        _complete_pass(context, _head(repo))
    assert delta_state_of(context)["scoped_chain"] == SCOPED_CHAIN_LIMIT
    record_addressed_findings(context, [_finding("F-last", APP)])
    if ledger:
        _ledger_commit(repo)
    assert _decide(context, repo) == ReviewMode(FULL, reason, _head(repo))
