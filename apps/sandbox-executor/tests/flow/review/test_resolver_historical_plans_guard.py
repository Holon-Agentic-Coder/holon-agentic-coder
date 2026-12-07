from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint.review_markdown_gate import HISTORICAL_PLANS_VIOLATION
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.review import resolver
from sandbox_executor.flow.review.resolver import ResolverInput, ResolverOutcome
from sandbox_executor.resolver_result import RESOLVER_RESULT_MARKER
from sandbox_executor.review_report import FindingDisposition, FindingRow
from sandbox_executor.review_target import ReviewTarget

from tests.flow.helpers import _configure_identity, _git

ACTIVE_BRANCH = "I-1-demo/P-1/E-1/_"


def _commit(repo: Path, path: str, text: str) -> str:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", f"edit {path}")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    _configure_identity(tmp_path)
    _commit(tmp_path, "src/app.py", "VALUE = 1\n")
    _git(tmp_path, "checkout", "-qb", ACTIVE_BRANCH)
    return tmp_path


@pytest.fixture
def pushes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(resolver, "push_commit", lambda *args: calls.append(args))
    return calls


def _sample_finding() -> FindingRow:
    return FindingRow(
        id="R1-F1",
        severity="important",
        path="src/app.py",
        line=1,
        reviewers=(1,),
        summary="Fix edge case",
        recommendation="Update app.py",
    )


def _applied_disposition() -> tuple[FindingDisposition, ...]:
    return (
        FindingDisposition(
            id="R1-F1",
            severity="important",
            path="src/app.py",
            line=1,
            summary="Fix edge case",
            disposition="applied",
        ),
    )


def _push(
    repo: Path,
    base: str,
    head: str,
    *,
    branch: str = ACTIVE_BRANCH,
    skip_push: bool = False,
) -> tuple[bool, str | None]:
    context = FlowContext(
        target_worktree=str(repo),
        execution_branch=branch,
        intent_data={"scope": ["src/app.py"]},
        skip_push=skip_push,
    )
    target = ReviewTarget(raw=branch, head_branch=branch, head_sha=base)
    return resolver._push_resolver_head(context, target, head, None)


@pytest.mark.parametrize("skip_push", [False, True])
def test_push_resolver_head_refuses_historical_plan_commit(repo: Path, pushes: list[Any], skip_push: bool) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    head = _commit(repo, "plans/I-0-historical/P-0.md", "# Rewritten\n")

    pushed, error = _push(repo, base, head, skip_push=skip_push)

    assert pushed is False
    assert error is not None
    assert "Resolver push failed" in error
    assert HISTORICAL_PLANS_VIOLATION in error
    assert "plans/I-0-historical/P-0.md" in error
    assert pushes == []


def test_push_resolver_head_allows_own_intent_plan_and_in_scope_code(repo: Path, pushes: list[Any]) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "plans" / "I-1-demo").mkdir(parents=True, exist_ok=True)
    (repo / "plans" / "I-1-demo" / "P-1.md").write_text("# Updated Plan\n", encoding="utf-8")
    (repo / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "update own plan and code")
    head = _git(repo, "rev-parse", "HEAD")

    assert _push(repo, base, head) == (True, None)
    assert len(pushes) == 1


@pytest.mark.parametrize(
    ("plan_path", "branch"),
    [
        ("plans/legacy/P-0.md", ACTIVE_BRANCH),
        ("plans/I-1-demo-extra/P-1.md", ACTIVE_BRANCH),
        ("plans/I-1-demo/P-1.md", "feature-x"),
    ],
)
def test_push_resolver_head_refuses_legacy_prefix_collision_and_non_intent_branch(
    repo: Path, pushes: list[Any], plan_path: str, branch: str
) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    head = _commit(repo, plan_path, "# Bad\n")

    pushed, error = _push(repo, base, head, branch=branch)

    assert pushed is False
    assert error is not None and HISTORICAL_PLANS_VIOLATION in error and plan_path in error
    assert pushes == []


