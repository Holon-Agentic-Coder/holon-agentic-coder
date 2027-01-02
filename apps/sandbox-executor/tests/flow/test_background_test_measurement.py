from __future__ import annotations

import functools
import json
import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.calibration_outcome import latest_summary_row
from sandbox_executor.calibration_rows import is_execution_row
from sandbox_executor.entrypoint.base_snapshot import RerunResult
from sandbox_executor.entrypoint.execution_args import ExecutionArgs
from sandbox_executor.entrypoint.executor import seams as executor_seams
from sandbox_executor.entrypoint.test_failure_loop import LoopOutcome
from sandbox_executor.entrypoint.test_failure_record import recorded_failures
from sandbox_executor.entrypoint.test_measurement import TestMeasurement, run_in_process_group
from sandbox_executor.flow import dispatch as flow_dispatch
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.pipeline_failed_tests import _attach_failed_tests
from sandbox_executor.flow.review import local_tests
from sandbox_executor.flow.review.background_code_state import same_code_state
from sandbox_executor.flow.review.background_flaky_rerun import _CleanCheckoutReruns, judged_flaky_pass
from sandbox_executor.flow.review.background_measurement_record import BackgroundResult, record_background_result
from sandbox_executor.flow.review.background_stage_lifetime import (
    STAGE_MEASUREMENT_ATTR,
    close_stage_measurement,
    ensure_stage_measurement,
    stage_measurement,
)
from sandbox_executor.flow.review.background_suite_process import (
    SuiteProcess,
    process_start_time,
    stop_left_behind,
    suite_record_path,
)
from sandbox_executor.flow.review.background_suite_run import _measure_background_suite, _SuiteRunHooks
from sandbox_executor.flow.review.background_test_measurement import BackgroundSuite, BackgroundTestMeasurement
from sandbox_executor.flow.review.ci_evidence import apply_local_test_evidence
from sandbox_executor.flow.test_evidence import _effective_exit_code
from sandbox_executor.git import run_git
from sandbox_executor.last_test_run import KIND_TRIAL, declared_suite_run_kind, forget_test_runs
from sandbox_executor.ledger.merged import read_merged_rows

from scripts.check_stage3_unmeasured_streak import trailing_unmeasured_streak
from tests.flow.helpers import _append_jsonl, _git, linked_temp_dir

EXECUTION_BRANCH = "I-1-x/P-2-a-b/E-3-a-b/_"
FAILING_ID = "tests/test_a.py::test_x"
PASSED = TestMeasurement(1.0, 10, 0, 0, 0, None, "10 passed", seconds=300.0)
SUITE = functools.partial(
    BackgroundSuite,
    runner_type=lambda session: session,
    measurement_type=TestMeasurement,
    wait_seconds=60.0,
    session=run_in_process_group,
    recorded_failures=recorded_failures,
)
FAILED = local_tests._MeasurementWithOutput(
    **vars(TestMeasurement(0.9, 9, 1, 0, 1, None, "", seconds=5.0)), full_output=f"FAILED {FAILING_ID}"
)
UNNAMED = {"names": [], "omitted": 0, "no_test_name_found": True}
GREEN_CI = {"source": "github_cli", "total": 1, "passed": 1, "failed": 0, "pending": 0, "all_passed": True}


