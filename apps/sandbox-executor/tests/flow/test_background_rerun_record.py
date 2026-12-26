from __future__ import annotations

import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint.test_failure_classify import RerunResult, run_failing_ids
from sandbox_executor.entrypoint.test_failure_loop import MAX_FLAKY_RERUNS
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow import FlowContext, StageResult, StageStatus, run_review_stage
from sandbox_executor.flow.review import local_tests
from sandbox_executor.flow.review import loop as review_loop
from sandbox_executor.flow.review.background_stage_lifetime import stage_measurement
from sandbox_executor.ledger import read_merged_rows

from tests.flow.github.fake_github import FakeGitHub, checks_for, merge_view
from tests.flow.helpers import (
    DEFERRED_EXECUTION_BRANCH,
    RECORDED_FAILURE,
    SUITE_PASSED,
    StubSuiteSpawns,
    _append_jsonl,
    _git,
    _verified_diff,
    bind_id_reruns,
    deferred_review_context,
    deferred_stage_3_row,
    runner_case,
    runner_record_path,
    write_runner_record,
)

GIT_OK = SimpleNamespace(returncode=0, stdout="", stderr="")
REAL_REVIEW_LOOP = review_loop.run_review_loop
FLAKY_ID = "tests/test_a.py::test_flaky"
FAILED_SUITE = TestMeasurement(0.9, 9, 1, 0, 1, None, f"FAILED {FLAKY_ID} - AssertionError", seconds=120.0)
ID_RERUNS_OF_A_FLAKY_PASS = 1 + MAX_FLAKY_RERUNS


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path.resolve() / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    _git(root, "checkout", "-q", "-b", DEFERRED_EXECUTION_BRANCH)
    return root


def _ledger(repo: Path) -> Path:
    return repo / "holon-knowledge" / "ledger" / "executions.jsonl"


def _resumed(first: FlowContext) -> FlowContext:
    resumed = FlowContext.from_dict(first.to_dict())
    resumed.stage_results["execute"] = first.stage_results["execute"]
    return resumed


def _green_ci_pass(context: FlowContext) -> dict[str, Any]:
    repo = Path(context.target_worktree)
    _git(repo, "add", "holon-knowledge/ledger")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "ledger rows")
    checks = checks_for({"source": "github_cli", "all_passed": True})
    head = _git(repo, "rev-parse", "HEAD")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("shutil.which", lambda *_a, **_k: "/usr/bin/gh")
        github = FakeGitHub(standing_view=merge_view(), checks=checks, head_sha=head)
        return REAL_REVIEW_LOOP(context, auto_pr=False, max_iterations=1, ci_registration_timeout=0, github=github)


def _run_stage(context: FlowContext, passes: list[Callable[..., dict[str, Any]]]) -> StageResult:
    def review_pass(*, context: FlowContext, **_kwargs: Any) -> dict[str, Any]:
        context.review_iterations_done += 1
        return passes.pop(0)(context)

    with pytest.MonkeyPatch.context() as mp, _verified_diff():
        mp.setattr("shutil.which", lambda *_a, **_k: None)
        mp.setattr("sandbox_executor.flow.stages.review.run_git", lambda *_a, **_k: GIT_OK)
        mp.setattr("sandbox_executor.flow.stages.review.at_stage_boundary", lambda *_a, **_k: None)
        mp.setattr("sandbox_executor.flow.stages.review._checkout_execution_branch", lambda *_a, **_k: None)
        mp.setattr("sandbox_executor.flow.review.loop.run_review_loop", review_pass)
        return run_review_stage(context)


def _rerun_events(repo: Path) -> list[dict[str, Any]]:
    return [
        row
        for row in read_merged_rows(str(_ledger(repo)))
        if row.get("entry_type") == "action"
        and row.get("category") == "test"
        and str(row.get("action") or "").startswith("background_rerun_")
    ]


def _bind_no_foreground(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def refuse(_repo_dir: str, **targeted: Any) -> TestMeasurement:
        calls.append(targeted)
        return FAILED_SUITE

    monkeypatch.setattr(local_tests, "run_measurement", refuse)
    return calls


class _ScriptedRerunSession:
    def __init__(self, behaviors: list[str]) -> None:
        self.behaviors = list(behaviors)
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, argv: list[str], _cwd: str, _timeout: float, env: Mapping[str, str]) -> Any:
        ids = tuple(arg for arg in argv if "::" in arg)
        self.calls.append(ids)
        mode = self.behaviors.pop(0) if self.behaviors else "pass"
        if mode == "kill":
            raise KeyboardInterrupt
        if mode == "timeout":
            raise subprocess.TimeoutExpired(argv, 1.0)
        record_path = runner_record_path(env)
        if mode == "fail":
            if record_path is not None:
                write_runner_record(record_path, [runner_case(tid, RECORDED_FAILURE) for tid in ids])
            return subprocess.CompletedProcess(argv, 1, "\n".join(f"FAILED {tid}" for tid in ids), "")
        if record_path is not None:
            write_runner_record(record_path, [runner_case(tid) for tid in ids])
        return subprocess.CompletedProcess(argv, 0, f"{len(ids)} passed in 0.01s", "")


def _base_not_run(_workspace: str, _target: str) -> Callable[[tuple[str, ...]], RerunResult]:
    return lambda _ids: RerunResult(passed=False, ran=False)