def test_push_resolver_head_allows_clean_upstream_merge_and_refuses_evil_merge(repo: Path, pushes: list[Any]) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "plans/I-9-other/P-9.md", "# Upstream plan\n")
    _git(repo, "checkout", "-q", ACTIVE_BRANCH)
    _commit(repo, "src/app.py", "VALUE = 2\n")
    _git(repo, "merge", "--no-ff", "-qm", "sync main", "main")
    clean_merge_head = _git(repo, "rev-parse", "HEAD")

    assert _push(repo, base, clean_merge_head) == (True, None)
    assert len(pushes) == 1

    _git(repo, "checkout", "-q", "main")
    _commit(repo, "plans/I-9-other/P-9.md", "# Upstream plan v2\n")
    _git(repo, "checkout", "-q", ACTIVE_BRANCH)
    evil_base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "merge", "--no-commit", "--no-ff", "-q", "main")
    (repo / "plans" / "I-9-other" / "P-9.md").write_text("# Tampered in merge\n", encoding="utf-8")
    _git(repo, "add", "plans/I-9-other/P-9.md")
    _git(repo, "commit", "-qm", "evil merge")
    evil_merge_head = _git(repo, "rev-parse", "HEAD")

    pushed, error = _push(repo, evil_base, evil_merge_head)

    assert pushed is False
    assert error is not None and HISTORICAL_PLANS_VIOLATION in error and "plans/I-9-other/P-9.md" in error
    assert len(pushes) == 1


def test_push_resolver_head_fails_closed_on_missing_sha_and_ignores_synthetic_sha(
    repo: Path, pushes: list[Any]
) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    pushed, error = _push(repo, base, "0" * 40)
    assert pushed is False
    assert error is not None and "Resolver push failed" in error
    assert pushes == []

    assert _push(repo, base, "synthetic-sha", skip_push=True) == (False, None)


def test_run_resolver_pass_clears_dispositions_on_historical_plan_commit(repo: Path) -> None:
    base = _git(repo, "rev-parse", "HEAD")

    def fake_resolver(**_kwargs: Any) -> ResolverOutcome:
        head = _commit(repo, "plans/I-0-historical/P-0.md", "# Mutated\n")
        return ResolverOutcome(head_sha=head, pushed=True, dispositions=_applied_disposition())

    context = FlowContext(target_worktree=str(repo), execution_branch=ACTIVE_BRANCH, skip_push=True)
    target = ReviewTarget(raw=ACTIVE_BRANCH, head_branch=ACTIVE_BRANCH, head_sha=base)
    outcome = resolver._run_resolver_pass(
        context, target, 1, ResolverInput(findings=[_sample_finding()]), fake_resolver
    )

    assert outcome.pushed is False
    assert outcome.dispositions == ()
    assert outcome.error is not None and HISTORICAL_PLANS_VIOLATION in outcome.error


def test_dispatch_review_resolver_clears_dispositions_and_refuses_push_on_historical_plan_commit(
    repo: Path, pushes: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    base = _git(repo, "rev-parse", "HEAD")

    def fake_dispatch(_ctx: FlowContext, _role: str, _args: list[str], *, result_file: str) -> int:
        head = _commit(repo, "plans/I-0-historical/P-0.md", "# Mutated in container\n")
        payload = {
            RESOLVER_RESULT_MARKER: True,
            "head_sha": head,
            "dispositions": [
                {
                    "id": "R1-F1",
                    "disposition": "applied",
                    "rejection_reason": None,
                    "evidence": "updated",
                }
            ],
        }
        Path(result_file).write_text(json.dumps(payload), encoding="utf-8")
        return 0

    context = FlowContext(repo_dir=str(repo), target_worktree=str(repo), execution_branch=ACTIVE_BRANCH)
    target = ReviewTarget(raw=ACTIVE_BRANCH, head_branch=ACTIVE_BRANCH, head_sha=base)
    monkeypatch.setattr(resolver, "_dispatch_role", fake_dispatch)

    outcome = resolver._dispatch_review_resolver(context, target, 1, ResolverInput(findings=[_sample_finding()]))

    assert outcome.pushed is False
    assert outcome.dispositions == ()
    assert outcome.error is not None
    assert "Resolver push failed" in outcome.error
    assert HISTORICAL_PLANS_VIOLATION in outcome.error
    assert pushes == []


def test_push_resolver_head_sub_intent_without_plan_segment_refuses_parent_plan(repo: Path, pushes: list[Any]) -> None:
    sub_branch = "I-1-demo/P-1/P-1--1-child/_"
    base = _git(repo, "rev-parse", "HEAD")
    parent_head = _commit(repo, "plans/I-1-demo/P-1.md", "# Parent plan\n")

    pushed, error = _push(repo, base, parent_head, branch=sub_branch)
    assert pushed is False
    assert error is not None and HISTORICAL_PLANS_VIOLATION in error and "plans/I-1-demo/P-1.md" in error
    assert pushes == []

    child_base = _git(repo, "rev-parse", "HEAD")
    child_head = _commit(repo, "plans/I-1-demo/P-1/P-1--1-child/P-2.md", "# Child plan\n")
    assert _push(repo, child_base, child_head, branch=sub_branch) == (True, None)
    assert len(pushes) == 1