@pytest.fixture(autouse=True)
def no_foreground_suite(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> TestMeasurement:
        raise AssertionError("a second suite run started")

    monkeypatch.setattr(local_tests, "run_measurement", refuse)
    monkeypatch.setattr(local_tests, "_review_failure_loop", lambda *_: None)
    monkeypatch.setattr(local_tests, "run_git", run_git)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


def _ledger(repo: Path) -> Path:
    return repo / "holon-knowledge" / "ledger" / "executions.jsonl"


def _context(repo: Path, *, marker: str = "background_pending", **switches: Any) -> FlowContext:
    head = _git(repo, "rev-parse", "HEAD")
    _append_jsonl(
        _ledger(repo),
        {
            "execution_id": "E-3-a-b",
            "status": "success",
            "summary": "stage 3",
            "created_at": "2020-01-01T00:00:00Z",
            "ledger_revision": 1,
            "head_sha": head,
            "test_pass_rate": None,
            "test_source": "stage_3",
            "test_measurement": marker,
        },
    )
    switches.setdefault("background_test_measurement", True)
    context = FlowContext(token_reduce=False, target_worktree=str(repo), execution_branch=EXECUTION_BRANCH, **switches)
    payload = {"head_sha": head, "exit_code": 0, "test_pass_rate": None, "test_run_error": "deferred"}
    context.stage_results["execute"] = StageResult(FlowStage.EXECUTE, StageStatus.SUCCESS, payload=payload)
    return context


def _measured(measurement: TestMeasurement) -> Any:
    return lambda _checkout, **_kwargs: measurement


def _started(context: FlowContext, suite: BackgroundSuite) -> BackgroundTestMeasurement:
    head = context.stage_results["execute"].payload["head_sha"]
    on_result = functools.partial(record_background_result, context)
    measurement = BackgroundTestMeasurement(head, suite, context.target_worktree, on_result)
    measurement.start()
    setattr(context, STAGE_MEASUREMENT_ATTR, measurement)
    return measurement


# why: a result read while the thread still runs is missing, and a busy host can start that thread late.
def _wait_for_the_end(measurement: BackgroundTestMeasurement) -> None:
    assert measurement._thread is not None
    measurement._thread.join(30)
    assert not measurement._thread.is_alive()


def _in_stage(context: FlowContext, review: Any, suite: Any) -> Any:
    try:
        ensure_stage_measurement(context, context.target_worktree, suite)
        return review()
    finally:
        close_stage_measurement(context)


def _gate_evidence(context: FlowContext, probe: dict[str, Any]) -> tuple[float | None, bool]:
    head = _git(Path(context.target_worktree), "rev-parse", "HEAD")
    gate = local_tests._ReviewTestGate(context, context.target_worktree, pr_head=lambda _t: head)
    rate, failed = gate.evidence(probe)
    apply_local_test_evidence(probe, failed, rate, False, False)
    return rate, failed


def _background_rows(repo: Path) -> list[dict[str, Any]]:
    return [row for row in read_merged_rows(str(_ledger(repo))) if row.get("test_measurement") == "background"]


class _HangingProcess:
    pid = 4242

    def __init__(self) -> None:
        self.spawned = threading.Event()
        self.killed = threading.Event()
        self.returncode: int | None = None

    def communicate(self, timeout: float | None = None) -> tuple[str, str]:
        self.killed.wait(30)
        self.returncode = -9
        return "", ""

    def poll(self) -> int | None:
        return self.returncode


def _hanging_suite(process: _HangingProcess, kills: list[tuple[int, int]], wait_seconds: float) -> BackgroundSuite:
    def measure(checkout: str, runner: Any, **_kwargs: Any) -> TestMeasurement:
        result = runner(["pytest"], checkout, 30.0, None)
        return TestMeasurement(None, None, None, None, result.returncode, "no pytest summary line", "")

    def session(argv: list[str], *_args: Any, on_spawn: Any) -> subprocess.CompletedProcess[str]:
        on_spawn(process)
        process.spawned.set()
        process.communicate()
        return subprocess.CompletedProcess(argv, process.returncode or 0, "", "")

    def kill_group(pid: int, signal_number: int) -> None:
        kills.append((pid, signal_number))
        process.killed.set()

    return SUITE(measure, wait_seconds=wait_seconds, session=session, kill_group=kill_group)


def test_stage_3_with_the_flag_defers_the_full_suite_and_records_not_yet_measured(monkeypatch):
    precheck = TestMeasurement(1.0, 2, 0, 0, 0, None, "", mode="targeted", seconds=2.0)
    monkeypatch.setattr(executor_seams, "run_impacted_precheck", lambda *_a, **_k: precheck)
    monkeypatch.setattr(executor_seams, "measure_executor_tests", lambda *_a, **_k: pytest.fail("full suite ran"))
    monkeypatch.setattr(executor_seams, "touch_set_from_plan", lambda _plan: ["src/a.py"])
    args = ExecutionArgs.from_argv(["executor", "plan/_", "codex", "m", "--background-test-measurement"])
    run = SimpleNamespace(args=args, repo_dir="/w", repo=None, exec_status="success", plan_content="plan")

    fields = executor_seams.measure_run_tests(run, None)

    assert (args.background_test_measurement, args.plan_branch) == (True, "plan/_")
    assert fields["test_pass_rate"] is None
    assert (fields["test_measurement"], fields["test_source"], fields["test_mode"]) == (
        "background_pending",
        "stage_3",
        "full",
    )
    assert fields["test_runs"] == [{"source": "impacted_precheck", "test_mode": "targeted", "test_seconds": 2.0}]
    assert _effective_exit_code({"exit_code": 0, **fields}) == 0


def test_stage_3_with_the_flag_still_records_a_failed_precheck(monkeypatch):
    precheck = TestMeasurement(0.5, 1, 1, 0, 1, None, "", mode="targeted", seconds=2.0)
    monkeypatch.setattr(executor_seams, "run_impacted_precheck", lambda *_a, **_k: precheck)
    monkeypatch.setattr(executor_seams, "touch_set_from_plan", lambda _plan: ["src/a.py"])
    args = ExecutionArgs.from_argv(["executor", "plan/_", "codex", "m", "--background-test-measurement"])
    run = SimpleNamespace(args=args, repo_dir="/w", repo=None, exec_status="success", plan_content="plan")

    fields = executor_seams.measure_run_tests(run, None)

    assert (fields["test_pass_rate"], fields["test_exit_code"]) == (0.5, 1)
    assert "test_measurement" not in fields


@pytest.mark.parametrize(
    ("switches", "executor_args"),
    [
        ({}, ["b"]),
        ({"background_test_measurement": True}, ["b", "--background-test-measurement"]),
        ({"background_test_measurement": True, "targeted_review_tests": True}, ["b"]),
        ({"background_test_measurement": True, "dry_run": True}, ["b"]),
    ],
)
def test_only_the_executor_receives_the_flag_and_only_while_it_is_active(switches, executor_args):
    context = FlowContext(token_reduce=False, **switches)

    assert flow_dispatch._role_arguments(context, "executor", ["b"]) == executor_args
    assert "--background-test-measurement" not in flow_dispatch._role_arguments(context, "review-loop", ["b"])
    assert flow_dispatch._role_arguments(context, "planner", ["b"]) == ["b"]


def test_background_suite_runs_child_in_temporary_checkout(repo):
    before = (
        _git(repo, "worktree", "list", "--porcelain"),
        _git(repo, "rev-parse", "HEAD"),
        _git(repo, "status", "--porcelain"),
    )
    seen: list[str] = []
    code = "import os; print(os.getcwd()); print(os.popen('git rev-parse HEAD').read())"

    records: list[dict[str, Any]] = []
    live_start_times: list[str | None] = []
    record_path = suite_record_path(str(repo))

    def measure(checkout: str, runner: Any, **_kwargs: Any) -> TestMeasurement:
        records.append(json.loads(Path(record_path).read_bytes()))
        seen.extend(runner([sys.executable, "-c", code], checkout, 30.0, None).stdout.split())
        return PASSED

    def session(*args: Any, on_spawn: Any) -> subprocess.CompletedProcess[str]:
        def recorded_spawn(process: Any) -> None:
            on_spawn(process)
            records.append(json.loads(Path(record_path).read_bytes()))
            live_start_times.append(process_start_time(process.pid))

        return run_in_process_group(*args, on_spawn=recorded_spawn)

    measurement = BackgroundTestMeasurement(_git(repo, "rev-parse", "HEAD"), SUITE(measure, session=session), str(repo))
    measurement.start()
    result = measurement.result_for(_git(repo, "rev-parse", "HEAD"))
    records.append(json.loads(Path(record_path).read_bytes()))
    measurement.close()

    assert result is not None and result.passed
    assert seen[1] == _git(repo, "rev-parse", "HEAD")
    before_the_spawn, record, after_the_process_ended = records
    assert (record["commit"], Path(record["checkout"]).resolve()) == (seen[1], Path(seen[0]).resolve())
    assert live_start_times == [record["process_start_time"]] and record["process_start_time"]
    assert isinstance(record["pid"], int)
    assert before_the_spawn == after_the_process_ended == {"commit": record["commit"], "checkout": record["checkout"]}
    assert not Path(record_path).exists()
    assert Path(seen[0]).resolve() != repo.resolve() and not Path(seen[0]).exists()
    assert (
        _git(repo, "worktree", "list", "--porcelain"),
        _git(repo, "rev-parse", "HEAD"),
        _git(repo, "status", "--porcelain"),
    ) == before


def test_a_passing_run_approves_over_green_ci_and_records_a_later_summary_row(repo):
    context = _context(repo)
    clock = iter([0.0, 100.0, 130.0]).__next__
    _wait_for_the_end(_started(context, SUITE(_measured(PASSED), clock=clock)))

    rate, failed = _gate_evidence(context, dict(GREEN_CI))

    assert (rate, failed) == (1.0, False)
    rows = read_merged_rows(str(_ledger(repo)))
    latest = latest_summary_row([row for row in rows if is_execution_row(row, "E-3-a-b")])
    assert (latest["test_pass_rate"], latest["test_measurement"], latest["head_sha"]) == (
        1.0,
        "background",
        _git(repo, "rev-parse", "HEAD"),
    )
    assert (latest["summary"], latest["ledger_revision"], latest["test_source"]) == ("stage 3", 2, "stage_3")
    assert (latest["test_waited_seconds"], latest["test_saved_seconds"]) == (30.0, 270.0)
    assert trailing_unmeasured_streak(rows) == 0
    timing = context.step_timings["background_test_measurement"]
    assert (timing["wall_seconds"], timing["metadata"]["saved_seconds"]) == (300.0, 270.0)
    assert any("passed in 300.0s; review waited 30.0s; saved 270.0s." in line for line in context.logs)
    assert Path(suite_record_path(str(repo))).exists()
    close_stage_measurement(context)
    assert not Path(suite_record_path(str(repo))).exists()


def test_a_failing_run_blocks_green_ci_and_hands_the_failing_names_to_the_resolver(repo, monkeypatch):
    failing = local_tests._MeasurementWithOutput(
        **vars(TestMeasurement(0.9, 9, 1, 0, 1, None, "", seconds=5.0)), full_output=f"FAILED {FAILING_ID}"
    )
    outcome = LoopOutcome("unresolved", failing, "introduced", failing_ids=(FAILING_ID,), signature="sig")
    loop = SimpleNamespace(run=lambda *_a: outcome, ports=None)
    monkeypatch.setattr(local_tests, "_review_failure_loop", lambda *_: loop)
    context = _context(repo)
    _started(context, SUITE(_measured(failing)))
    probe = dict(GREEN_CI)

    assert _gate_evidence(context, probe) == (0.9, True)
    assert probe["all_passed"] is False
    assert probe["test_failure"]["failing_ids"] == [FAILING_ID]
    assert probe["local_test_excerpt"].startswith(f"failing: {FAILING_ID}")
    close_stage_measurement(context)


def test_a_timed_out_run_withholds_approval_over_green_ci_and_leaves_nothing_behind(repo):
    context = _context(repo)
    process, kills = _HangingProcess(), []
    _started(context, _hanging_suite(process, kills, wait_seconds=0.0))
    assert process.spawned.wait(30)
    probe = dict(GREEN_CI)

    rate, failed = _gate_evidence(context, probe)
    close_stage_measurement(context)

    assert (rate, failed, probe["all_passed"]) == (None, True, False)
    assert "did not finish within 0 seconds" in probe["test_run_error"]
    assert kills == [(4242, 9)]
    rows = _background_rows(repo)
    assert len(rows) == 1 and "did not finish within 0 seconds" in rows[0]["test_run_error"]
    assert _git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1


def test_a_run_that_cannot_start_withholds_approval(repo):
    context = _context(repo)
    context.stage_results["execute"].payload["head_sha"] = "0" * 40
    measurement = BackgroundTestMeasurement("0" * 40, SUITE(_measured(PASSED)), str(repo))
    measurement.start()

    result = measurement.result_for("0" * 40)
    measurement.close()

    assert result is not None and result.blocks
    assert "could not be created" in result.outcome()


@pytest.mark.parametrize(
    ("stale", "current", "verdict"),
    [
        (TestMeasurement(0.5, 5, 5, 0, 1, None, "", seconds=5.0), PASSED, (1.0, False)),
        (PASSED, TestMeasurement(0.5, 5, 5, 0, 1, None, "", seconds=5.0), (0.5, True)),
    ],
)
def test_a_superseded_head_is_judged_by_todays_rules_and_gets_no_row(repo, monkeypatch, stale, current, verdict):
    context = _context(repo)
    _started(context, SUITE(_measured(stale)))
    (repo / "b.txt").write_text("b\n", encoding="utf-8")
    _git(repo, "add", "b.txt")
    _git(repo, "commit", "-q", "-m", "resolver")
    foreground = []
    monkeypatch.setattr(local_tests, "run_measurement", lambda *_a, **_k: foreground.append(1) or current)

    rate, failed = _gate_evidence(context, {"source": "local_tests"})
    close_stage_measurement(context)

    assert ((rate, failed), foreground) == (verdict, [1])
    assert _background_rows(repo) == []


def test_reviewers_start_before_the_background_run_finishes_and_one_suite_serves_the_gate(repo):
    context = _context(repo)
    reviewers_dispatched = threading.Event()
    suite_runs: list[str] = []

    def measure(checkout: str, **_kwargs: Any) -> TestMeasurement:
        suite_runs.append(checkout)
        assert reviewers_dispatched.wait(30)
        return PASSED

    def review() -> tuple[float | None, bool]:
        reviewers_dispatched.set()
        first = _gate_evidence(context, dict(GREEN_CI))
        return first if first == _gate_evidence(context, dict(GREEN_CI)) else (None, True)

    assert _in_stage(context, review, lambda: SUITE(measure)) == (1.0, False)
    assert len(suite_runs) == 1


def test_a_run_without_a_pass_rate_withholds_approval_over_green_ci(repo):
    context = _context(repo)
    _started(context, SUITE(_measured(TestMeasurement(None, None, None, None, 0, None, "", seconds=1.0))))
    probe = dict(GREEN_CI)

    rate, failed = _gate_evidence(context, probe)
    close_stage_measurement(context)

    assert (rate, failed, probe["all_passed"]) == (None, True, False)
    rows = _background_rows(repo)
    assert len(rows) == 1 and rows[0]["test_pass_rate"] is None


def test_a_ledger_only_commit_keeps_the_result(repo):
    context = _context(repo)
    measurement = _started(context, SUITE(_measured(PASSED)))
    tested = _git(repo, "rev-parse", "HEAD")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "ledger")
    gate = local_tests._ReviewTestGate(context, str(repo))
    gate.advance_ledger_head(tested, _git(repo, "rev-parse", "HEAD"))

    assert gate.evidence({"source": "local_tests"}) == (1.0, False)
    measurement.close()


