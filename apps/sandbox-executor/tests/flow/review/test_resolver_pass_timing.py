from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.resolver import ResolverInput, ResolverOutcome, _dispatch_review_resolver
from sandbox_executor.flow.review.resolver_timing import _log_resolver_pass_timing
from sandbox_executor.resolver_result import RESOLVER_RESULT_MARKER
from sandbox_executor.review_report import FindingRow
from sandbox_executor.review_target import ReviewTarget

FakeDispatch = Callable[..., int]


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-b", "feature", str(repo)], capture_output=True, check=True)
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "allowed.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return repo, _git(repo, "rev-parse", "HEAD")


def _sample_finding() -> FindingRow:
    return FindingRow(
        id="R1-F1",
        severity="important",
        path="allowed.py",
        line=1,
        reviewers=(1,),
        summary="Fix edge case",
        recommendation="Update implementation",
    )


def _timing_lines(context: FlowContext, iteration: int) -> list[str]:
    marker = f"[Review Loop] Resolver pass for iteration {iteration} took "
    return [line for line in context.logs if marker in line]


def _finishing_dispatch(head_sha: str, exit_code: int) -> FakeDispatch:
    def fake_dispatch(_ctx: FlowContext, _role: str, _args: list[str], *, result_file: str) -> int:
        Path(result_file).write_text(
            json.dumps({RESOLVER_RESULT_MARKER: True, "dispositions": [], "head_sha": head_sha}),
            encoding="utf-8",
        )
        return exit_code

    return fake_dispatch


def _raising_dispatch(_ctx: FlowContext, _role: str, _args: list[str], *, result_file: str) -> int:
    raise RuntimeError("boom")


def _run_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, iteration: int, dispatch_for: Callable[[str], FakeDispatch]
) -> tuple[FlowContext, ResolverOutcome]:
    repo, head_sha = _init_repo(tmp_path)
    context = FlowContext(repo_dir=str(repo), target_worktree=str(repo), intent_data={}, skip_push=True)
    target = ReviewTarget(raw="feature", head_branch="feature", head_sha=head_sha)
    monkeypatch.setattr("sandbox_executor.flow.review.resolver._dispatch_role", dispatch_for(head_sha))
    outcome = _dispatch_review_resolver(context, target, iteration, ResolverInput(findings=[_sample_finding()]))
    return context, outcome


def test_timing_line_splits_container_and_guards_and_push() -> None:
    context = FlowContext()

    _log_resolver_pass_timing(context, 3, 100.0, 712.3, clock=lambda: 716.4)

    [line] = _timing_lines(context, 3)
    assert line.startswith("[")
    assert "] [Review Loop] Resolver pass" in line
    assert line.endswith("Resolver pass for iteration 3 took 616.4s: container 612.3s, guards and push 4.1s.")


def test_clock_running_backwards_logs_zero_for_every_figure() -> None:
    context = FlowContext()

    _log_resolver_pass_timing(context, 1, 50.0, 40.0, clock=lambda: 30.0)

    [line] = _timing_lines(context, 1)
    assert line.endswith("took 0.0s: container 0.0s, guards and push 0.0s.")


def test_container_exit_zero_logs_one_timing_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    context, outcome = _run_pass(tmp_path, monkeypatch, 2, lambda head_sha: _finishing_dispatch(head_sha, 0))

    assert len(_timing_lines(context, 2)) == 1
    assert outcome.error is None
    assert outcome.pushed is False


def test_container_exit_nonzero_still_logs_one_timing_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    context, outcome = _run_pass(tmp_path, monkeypatch, 4, lambda head_sha: _finishing_dispatch(head_sha, 1))

    assert len(_timing_lines(context, 4)) == 1
    assert outcome.error
    assert not outcome.error.startswith("Resolver container dispatch failed")
    assert outcome.dispositions == ()


def test_timing_line_names_the_pass_iteration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    context, _ = _run_pass(tmp_path, monkeypatch, 7, lambda head_sha: _finishing_dispatch(head_sha, 0))

    assert len(_timing_lines(context, 7)) == 1
    assert _timing_lines(context, 2) == []


def test_raising_dispatch_logs_no_timing_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    context, outcome = _run_pass(tmp_path, monkeypatch, 2, lambda _head_sha: _raising_dispatch)

    assert not any("Resolver pass for iteration" in line for line in context.logs)
    assert outcome.pushed is False
    assert outcome.error == "Resolver container dispatch failed: boom"
