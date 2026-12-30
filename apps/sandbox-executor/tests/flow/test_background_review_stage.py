from __future__ import annotations

import json
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.calibration_outcome import latest_summary_row
from sandbox_executor.entrypoint.targeted_test_mode import NOT_MEASURED
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow import FlowContext, StageResult, StageStatus, run_review_stage
from sandbox_executor.flow.github.ci_unit_step import _UNIT_JOB_NAME, _UNIT_STEP_NAME
from sandbox_executor.flow.review import background_stage_lifetime, ledger_commit, local_tests
from sandbox_executor.flow.review import loop as review_loop
from sandbox_executor.flow.review.background_measurement_record import is_passing_row, worktree_execution_rows
from sandbox_executor.flow.review.background_rerun_checkout import _rerun_record_path
from sandbox_executor.flow.review.background_stage_lifetime import stage_measurement
from sandbox_executor.flow.review.background_suite_process import suite_record_path
from sandbox_executor.flow.stages import review as review_stage
from sandbox_executor.review_ensemble import ConsensusVerdict
from sandbox_executor.test_slots import SlotSettings, full_suite_slot

from tests.flow.github.fake_github import FakeGitHub, ci_checks_payload, merge_view
from tests.flow.helpers import DEFERRED_EXECUTION_BRANCH as EXECUTION_BRANCH
from tests.flow.helpers import (
    SUITE_PASSED,
    StubSuiteSpawns,
    _append_jsonl,
    _git,
    _verified_diff,
    background_review_context,
    deferred_review_context,
    deferred_stage_3_row,
)

GIT_OK = SimpleNamespace(returncode=0, stdout="", stderr="")
REAL_REVIEW_LOOP = review_loop.run_review_loop


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", EXECUTION_BRANCH)
    return repo


@pytest.fixture
def foreground(monkeypatch: pytest.MonkeyPatch, background_suite_spawns: StubSuiteSpawns) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def measure(_repo_dir: str, **targeted: Any) -> TestMeasurement:
        background_suite_spawns.events.append("foreground")
        calls.append(targeted)
        return NOT_MEASURED if targeted.get("targeted") == ([], []) else SUITE_PASSED

    monkeypatch.setattr(local_tests, "run_measurement", measure)
    monkeypatch.setattr(local_tests, "_review_failure_loop", lambda *_: None)
    return calls


def _ledger(repo: Path) -> Path:
    return repo / "holon-knowledge" / "ledger" / "executions.jsonl"


def _real_pass(context: FlowContext, github: FakeGitHub | None = None) -> dict[str, Any]:
    github = github or FakeGitHub(standing_view=merge_view())
    return REAL_REVIEW_LOOP(context, auto_pr=False, max_iterations=1, ci_registration_timeout=0, github=github)


_UNIT_JOB_VIEW = json.dumps(
    {"jobs": [{"name": _UNIT_JOB_NAME, "steps": [{"name": _UNIT_STEP_NAME, "conclusion": "success"}]}]}
)


def _unit_step_cli(args: list[str], _cwd: str) -> subprocess.CompletedProcess[str]:
    if len(args) == 5 and args[:2] == ["run", "view"] and args[3:] == ["--json", "jobs"]:
        return subprocess.CompletedProcess(args, 0, stdout=_UNIT_JOB_VIEW, stderr="")
    raise AssertionError(f"FakeGitHub has no cli backend for gh {args}")


def _green_ci_pass(context: FlowContext) -> dict[str, Any]:
    checks = ci_checks_payload(passed=1, names=[_UNIT_JOB_NAME])
    head = _git(Path(context.target_worktree), "rev-parse", "HEAD")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("shutil.which", lambda *_a, **_k: "/usr/bin/gh")
        return _real_pass(
            context, FakeGitHub(standing_view=merge_view(), checks=checks, head_sha=head, cli=_unit_step_cli)
        )