@pytest.mark.parametrize("ending", ["success", "halt", "error"])
def test_stage_4_leaves_no_suite_process_and_no_checkout_on_any_path(repo, ending):
    context = _context(repo)
    process, kills = _HangingProcess(), []

    def review() -> str:
        assert stage_measurement(context) is not None
        assert process.spawned.wait(30)
        if ending == "error":
            raise RuntimeError("review crashed")
        return ending

    if ending == "error":
        with pytest.raises(RuntimeError):
            _in_stage(context, review, lambda: _hanging_suite(process, kills, 60.0))
    else:
        assert _in_stage(context, review, lambda: _hanging_suite(process, kills, 60.0)) == ending

    assert stage_measurement(context) is None
    assert process.returncode == -9 and kills == [(4242, 9)]
    assert _git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert not any(name.startswith("holon-background-tests-") for name in os.listdir(os.path.dirname(repo)))


def test_a_resume_reuses_a_recorded_passing_row_and_otherwise_measures_again(repo):
    context = _context(repo)
    result = BackgroundResult(_git(repo, "rev-parse", "HEAD"), PASSED, 300.0, 0.0)
    record_background_result(context, result)
    record_background_result(context, result)

    reused = _in_stage(
        context,
        lambda: stage_measurement(context).result_for(_git(repo, "rev-parse", "HEAD")),
        lambda: SUITE(lambda *_a, **_k: pytest.fail("spawned")),
    )
    spawned: list[str] = []
    fresh = _context(repo, marker="background_pending")
    fresh.execution_branch = "I-1-x/P-2-a-b/E-4-a-b/_"
    _append_jsonl(
        _ledger(repo),
        {"execution_id": "E-4-a-b", "created_at": "2020-01-01T00:00:00Z", "test_measurement": "background_pending"},
    )
    _in_stage(
        fresh,
        lambda: stage_measurement(fresh).result_for(_git(repo, "rev-parse", "HEAD")),
        lambda: SUITE(lambda c, **_k: spawned.append(c) or PASSED),
    )

    assert len(_background_rows(repo)) == 2
    assert reused.passed and reused.waited_seconds == 0.0
    assert len(spawned) == 1


