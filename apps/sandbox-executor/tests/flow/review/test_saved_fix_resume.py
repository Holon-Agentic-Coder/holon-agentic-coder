from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint.rejected_attempt import previous_failure_section
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.review import resolver, streaming_drops
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.review.resolver import ResolverInput, ResolverOutcome
from sandbox_executor.flow.review.streaming_dispatch import _run_streaming_pass
from sandbox_executor.review_report import FindingRow
from sandbox_executor.saved_fix_handover import handover_waits, write_handover

from tests.flow.review.test_streaming_resolvers import (
    CARRIED_ROW,
    HYGIENE,
    LINT,
    STREAMING_TARGET,
    _check,
    _ci_inputs,
    _init_git_repo,
    _status,
)

SAVED_PATCH = "diff --git a/alpha.py b/alpha.py\n--- a/alpha.py\n+++ b/alpha.py\n@@ -1 +1 @@\n-VAL = 1\n+VAL = 2\n"
HANDOVER_TESTS = ("tests/test_alpha.py::test_value",)
HANDOVER_REASON = "Pre-push tests failed"
SAVED_FIX_HEADING = "## Saved fix of the stopped resolver did not pass the checks"


def _hand_over(repo: Path) -> None:
    source = repo.parent / "saved.patch"
    source.write_text(SAVED_PATCH, encoding="utf-8")
    assert write_handover(str(repo), str(source), HANDOVER_TESTS, HANDOVER_REASON) is True


class _Recorder:
    def record(self, _iteration: int, _dispositions: Any) -> int:
        return 0


class _Gate:
    def accept_resolver_evidence(self, _sha: str, _rejected: Any) -> None:
        return None


def _streaming_round(repo: Path, base_sha: str) -> tuple[Any, _ReviewLoopState, list[str]]:
    poll1 = _status(_check(HYGIENE, "fail", "101"), _check(LINT, "pending"))
    poll3 = _status(_check(HYGIENE, "fail", "101"), _check(LINT, "pass"))
    polls_seen = [1]

    def probe() -> dict[str, Any]:
        polls_seen[0] += 1
        return poll3 if polls_seen[0] >= 2 else poll1

    seen: list[str] = []

    def resolver_fn(*, findings: list[FindingRow], **_kwargs: Any) -> ResolverOutcome:
        seen.extend(finding.summary for finding in findings)
        return ResolverOutcome(head_sha=base_sha, pushed=False, tests_passed=True, test_summary="ok")

    state = _ReviewLoopState.create(2, 5, False, review_target="feature/streaming")
    state.iteration = 2
    state.resolved_target = replace(STREAMING_TARGET, head_sha=base_sha)
    state.last_ci_status = poll1
    state.carried_rows = [CARRIED_ROW]
    rt = SimpleNamespace(
        context=FlowContext(repo_dir=str(repo), agent="a", model="m", token_reduce=False),
        repo_dir=str(repo),
        resolver_enabled=True,
        effective_dry_run=False,
        ci_seams=_ci_inputs(probe, steps={HYGIENE: ["Run hygiene"]}),
        run_resolver_fn=resolver_fn,
        test_gate=_Gate(),
        recorder=_Recorder(),
    )
    return rt, state, seen


def _skip_lines(rt: Any) -> list[str]:
    return [line.split("[Review Loop] ", 1)[1] for line in rt.context.logs if "Skipping streaming" in line]


def test_a_waiting_handover_skips_streaming_for_one_resolver_on_the_branch(tmp_path: Path) -> None:
    repo, _remote, base_sha = _init_git_repo(tmp_path, {"alpha.py": "VAL = 1\n"})
    rt, state, seen = _streaming_round(repo, base_sha)
    _hand_over(repo)

    assert _run_streaming_pass(rt, state, []) is False

    assert seen == []
    assert _skip_lines(rt) == [
        "Skipping streaming at iteration 2 for the saved fix; running one resolver on the branch."
    ]
    assert handover_waits(str(repo)) is True


def test_streaming_runs_as_before_when_no_handover_waits(tmp_path: Path) -> None:
    repo, _remote, base_sha = _init_git_repo(tmp_path, {"alpha.py": "VAL = 1\n"})
    rt, state, seen = _streaming_round(repo, base_sha)

    assert _run_streaming_pass(rt, state, []) is True

    assert any(CARRIED_ROW.summary in summary for summary in seen)
    assert _skip_lines(rt) == []


def test_the_no_code_round_skip_keeps_its_log_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _remote, base_sha = _init_git_repo(tmp_path, {"alpha.py": "VAL = 1\n"})
    rt, state, seen = _streaming_round(repo, base_sha)
    monkeypatch.setattr(streaming_drops, "_use_single_resolver", lambda _context, _sha: True)

    assert _run_streaming_pass(rt, state, []) is False

    assert seen == []
    assert _skip_lines(rt) == [
        "Skipping streaming at iteration 2 after a no-code round; running one resolver on the branch."
    ]


def _single_resolver_pass(
    repo: Path, base_sha: str, monkeypatch: pytest.MonkeyPatch, *, error: str | None = None, dry_run: bool = False
) -> str:
    monkeypatch.setattr(resolver, "finalize_resolver_turn", lambda _context, _target, _iteration, outcome: outcome)
    prompts: list[str] = []

    def resolver_fn(*, target: Any, **_kwargs: Any) -> ResolverOutcome:
        prompts.append(previous_failure_section(str(repo), target.head_sha))
        return ResolverOutcome(head_sha=base_sha, pushed=False, error=error)

    context = FlowContext(repo_dir=str(repo), agent="a", model="m", token_reduce=False, dry_run=dry_run)
    target = replace(STREAMING_TARGET, head_sha=base_sha)
    outcome = resolver._invoke_resolver_pass(context, target, 2, ResolverInput(findings=[CARRIED_ROW]), resolver_fn)
    assert outcome.error == error
    [prompt] = prompts
    return prompt


def test_exactly_one_resolver_pass_gets_the_handover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _remote, base_sha = _init_git_repo(tmp_path, {"alpha.py": "VAL = 1\n"})
    _hand_over(repo)

    first = _single_resolver_pass(repo, base_sha, monkeypatch)
    second = _single_resolver_pass(repo, base_sha, monkeypatch)

    assert SAVED_FIX_HEADING in first and "`.holon/review/rejected/saved-fix.patch`" in first
    assert "- `tests/test_alpha.py::test_value`" in first and HANDOVER_REASON in first
    assert second == ""
    assert handover_waits(str(repo)) is False
    assert not (repo / ".holon/review/rejected/saved-fix.patch").exists()


def test_a_pass_that_failed_leaves_the_handover_for_the_next_resolver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _remote, base_sha = _init_git_repo(tmp_path, {"alpha.py": "VAL = 1\n"})
    _hand_over(repo)

    failed = _single_resolver_pass(repo, base_sha, monkeypatch, error="resolver container exited 125")
    next_pass = _single_resolver_pass(repo, base_sha, monkeypatch)

    assert SAVED_FIX_HEADING in failed
    assert next_pass == failed
    assert handover_waits(str(repo)) is False


def test_a_dry_run_pass_leaves_the_handover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _remote, base_sha = _init_git_repo(tmp_path, {"alpha.py": "VAL = 1\n"})
    _hand_over(repo)

    _single_resolver_pass(repo, base_sha, monkeypatch, dry_run=True)

    assert handover_waits(str(repo)) is True
    assert (repo / ".holon/review/rejected/saved-fix.patch").read_text(encoding="utf-8") == SAVED_PATCH