def _quota_result() -> dict[str, Any]:
    reviewer = {
        "index": 0,
        "agent": "claude-agent",
        "model": "claude-opus-5-5",
        "status": "FAILED",
        "verdict": None,
        "failure_reason": "the reviewer exited with code 3 (quota (resets 2026-11-27T10:30Z): error: quota reached",
    }
    return {
        "consensus": {"approved": False, "status": "failed"},
        "mergeability": {"is_dirty": False},
        "reviewers": [reviewer],
        "ensemble_verdict": str(ConsensusVerdict.FAILED),
    }


def _quota_pass(context: FlowContext) -> dict[str, Any]:
    _real_pass(context)
    return _quota_result()


def _dispatch_only_quota_pass(context: FlowContext) -> dict[str, Any]:
    # why: the real loop builds its test gate before the first reviewer dispatch; this pass stops right there.
    local_tests._ReviewTestGate(context, context.target_worktree)
    return _quota_result()


def _unapproved_pass(context: FlowContext) -> dict[str, Any]:
    local_tests._ReviewTestGate(context, context.target_worktree)
    return {"consensus": {"approved": False, "status": "failed"}, "mergeability": {"is_dirty": False}}


def _finished_suite_pass(context: FlowContext) -> dict[str, Any]:
    result = _unapproved_pass(context)
    # why: the stage records an unconsulted run only when its thread has already ended at the close.
    suite_thread = stage_measurement(context)._thread
    suite_thread.join(30)
    assert not suite_thread.is_alive()
    return result


def _context_with_recorded_row(repo: Path, **fields: Any) -> FlowContext:
    head = _git(repo, "rev-parse", "HEAD")
    _append_jsonl(_ledger(repo), deferred_stage_3_row(head))
    recorded = {"test_pass_rate": 1.0, "tests_passed": 10, "tests_failed": 0, "tests_errored": 0, "test_exit_code": 0}
    passing_row = {**recorded, "test_measurement": "background", "created_at": "2020-01-02T00:00:00Z"}
    _append_jsonl(_ledger(repo), deferred_stage_3_row(head, ledger_revision=2, **{**passing_row, **fields}))
    return background_review_context(repo)


def _commit(repo: Path, name: str, content: str = "x\n") -> str:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", f"add {name}")
    return _git(repo, "rev-parse", "HEAD")


def _background_rows(context: FlowContext) -> list[dict[str, Any]]:
    return [row for row in worktree_execution_rows(context) if row.get("test_measurement") == "background"]


def _assert_nothing_left(repo: Path, context: FlowContext, spawns: StubSuiteSpawns) -> None:
    assert stage_measurement(context) is None
    assert spawns.live() == []
    assert _git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert all(not Path(checkout).parent.exists() for checkout in spawns.checkouts)
    assert not Path(suite_record_path(str(repo))).exists() and not Path(_rerun_record_path(str(repo))).exists()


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


def test_a_step_down_pass_and_a_ledger_only_commit_reuse_the_first_result(repo, background_suite_spawns, foreground):
    context = deferred_review_context(repo)

    def ledger_commit_then_review(ctx: FlowContext) -> dict[str, Any]:
        _commit(repo, "holon-knowledge/ledger/reviews.jsonl", '{"review": 1}\n')
        return _green_ci_pass(ctx)

    result = _run_stage(context, [_quota_pass, ledger_commit_then_review])

    assert result.status == StageStatus.APPROVED
    assert [record["replacement_model"] for record in result.payload["model_step_downs"]] == ["claude-sonnet-4-6"]
    assert len(background_suite_spawns.spawned()) == 1 and foreground == []
    _assert_nothing_left(repo, context, background_suite_spawns)


def test_a_resume_reuses_the_recorded_result_of_the_same_code_state(repo, background_suite_spawns, foreground):
    first = deferred_review_context(repo)
    assert _run_stage(first, [_real_pass]).status == StageStatus.APPROVED
    _commit(repo, "executions/E-3-a-b.md", "notes\n")

    resumed = FlowContext.from_dict(first.to_dict())
    resumed.stage_results["execute"] = first.stage_results["execute"]
    result = _run_stage(resumed, [_green_ci_pass])

    assert result.status == StageStatus.APPROVED
    assert len(background_suite_spawns.spawned()) == 1 and foreground == []
    assert any("Reusing the recorded background test measurement" in line for line in resumed.logs)
    _assert_nothing_left(repo, resumed, background_suite_spawns)