@pytest.mark.parametrize(
    "switches",
    [
        {"background_test_measurement": False},
        {"targeted_execute_tests": True},
        {"targeted_review_tests": True},
        {"dry_run": True},
        {"intent_data": {"parent_intent_id": "I-1-parent/_"}},
    ],
)
def test_an_inactive_switch_runs_the_review_directly(repo, switches):
    context = _context(repo, **switches)

    assert _in_stage(context, lambda: "reviewed", lambda: pytest.fail("suite built")) == "reviewed"


def test_a_stage_3_result_that_was_measured_starts_no_background_run(repo):
    context = _context(repo, marker="")

    assert _in_stage(context, lambda: "reviewed", lambda: pytest.fail("suite built")) == "reviewed"


def _commit(repo: Path, name: str) -> str:
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(f"{name}\n", encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", name)
    return _git(repo, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    ("paths", "same"),
    [
        (["holon-knowledge/ledger/executions.jsonl"], True),
        (["holon-knowledge/ledger/pending/executions/I-1-x.jsonl", "plans/I-1-x/P-2_calibration.md"], True),
        (["executions/E-3-a-b.md"], True),
        (["src/a.py"], False),
        (["executions/E-3-a-b.md", "tests/test_a.py"], False),
        (["holon-knowledge/kb/failure_modes/KB-1.json"], False),
    ],
)
def test_two_commits_are_one_code_state_only_when_they_differ_in_bookkeeping_paths(repo, paths, same):
    measured = _git(repo, "rev-parse", "HEAD")
    head = [_commit(repo, path) for path in paths][-1]

    assert same_code_state(str(repo), measured, head) is same
    assert same_code_state(str(repo), head, head) is True


def test_an_unknown_commit_is_never_the_same_code_state(repo):
    head = _git(repo, "rev-parse", "HEAD")

    assert same_code_state(str(repo), "0" * 40, head) is False
    assert same_code_state(str(repo), head, "") is False


def test_a_background_run_under_a_symlinked_temporary_directory_resolves_its_paths(tmp_path):
    linked = linked_temp_dir(tmp_path)
    repo = linked / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "base")
    head = _git(repo, "rev-parse", "HEAD")
    seen: list[str] = []
    code = "import os; print(os.getcwd())"

    def measure(checkout: str, runner: Any, **_kwargs: Any) -> TestMeasurement:
        seen.append(checkout)
        seen.extend(runner([sys.executable, "-c", code], checkout, 30.0, None).stdout.split())
        return PASSED

    measurement = BackgroundTestMeasurement(head, SUITE(measure), str(repo))
    measurement.start(temp_root=str(linked))
    result = measurement.result_for(head)
    measurement.close()

    checkout, child_cwd = (Path(path) for path in seen)
    assert result is not None and result.passed
    assert checkout == checkout.resolve() == child_cwd.resolve()
    assert checkout.parent.parent == (tmp_path / "real-temp").resolve()
    assert not checkout.parent.exists() and not Path(suite_record_path(str(repo))).exists()
    assert _git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1