@pytest.mark.parametrize(
    ("first_behaviors", "expected_actions"),
    [
        (["fail", "kill"], ["background_rerun_started", "background_rerun_failed", "background_rerun_started"]),
        (["timeout", "kill"], ["background_rerun_started", "background_rerun_failed", "background_rerun_started"]),
        (["kill"], ["background_rerun_started"]),
    ],
    ids=["interrupted-after-failed-rerun", "interrupted-after-timed-out-rerun", "killed-while-rerun-runs"],
)
def test_interrupted_or_killed_rerun_stays_blocked_on_resume(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    background_suite_spawns: StubSuiteSpawns,
    first_behaviors: list[str],
    expected_actions: list[str],
) -> None:
    foreground_calls = _bind_no_foreground(monkeypatch)
    background_suite_spawns.outcome = FAILED_SUITE
    session = _ScriptedRerunSession(first_behaviors)
    bind_id_reruns(monkeypatch, lambda ids, env, cwd: run_failing_ids(ids, env, cwd, session=session), _base_not_run)
    first = deferred_review_context(repo)

    with pytest.raises(KeyboardInterrupt):
        _run_stage(first, [_green_ci_pass])

    assert [event["action"] for event in _rerun_events(repo)] == expected_actions
    calls_before_resume = len(session.calls)
    session.behaviors = ["pass"] * ID_RERUNS_OF_A_FLAKY_PASS
    resumed = _resumed(first)
    result = _run_stage(resumed, [_green_ci_pass])

    assert result.status != StageStatus.APPROVED
    assert len(background_suite_spawns.spawned()) == 1
    assert len(session.calls) == calls_before_resume
    assert foreground_calls == []


@pytest.mark.parametrize("order", ["failed-then-passing", "passing-then-failed"])
def test_failed_and_passing_rows_for_same_commit_stay_blocked_in_both_orders(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    background_suite_spawns: StubSuiteSpawns,
    failing_id_reruns: Any,
    order: str,
) -> None:
    foreground_calls = _bind_no_foreground(monkeypatch)
    head = _git(repo, "rev-parse", "HEAD")
    context = deferred_review_context(repo)
    failed_row = {
        **deferred_stage_3_row(head, ledger_revision=2),
        "test_measurement": "background",
        "test_pass_rate": 0.9,
        "tests_passed": 9,
        "tests_failed": 1,
        "tests_errored": 0,
        "test_exit_code": 1,
        "test_measurement_id": "m-failed",
        "test_failing_ids": [FLAKY_ID],
    }
    passing_row = {
        **deferred_stage_3_row(head, ledger_revision=3),
        "test_measurement": "background",
        "test_pass_rate": 1.0,
        "tests_passed": 10,
        "tests_failed": 0,
        "tests_errored": 0,
        "test_exit_code": 0,
    }
    rows = [failed_row, passing_row] if order == "failed-then-passing" else [passing_row, failed_row]
    for rev, row in enumerate(rows, start=2):
        _append_jsonl(_ledger(repo), {**row, "ledger_revision": rev})
    failing_id_reruns.passes = [True] * ID_RERUNS_OF_A_FLAKY_PASS

    result = _run_stage(context, [_green_ci_pass])

    assert result.status != StageStatus.APPROVED
    assert background_suite_spawns.spawned() == []
    assert failing_id_reruns.calls == []
    assert foreground_calls == []


def test_new_head_with_new_code_state_in_same_process_gets_its_own_full_measurement(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    background_suite_spawns: StubSuiteSpawns,
) -> None:
    background_suite_spawns.outcome = SUITE_PASSED
    foreground_calls: list[tuple[str, dict[str, Any]]] = []

    def failing_head_b(repo_dir: str, **targeted: Any) -> TestMeasurement:
        foreground_calls.append((_git(Path(repo_dir), "rev-parse", "HEAD"), dict(targeted)))
        return FAILED_SUITE

    monkeypatch.setattr(local_tests, "run_measurement", failing_head_b)
    monkeypatch.setattr(local_tests, "_review_failure_loop", lambda *_: None)
    context = deferred_review_context(repo)
    head_a = _git(repo, "rev-parse", "HEAD")
    committed_head_b: list[str] = []

    def same_process_head_transition(ctx: FlowContext) -> dict[str, Any]:
        gate = local_tests._ReviewTestGate(ctx, ctx.target_worktree)
        rate_a, failed_a = gate.evidence({"all_passed": False})
        assert (rate_a, failed_a) == (1.0, False)
        assert stage_measurement(ctx) is not None

        (repo / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
        _git(repo, "add", "src/app.py")
        _git(repo, "commit", "-q", "-m", "resolver commits head B")
        head_b = _git(repo, "rev-parse", "HEAD")
        assert head_b != head_a
        committed_head_b.append(head_b)
        gate.advance_ledger_head(head_a, head_b)

        rate_b, failed_b = gate.evidence({"all_passed": False})
        assert (rate_b, failed_b) == (0.9, True)
        assert gate._tester.background is None
        return {"consensus": {"approved": False, "status": "failed"}, "mergeability": {"is_dirty": False}}

    result = _run_stage(context, [same_process_head_transition])

    assert result.status != StageStatus.APPROVED
    assert len(background_suite_spawns.spawned()) == 1
    assert foreground_calls == [(committed_head_b[0], {})]
