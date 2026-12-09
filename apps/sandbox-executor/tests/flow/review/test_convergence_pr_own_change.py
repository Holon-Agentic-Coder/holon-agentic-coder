from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.flow.review import loop_resolver_step
from sandbox_executor.flow.review.approval_fingerprint import approval_fingerprint_of
from sandbox_executor.flow.review.loop_state import _advance_convergence_streak, _ReviewLoopState
from sandbox_executor.review_target import ReviewTarget

from tests.flow.helpers import _git
from tests.flow.review.test_loop_state import _finding_row


def _commit_file(repo: Path, relative_path: str, content: str) -> str:
    target = repo / relative_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(repo, "add", relative_path)
    _git(repo, "commit", "-q", "-m", f"change {relative_path}")
    return _git(repo, "rev-parse", "HEAD")


def _publish_main(repo: Path) -> None:
    _git(repo, "update-ref", "refs/remotes/origin/main", _git(repo, "rev-parse", "main"))


def _pull_request_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _commit_file(repo, "src/app.py", "print('app')\n")
    _git(repo, "checkout", "-q", "-b", "feat/pr")
    _commit_file(repo, "src/feature.py", "FEATURE = 1\n")
    _publish_main(repo)
    return repo


def _merge_main_with_unrelated_change(repo: Path) -> None:
    _git(repo, "checkout", "-q", "main")
    _commit_file(repo, "src/other.py", "OTHER = 1\n")
    _publish_main(repo)
    _git(repo, "checkout", "-q", "feat/pr")
    _git(repo, "merge", "-q", "--no-edit", "main")


def _state_with_head(state: _ReviewLoopState, head_sha: str) -> _ReviewLoopState:
    state.resolved_target = ReviewTarget(raw="feat/pr", head_sha=head_sha, base_branch="main", head_branch="feat/pr")
    return state


def test_fingerprint_survives_merge_of_main_and_execution_notes(tmp_path: Path) -> None:
    repo = _pull_request_repo(tmp_path)
    head_before = _git(repo, "rev-parse", "HEAD")
    fingerprint_before = approval_fingerprint_of(str(repo), head_before, "main")

    _merge_main_with_unrelated_change(repo)
    head_after = _commit_file(repo, "executions/E-test.md", "# Execution Record\n")

    assert fingerprint_before is not None
    assert head_after != head_before
    assert approval_fingerprint_of(str(repo), head_after, "main") == fingerprint_before


def test_fingerprint_moves_on_pull_request_code_change(tmp_path: Path) -> None:
    repo = _pull_request_repo(tmp_path)
    fingerprint_before = approval_fingerprint_of(str(repo), _git(repo, "rev-parse", "HEAD"), "main")

    head_after = _commit_file(repo, "src/feature.py", "FEATURE = 2\n")

    assert fingerprint_before is not None
    assert approval_fingerprint_of(str(repo), head_after, "main") != fingerprint_before


def test_guard_trips_on_third_call_with_one_change_key_and_moving_heads() -> None:
    rows = [_finding_row("FIND-001")]
    state = _ReviewLoopState.create(1, 5, False)

    halts = [_advance_convergence_streak(_state_with_head(state, f"sha{n}"), rows, "k1") for n in range(3)]

    assert halts == [False, False, True]
    assert state.no_convergence is True
    assert state.unchanged_streak == 3


def test_new_change_key_resets_streak_and_is_stored() -> None:
    rows = [_finding_row("FIND-001")]
    state = _ReviewLoopState.create(1, 5, False)
    _advance_convergence_streak(_state_with_head(state, "sha0"), rows, "k1")
    _advance_convergence_streak(_state_with_head(state, "sha1"), rows, "k1")

    halted = _advance_convergence_streak(_state_with_head(state, "sha2"), rows, "k2")

    assert halted is False
    assert state.unchanged_streak == 1
    assert state.prev_change_key == "k2"
    assert state.prev_head_sha == "sha2"


def test_raw_head_decides_without_change_key() -> None:
    rows = [_finding_row("FIND-001")]
    moving = _ReviewLoopState.create(1, 5, False)
    fixed = _ReviewLoopState.create(1, 5, False)

    moving_halts = [_advance_convergence_streak(_state_with_head(moving, f"sha{n}"), rows) for n in range(3)]
    fixed_halts = [_advance_convergence_streak(_state_with_head(fixed, "sha0"), rows) for _ in range(3)]

    assert moving_halts == [False, False, False]
    assert moving.unchanged_streak == 1
    assert fixed_halts == [False, False, True]
    assert fixed.no_convergence is True


def _resolver_runtime(dry_run: bool) -> Any:
    return SimpleNamespace(
        resolver_enabled=True,
        effective_dry_run=dry_run,
        repo_dir="/repo",
        context=SimpleNamespace(log=lambda _msg: None),
        recorder=SimpleNamespace(record=lambda _iteration, _dispositions: 0),
    )


def _drive_resolver_step(monkeypatch: pytest.MonkeyPatch, dry_run: bool) -> tuple[list[bool], list[str | None]]:
    rows = [_finding_row("FIND-001")]
    fingerprinted: list[str | None] = []

    def _fingerprint(_repo_dir: str, head: str | None, _base: str | None) -> str:
        fingerprinted.append(head)
        return "k1"

    monkeypatch.setattr(loop_resolver_step, "_collect_resolver_findings", lambda *_args: rows)
    monkeypatch.setattr(loop_resolver_step, "_dispatch_and_apply", lambda *_args: SimpleNamespace(dispositions=()))
    rt, state = _resolver_runtime(dry_run), _ReviewLoopState.create(1, 5, False)
    adjudication: Any = None
    results = [
        loop_resolver_step._run_resolver_step(rt, _state_with_head(state, f"sha{n}"), adjudication, False, _fingerprint)
        for n in range(3)
    ]
    return results, fingerprinted


def test_resolver_step_halts_on_third_call_with_constant_fingerprint(monkeypatch: pytest.MonkeyPatch) -> None:
    results, fingerprinted = _drive_resolver_step(monkeypatch, dry_run=False)

    assert results == [True, True, False]
    assert fingerprinted == ["sha0", "sha1", "sha2"]


def test_resolver_step_skips_fingerprint_in_dry_run(monkeypatch: pytest.MonkeyPatch) -> None:
    results, fingerprinted = _drive_resolver_step(monkeypatch, dry_run=True)

    assert results == [True, True, True]
    assert fingerprinted == []