def _left_behind(repo: Path, tmp_path: Path, start_time: str | None) -> tuple[str, Path]:
    checkout = tmp_path / "holon-background-tests-left" / "checkout"
    _git(repo, "worktree", "add", "-q", "--detach", str(checkout), "HEAD")
    record_path = suite_record_path(str(repo))
    record = {"pid": 4242, "process_start_time": start_time, "commit": "c", "checkout": str(checkout)}
    Path(record_path).write_text(json.dumps(record), encoding="utf-8")
    return record_path, checkout


@pytest.mark.parametrize(
    ("recorded", "live", "kills"),
    [
        ("12345", "12345", [(4242, 9)]),
        ("12345", "99999", []),
        ("12345", None, []),
        (None, None, []),
    ],
    ids=["exact-match", "reused-pid", "unreadable", "unrecorded"],
)
def test_a_left_behind_suite_is_killed_only_on_an_exact_pid_and_start_time_match(repo, tmp_path, recorded, live, kills):
    record_path, checkout = _left_behind(repo, tmp_path, recorded)
    killed: list[tuple[int, int]] = []

    assert stop_left_behind(str(repo), record_path, {4242: live}.get, lambda *call: killed.append(call)) is True

    assert killed == kills
    assert not Path(record_path).exists() and not checkout.parent.exists()
    assert _git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1


