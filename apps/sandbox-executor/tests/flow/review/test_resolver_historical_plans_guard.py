from __future__ import annotations

from pathlib import Path

import pytest
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.dispatch import _RolePlanLedgerEditError
from sandbox_executor.flow.review import ensemble, resolver
from sandbox_executor.flow.review.resolver import ResolverInput, ResolverOutcome
from sandbox_executor.plan_paths import HISTORICAL_PLANS_VIOLATION
from sandbox_executor.review_report import FindingDisposition, FindingRow
from sandbox_executor.review_target import ReviewTarget

from tests.flow.helpers import _configure_identity, _git

ACTIVE_BRANCH = "I-1796658968-demo/P-1/E-1/_"


def _commit(repo: Path, path: str, text: str) -> str:
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", f"edit {path}")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", ACTIVE_BRANCH)
    _configure_identity(tmp_path)
    _commit(tmp_path, "src/app.py", "x = 1\n")
    _commit(tmp_path, "plans/I-other/P-old.md", "# Historical\n")
    _commit(tmp_path, "plans/legacy/P-old.md", "# Legacy\n")
    return tmp_path


@pytest.fixture
def pushes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(resolver, "push_commit", lambda *args: calls.append(args))
    return calls


def _push(
    repo: Path,
    base: str,
    head: str,
    *,
    branch: str = ACTIVE_BRANCH,
    skip_push: bool = False,
) -> tuple[bool, str | None]:
    context = FlowContext(target_worktree=str(repo), skip_push=skip_push)
    target = ReviewTarget(raw=branch or "HEAD", head_branch=branch, head_sha=base)
    return resolver._push_resolver_head(context, target, head, None)


@pytest.mark.parametrize("historical_path", ["plans/I-other/P-old.md", "plans/legacy/P-old.md"])
@pytest.mark.parametrize("skip_push", [False, True])
def test_historical_plan_commit_is_refused_fail_closed(
    repo: Path, pushes: list[tuple[str, ...]], historical_path: str, skip_push: bool
) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    head = _commit(repo, historical_path, "# Reformatted\n")

    pushed, error = _push(repo, base, head, skip_push=skip_push)

    assert pushed is False
    assert error is not None
    assert "Resolver push failed" in error
    assert HISTORICAL_PLANS_VIOLATION in error
    assert historical_path in error
    assert pushes == []


def test_active_intent_plan_commit_is_allowed_and_pushed(repo: Path, pushes: list[tuple[str, ...]]) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    head = _commit(repo, "plans/I-1796658968-demo/P-1.md", "# Active plan\n")

    pushed, error = _push(repo, base, head)

    assert (pushed, error) == (True, None)
    assert len(pushes) == 1


def test_reverted_historical_plan_edit_with_clean_net_diff_is_allowed(
    repo: Path, pushes: list[tuple[str, ...]]
) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    _commit(repo, "plans/I-other/P-old.md", "# Accidental edit\n")
    _commit(repo, "src/app.py", "x = 2\n")
    head = _commit(repo, "plans/I-other/P-old.md", "# Historical\n")

    pushed, error = _push(repo, base, head)

    assert (pushed, error) == (True, None)
    assert len(pushes) == 1


@pytest.mark.parametrize("branch", ["feature-x", ""])
def test_plan_commit_on_non_intent_or_empty_branch_fails_closed(
    repo: Path, pushes: list[tuple[str, ...]], branch: str
) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    head = _commit(repo, "plans/I-1796658968-demo/P-1.md", "# Active plan\n")

    pushed, error = _push(repo, base, head, branch=branch)

    assert pushed is False
    assert error is not None and HISTORICAL_PLANS_VIOLATION in error
    assert pushes == []


def test_failed_git_diff_fails_closed_and_non_object_ids_are_ignored(repo: Path) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    context = FlowContext(target_worktree=str(repo))
    target = ReviewTarget(raw=ACTIVE_BRANCH, head_branch=ACTIVE_BRANCH, head_sha=base)

    assert resolver._resolver_historical_plan_refusal(context, target, base, "--receive-pack=touch /tmp/x") is None
    missing_sha = "0" * 40
    refusal = resolver._resolver_historical_plan_refusal(context, target, base, missing_sha)
    assert refusal is not None
    assert refusal.startswith(f"{HISTORICAL_PLANS_VIOLATION}: could not list files changed since ")


def test_custom_resolver_pass_refuses_historical_plan_commit_and_clears_dispositions(repo: Path) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    head = _commit(repo, "plans/I-other/P-old.md", "# Rewritten\n")
    context = FlowContext(target_worktree=str(repo))
    target = ReviewTarget(raw=ACTIVE_BRANCH, head_branch=ACTIVE_BRANCH, head_sha=base)
    finding = FindingRow(
        id="F1",
        severity="important",
        path="src/app.py",
        line=1,
        reviewers=(1,),
        summary="fix",
        recommendation="fix it",
    )
    disposition = FindingDisposition(
        id="F1", severity="important", path="src/app.py", line=1, summary="fix", disposition="applied"
    )
    resolver_input = ResolverInput(findings=(finding,))

    outcome = resolver._run_resolver_pass(
        context,
        target,
        1,
        resolver_input,
        lambda **_kwargs: ResolverOutcome(dispositions=(disposition,), head_sha=head, pushed=True),
    )

    assert outcome.pushed is False
    assert outcome.dispositions == ()
    assert outcome.error is not None
    assert HISTORICAL_PLANS_VIOLATION in outcome.error
    assert "plans/I-other/P-old.md" in outcome.error


def test_resolver_plans_ledger_edit_halts_on_blocked_on_naming_the_row(
    repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    message = "role review-loop changed the plans ledger: P-1 revision 2 (added); restored"

    def _refused(*_args: object, **_kwargs: object) -> int:
        raise _RolePlanLedgerEditError(message)

    monkeypatch.setattr(resolver, "_dispatch_role", _refused)
    base = _git(repo, "rev-parse", "HEAD")
    context = FlowContext(target_worktree=str(repo))
    target = ReviewTarget(raw=ACTIVE_BRANCH, head_branch=ACTIVE_BRANCH, head_sha=base)
    finding = FindingRow(
        id="F1", severity="important", path="src/app.py", line=1, reviewers=(1,), summary="fix", recommendation="fix"
    )

    outcome = resolver._dispatch_review_resolver(context, target, 1, ResolverInput(findings=(finding,)))

    assert outcome.pushed is False
    assert outcome.error is not None and message in outcome.error
    assert context.review_state["blocked_on"] == {"head_sha": base, "finding_ids": ["F1"], "reason": message}


def test_reviewer_ensemble_plans_ledger_edit_halts_on_blocked_on_naming_the_row(
    repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    message = "role review-loop changed the plans ledger: P-1 revision 2 (added); restored"

    def _refused(*_args: object, **_kwargs: object) -> int:
        raise _RolePlanLedgerEditError(message)

    monkeypatch.setattr(ensemble, "_dispatch_role", _refused)
    base = _git(repo, "rev-parse", "HEAD")
    context = FlowContext(target_worktree=str(repo))
    target = ReviewTarget(raw=ACTIVE_BRANCH, head_branch=ACTIVE_BRANCH, head_sha=base)

    reviewers, verdict, error = ensemble._dispatch_review_ensemble(context, target, 1, 3)

    assert (reviewers, verdict) == ([], None)
    assert error == f"Halted: {message}"
    assert context.review_state["blocked_on"] == {"head_sha": base, "finding_ids": [], "reason": message}