@pytest.mark.parametrize(
    "run",
    [
        SimpleNamespace(outcome=TestMeasurement(0.9, 9, 1, 0, 1, None, "", seconds=5.0), exit_code=0, finished=True),
        SimpleNamespace(outcome=SUITE_PASSED, exit_code=139, finished=True),
        SimpleNamespace(
            outcome=TestMeasurement(None, None, None, None, 124, "the test task timed out after 30 seconds", ""),
            exit_code=0,
            finished=True,
        ),
        SimpleNamespace(outcome=SUITE_PASSED, exit_code=0, finished=False),
    ],
    ids=["failed", "crashed", "timed-out", "unfinished"],
)
def test_a_bad_measurement_of_the_current_code_state_withholds_approval_over_green_ci(
    repo, background_suite_spawns, foreground, run
):
    background_suite_spawns.outcome, background_suite_spawns.exit_code = run.outcome, run.exit_code
    background_suite_spawns.finished = run.finished
    background_suite_spawns.wait_seconds = 60.0 if run.finished else 0.0
    context = deferred_review_context(repo)

    result = _run_stage(context, [_green_ci_pass])

    assert result.status != StageStatus.APPROVED
    assert any("Test evidence for" in line and ": review_local (" in line for line in context.logs)
    assert foreground == [] and not any(map(is_passing_row, _background_rows(context)))
    _assert_nothing_left(repo, context, background_suite_spawns)


def test_a_new_code_state_stops_the_old_group_before_any_new_run(repo, background_suite_spawns, foreground):
    background_suite_spawns.finished = False
    spawned = threading.Event()
    spawn_session = background_suite_spawns.session

    def signalling_session(*args: Any, on_spawn: Callable[[Any], None], **kwargs: Any) -> Any:
        def signal_spawn(process: Any) -> None:
            on_spawn(process)
            spawned.set()

        return spawn_session(*args, on_spawn=signal_spawn, **kwargs)

    background_suite_spawns.session = signalling_session
    context = deferred_review_context(repo)

    def resolver_commit_then_review(ctx: FlowContext) -> dict[str, Any]:
        assert spawned.wait(30)
        _commit(repo, "src/fixed.py")
        return _real_pass(ctx)

    result = _run_stage(context, [_dispatch_only_quota_pass, resolver_commit_then_review])

    assert result.status == StageStatus.APPROVED
    assert background_suite_spawns.events[1:] == ["spawn 4242", "kill 4242", "foreground"]
    _assert_nothing_left(repo, context, background_suite_spawns)


def test_no_run_starts_before_the_head_is_compared_with_the_measured_commit(repo, background_suite_spawns, foreground):
    context = deferred_review_context(repo)
    _commit(repo, "src/fixed.py")

    result = _run_stage(context, [_real_pass])

    assert result.status == StageStatus.APPROVED
    assert background_suite_spawns.events == ["foreground"]
    _assert_nothing_left(repo, context, background_suite_spawns)


def test_a_targeted_review_resume_after_a_deferred_stage_3_halts_unmeasured_without_ci(
    repo, background_suite_spawns, foreground
):
    context = deferred_review_context(repo, targeted_review_tests=True)

    result = _run_stage(context, [_real_pass])

    assert result.status != StageStatus.APPROVED
    assert foreground == [{"targeted": ([], [])}]
    assert background_suite_spawns.events == ["foreground"]