def test_no_record_means_nothing_to_stop(repo):
    assert stop_left_behind(str(repo), suite_record_path(str(repo)), lambda _pid: pytest.fail("read"), None) is False


def test_the_start_time_of_a_live_process_is_read_on_this_host():
    assert process_start_time(os.getpid()) not in (None, "")
    assert process_start_time(os.getpid()) == process_start_time(os.getpid())


def test_a_closed_suite_process_refuses_to_spawn_and_cancels_a_slot_wait():
    process = SuiteProcess(lambda *_a, **_k: pytest.fail("spawned"), lambda _pid: None, lambda *_a: None)

    process.kill()

    assert process.cancelled.is_set()
    with pytest.raises(OSError, match="closed before the suite started"):
        process(["pytest"], "/w", 1.0)


@pytest.fixture
def no_earlier_runs() -> Iterator[None]:
    forget_test_runs()
    yield
    forget_test_runs()


def _names_of_a_halt(context: FlowContext) -> dict[str, Any] | None:
    halted = StageResult(FlowStage.REVIEW, StageStatus.HALTED_FOR_HUMAN, payload={})
    _attach_failed_tests(context, FlowStage.REVIEW, halted)
    return halted.payload.get("failed_tests")


@pytest.mark.usefixtures("no_earlier_runs")
@pytest.mark.parametrize("reruns_pass", [True, False])
def test_a_failing_background_run_names_its_tests_at_the_halt_unless_the_reruns_pass(repo, reruns_pass):
    context = _context(repo)
    measurement = _started(context, SUITE(_measured(FAILED)))
    named = {"names": [FAILING_ID], "omitted": 0}

    result = measurement.result_for(measurement.commit)
    after_the_run = _names_of_a_halt(context)
    if reruns_pass:
        measurement.judged_flaky(judged_flaky_pass(result.measurement))
    else:
        measurement.rerun_failed((FAILING_ID,))
    after_the_reruns = _names_of_a_halt(context)
    close_stage_measurement(context)

    assert (after_the_run, after_the_reruns) == (named, None if reruns_pass else named)
    assert any(line.endswith(f"halted: failed tests: {FAILING_ID}") for line in context.logs)