def test_a_targeted_review_resume_after_a_deferred_stage_3_accepts_green_ci_without_full_suite(
    repo, background_suite_spawns, foreground
):
    context = deferred_review_context(repo, targeted_review_tests=True)
    # why: a committed ledger row leaves no pre-iteration commit, so the green CI run is of the reviewed head.
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "ledger rows")

    result = _run_stage(context, [_green_ci_pass])

    assert result.status == StageStatus.APPROVED
    assert foreground == []
    assert background_suite_spawns.events == []
    assert any("Test evidence for" in line and ": ci_head (" in line for line in context.logs)


def test_a_targeted_review_after_a_measured_stage_3_stays_targeted(repo, background_suite_spawns, foreground):
    _append_jsonl(_ledger(repo), deferred_stage_3_row(_git(repo, "rev-parse", "HEAD"), test_measurement=None))
    context = background_review_context(repo, targeted_review_tests=True)

    _run_stage(context, [_real_pass])

    assert [sorted(call) for call in foreground] == [["targeted"]]


@pytest.mark.parametrize(
    ("fields", "approved"),
    [
        ({"test_exit_code": 2}, False),
        ({"test_exit_code": 124}, False),
        ({"tests_failed": 1}, False),
        ({"tests_errored": 1}, False),
        ({"tests_failed": False}, False),
        ({}, True),
    ],
    ids=["usage-exit-code", "timeout-exit-code", "failed", "errored", "boolean-count", "coherent"],
)
def test_a_recorded_row_whose_fields_disagree_blocks_without_measuring_again(
    repo, background_suite_spawns, foreground, fields, approved
):
    context = _context_with_recorded_row(repo, **fields)

    result = _run_stage(context, [_real_pass])

    assert (result.status == StageStatus.APPROVED) is approved
    assert background_suite_spawns.spawned() == [] and foreground == []
    assert is_passing_row(latest_summary_row(worktree_execution_rows(context))) is approved
    _assert_nothing_left(repo, context, background_suite_spawns)


def test_a_recorded_failing_run_without_names_is_adopted_as_blocked(repo, background_suite_spawns, foreground):
    context = _context_with_recorded_row(repo, test_exit_code=1)

    result = _run_stage(context, [_green_ci_pass])

    assert result.status != StageStatus.APPROVED
    assert background_suite_spawns.spawned() == [] and foreground == []
    assert not any(map(is_passing_row, _background_rows(context)))
    _assert_nothing_left(repo, context, background_suite_spawns)


def test_the_run_is_closed_when_reading_its_result_raises(repo, background_suite_spawns, foreground, monkeypatch):
    def broken_record(*_args: Any) -> None:
        raise RuntimeError("the result could not be read")

    exits: list[str] = []
    monkeypatch.setattr(background_stage_lifetime, "record_background_result", broken_record)
    monkeypatch.setattr(review_stage, "restore_branch", lambda _wt, branch, *_a: exits.append(f"restore {branch}"))
    monkeypatch.setattr(ledger_commit, "_commit_pending_ledger_rows", lambda *a, **_k: exits.append(a[2]))
    context = deferred_review_context(repo)

    with pytest.raises(RuntimeError, match="could not be read"):
        _run_stage(context, [_real_pass])

    assert exits[-2:] == [f"restore {EXECUTION_BRANCH}", "stage 4 exit"]
    _assert_nothing_left(repo, context, background_suite_spawns)