@pytest.mark.usefixtures("no_earlier_runs")
def test_a_background_run_that_did_not_finish_names_no_test_at_the_halt(repo):
    context = _context(repo)
    process = _HangingProcess()
    measurement = _started(context, _hanging_suite(process, [], wait_seconds=0.0))
    assert process.spawned.wait(30)

    measurement.result_for(measurement.commit)
    close_stage_measurement(context)

    assert _names_of_a_halt(context) == UNNAMED


@pytest.mark.usefixtures("no_earlier_runs")
def test_a_background_run_the_review_never_consulted_names_nothing_at_the_halt(repo):
    context = _context(repo)
    measurement = _started(context, SUITE(_measured(FAILED)))
    _wait_for_the_end(measurement)

    finished = measurement.finished_result()
    close_stage_measurement(context)

    assert finished is not None and finished.failing_ids == (FAILING_ID,)
    assert _names_of_a_halt(context) is None


@pytest.mark.usefixtures("no_earlier_runs")
def test_a_resume_that_takes_over_a_stored_failing_result_names_its_tests_at_the_halt(repo):
    context = _context(repo)
    head = _git(repo, "rev-parse", "HEAD")
    record_background_result(context, BackgroundResult(head, FAILED, 5.0, 0.0, True, (FAILING_ID,)))

    _in_stage(
        context,
        lambda: stage_measurement(context).result_for(head),
        lambda: SUITE(lambda *_a, **_k: pytest.fail("spawned")),
    )

    assert _names_of_a_halt(context) == {"names": [FAILING_ID], "omitted": 0}


@pytest.mark.usefixtures("no_earlier_runs")
@pytest.mark.parametrize(("failed", "errored", "omitted"), [(120, 0, 110), (100, 20, 110), (12, 3, 2)])
def test_a_stored_failing_result_counts_the_tests_that_its_row_left_out(repo, failed, errored, omitted):
    context = _context(repo)
    head = _git(repo, "rev-parse", "HEAD")
    # why: in the last case three tests fail and then error in their teardown, so the counts exceed the tests.
    ids = [f"tests/test_a.py::test_{number:03}" for number in range(12 if failed == 12 else failed + errored)]
    output = "\n".join(f"FAILED {test_id}" for test_id in ids)
    counts = TestMeasurement(0.5, failed + errored, failed, errored, 1, None, "", seconds=5.0)
    measured = local_tests._MeasurementWithOutput(**vars(counts), full_output=output)
    record_background_result(context, BackgroundResult(head, measured, 5.0, 0.0, True, recorded_failures(output)[0]))

    _in_stage(
        context,
        lambda: stage_measurement(context).result_for(head),
        lambda: SUITE(lambda *_a, **_k: pytest.fail("spawned")),
    )

    assert _names_of_a_halt(context) == {"names": ids[:10], "omitted": omitted}


@pytest.mark.usefixtures("no_earlier_runs")
def test_a_stored_failing_result_without_names_says_that_no_test_name_was_found(repo):
    context = _context(repo)
    suite = SUITE(lambda *_a, **_k: pytest.fail("spawned"))
    measurement = BackgroundTestMeasurement(_git(repo, "rev-parse", "HEAD"), suite, str(repo))

    measurement.adopt(suite.recorded({"test_pass_rate": 0.9, "tests_failed": 1, "test_exit_code": 1}))
    measurement.result_for(measurement.commit)

    assert _names_of_a_halt(context) == UNNAMED


def test_the_suite_and_the_reruns_of_a_background_run_are_trials_until_the_gate_takes_the_result(repo):
    kinds: list[str | None] = []

    def run_task(_checkout: str, **_kwargs: Any) -> TestMeasurement:
        kinds.append(declared_suite_run_kind())
        return PASSED

    def rerun_ids(failing_ids: tuple[str, ...], _env: Any, *, cwd: str) -> RerunResult:
        kinds.append(declared_suite_run_kind())
        return RerunResult(passed=bool(failing_ids))

    hooks = _SuiteRunHooks(run_task, recorded_failures, TestMeasurement)
    _measure_background_suite(str(repo), runner=SimpleNamespace(), cancelled=threading.Event(), hooks=hooks)
    background = SimpleNamespace(repo_dir=str(repo), commit=_git(repo, "rev-parse", "HEAD"))
    _CleanCheckoutReruns(rerun_ids, background, [])((FAILING_ID,), {})

    assert kinds == [KIND_TRIAL, KIND_TRIAL]
    assert declared_suite_run_kind() is None