def test_a_waiting_slot_request_is_cancelled_when_the_stage_closes(repo, background_suite_spawns, foreground):
    waiting = threading.Event()
    outcomes: list[str | None] = []
    records: list[dict[str, Any]] = []
    checkouts_at_the_wait: list[bool] = []

    def wait_for_slot(checkout: str, *, runner: Any, cancelled: threading.Event) -> TestMeasurement:
        def blocked(_seconds: float) -> None:
            waiting.set()
            cancelled.wait(30)

        settings = SlotSettings(count=1, wait_seconds=3600.0, clock=lambda: 0.0, sleep=blocked)
        with full_suite_slot(checkout, 30.0, settings=settings, cancelled=cancelled) as slot:
            outcomes.append(slot)
            return background_suite_spawns.run_suite(checkout, runner=runner, cancelled=cancelled)

    def dispatch_while_waiting(ctx: FlowContext) -> dict[str, Any]:
        result = _unapproved_pass(ctx)
        assert waiting.wait(30)
        records.append(json.loads(Path(suite_record_path(str(repo))).read_text(encoding="utf-8")))
        checkouts_at_the_wait.append(Path(records[-1]["checkout"]).is_dir())
        return result

    background_suite_spawns.measure = wait_for_slot
    context = deferred_review_context(repo)
    measured_commit = _git(repo, "rev-parse", "HEAD")
    with full_suite_slot(str(repo), 30.0, settings=SlotSettings(count=1)) as held:
        _run_stage(context, [dispatch_while_waiting])

    assert held is not None and outcomes == [None]
    assert background_suite_spawns.spawned() == []
    [record_at_the_wait] = records
    assert sorted(record_at_the_wait) == ["checkout", "commit"] and checkouts_at_the_wait == [True]
    assert record_at_the_wait["commit"] == measured_commit
    assert sorted(path.name for path in (repo / ".git" / "holon-test-slots").iterdir()) == []
    _assert_nothing_left(repo, context, background_suite_spawns)


@pytest.mark.parametrize(
    "live_start",
    ["start-777", "start-other", None],
    ids=["exact-match", "reused-pid", "unreadable"],
)
def test_the_next_start_stops_a_left_behind_suite_only_on_an_exact_match(
    repo, tmp_path, background_suite_spawns, foreground, live_start
):
    checkout = tmp_path / "holon-background-tests-left" / "checkout"
    _git(repo, "worktree", "add", "-q", "--detach", str(checkout), "HEAD")
    record = {"pid": 777, "process_start_time": "start-777", "commit": "c", "checkout": str(checkout)}
    Path(suite_record_path(str(repo))).write_text(json.dumps(record), encoding="utf-8")
    if live_start is not None:
        background_suite_spawns.start_times[777] = live_start
    context = deferred_review_context(repo)

    _run_stage(context, [_real_pass])

    killed = live_start == "start-777"
    kills = ["kill 777"] if killed else []
    assert background_suite_spawns.events[1:3] == [*kills, "spawn 4242"][:2]
    assert ("kill 777" in background_suite_spawns.events) is killed
    assert not checkout.parent.exists()
    _assert_nothing_left(repo, context, background_suite_spawns)


def test_saved_seconds_count_only_a_consulted_result(repo, background_suite_spawns, foreground):
    background_suite_spawns.clock = lambda: 0.0
    consulted = deferred_review_context(repo)
    _run_stage(consulted, [_real_pass])

    assert [row["test_saved_seconds"] for row in _background_rows(consulted)] == [300.0]
    assert consulted.step_timings["background_test_measurement"]["metadata"]["saved_seconds"] == 300.0


def test_an_unconsulted_result_saves_nothing(repo, background_suite_spawns, foreground):
    context = deferred_review_context(repo)

    _run_stage(context, [_dispatch_only_quota_pass, _finished_suite_pass])

    [row] = _background_rows(context)
    assert (row["test_saved_seconds"], row["test_waited_seconds"]) == (0.0, 0.0)
    assert context.step_timings["background_test_measurement"]["metadata"]["saved_seconds"] == 0.0
    _assert_nothing_left(repo, context, background_suite_spawns)


def test_a_superseded_code_state_never_becomes_the_latest_summary(repo, background_suite_spawns, foreground):
    context = deferred_review_context(repo)

    def resolver_commit_then_review(ctx: FlowContext) -> dict[str, Any]:
        _commit(repo, "src/fixed.py")
        return _real_pass(ctx)

    _run_stage(context, [_dispatch_only_quota_pass, resolver_commit_then_review])

    assert _background_rows(context) == []
    assert latest_summary_row(worktree_execution_rows(context))["test_measurement"] == "background_pending"
    _assert_nothing_left(repo, context, background_suite_spawns)
