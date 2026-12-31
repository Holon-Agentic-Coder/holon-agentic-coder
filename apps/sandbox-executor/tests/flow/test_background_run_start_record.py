from __future__ import annotations

import ast
import functools
import json
import os
import shlex
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint.test_failure_record import recorded_failures
from sandbox_executor.entrypoint.test_measurement import TIMEOUT_EXIT_CODE, TestMeasurement, measure_from_result
from sandbox_executor.flow import FlowContext, StageResult, StageStatus, run_review_stage
from sandbox_executor.flow.review import background_measurement_record, background_run_state, local_tests
from sandbox_executor.flow.review import loop as review_loop
from sandbox_executor.flow.review.background_rerun_checkout import _rerun_record_path
from sandbox_executor.flow.review.background_run_state import _run_state_path, _write_run_state
from sandbox_executor.flow.review.background_suite_process import suite_record_path
from sandbox_executor.flow.review.background_suite_run import _measure_background_suite, _SuiteRunHooks
from sandbox_executor.flow.review.background_test_measurement import BackgroundSuite
from sandbox_executor.git import run_git
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.ledger.rows import ActionRecord, SummaryRecord

from tests.flow.github.fake_github import FakeGitHub, checks_for, merge_view
from tests.flow.helpers import (
    DEFERRED_EXECUTION_BRANCH,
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
FAILING_ID = "tests/test_suite.py::test_one"
TWELVE_TESTS = tuple(f"tests/test_suite.py::test_{idx:02d}" for idx in range(12))
TWO_FAILURES = TWELVE_TESTS[:2]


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


def _run_review(context: FlowContext, *, pr_head: str | None = None) -> StageResult:
    def review_pass(*, context: FlowContext, **_kwargs: Any) -> dict[str, Any]:
        context.review_iterations_done += 1
        wt = Path(context.target_worktree)
        checks = checks_for({"source": "github_cli", "all_passed": True})
        head = pr_head or _git(wt, "rev-parse", "HEAD")
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("shutil.which", lambda *_a, **_k: "/usr/bin/gh")
            github = FakeGitHub(standing_view=merge_view(), checks=checks, head_sha=head)
            return REAL_REVIEW_LOOP(context, auto_pr=False, max_iterations=1, ci_registration_timeout=0, github=github)

    with pytest.MonkeyPatch.context() as mp, _verified_diff():
        mp.setattr("shutil.which", lambda *_a, **_k: None)
        mp.setattr("sandbox_executor.flow.stages.review.run_git", lambda *_a, **_k: GIT_OK)
        mp.setattr("sandbox_executor.flow.stages.review.at_stage_boundary", lambda *_a, **_k: None)
        mp.setattr("sandbox_executor.flow.stages.review._checkout_execution_branch", lambda *_a, **_k: None)
        mp.setattr("sandbox_executor.flow.review.loop.run_review_loop", review_pass)
        return run_review_stage(context)


def _bind_no_foreground(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(local_tests, "run_measurement", lambda _repo, **kw: calls.append(kw) or SUITE_PASSED)
    return calls


def _shim_record_target(env: Mapping[str, str]) -> tuple[str, str] | None:
    addopts = shlex.split(env.get("PYTEST_ADDOPTS", ""))
    module_name = next(
        (
            addopts[i + 1]
            for i, tok in enumerate(addopts[:-1])
            if tok == "-p" and addopts[i + 1].startswith("_holon_bg_record_")
        ),
        "",
    )
    if not module_name:
        return None
    for entry in env.get("PYTHONPATH", "").split(os.pathsep):
        shim = Path(entry) / f"{module_name}.py"
        if shim.is_file():
            tree = ast.parse(shim.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_RecordPlugin":
                    path_arg, nonce_arg = node.args
                    if isinstance(path_arg, ast.Constant) and isinstance(nonce_arg, ast.Constant):
                        return str(path_arg.value), str(nonce_arg.value)
    return None


class _StubRunner:
    def __init__(self, session: Any) -> None:
        self._session = session
        self.last_output = ""

    def __call__(self, argv: list[str], cwd: str, timeout: float) -> subprocess.CompletedProcess[str]:
        result = self._session(argv, cwd, timeout, {"PYTEST_ADDOPTS": "-rfE"})
        self.last_output = "\n".join(part for part in (result.stdout, result.stderr) if part)
        return result


def _bind_pipeline(
    monkeypatch: pytest.MonkeyPatch, session_fn: Callable[..., subprocess.CompletedProcess[str]]
) -> None:
    def stub_task(checkout: str, *, runner: Any, cancelled: Any) -> TestMeasurement:
        del cancelled
        return measure_from_result(runner(["uv", "run", "task", "test"], checkout, 60.0))

    hooks = _SuiteRunHooks(stub_task, recorded_failures, TestMeasurement)
    measure = functools.partial(_measure_background_suite, hooks=hooks)
    suite = BackgroundSuite(measure, _StubRunner, TestMeasurement, 60.0, session_fn, recorded_failures)
    monkeypatch.setattr(local_tests, "background_suite", lambda: suite)
    monkeypatch.setattr(local_tests, "run_git", run_git)


def test_killed_before_result_row_stays_blocked_on_resume_and_names_way_on(
    repo: Path, monkeypatch: pytest.MonkeyPatch, background_suite_spawns: StubSuiteSpawns
) -> None:
    foreground_calls = _bind_no_foreground(monkeypatch)
    background_suite_spawns.outcome = SUITE_PASSED
    first = deferred_review_context(repo)

    def kill_before_result_row(*_args: Any, **_kwargs: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(background_measurement_record, "_append_execution_row", kill_before_result_row)
    with pytest.raises(KeyboardInterrupt):
        _run_review(first)

    rows = read_merged_rows(str(_ledger(repo)))
    assert any(r.get("entry_type") == "action" and r.get("action") == "background_suite_started" for r in rows)
    assert not any(r.get("test_measurement") == "background" for r in rows)

    monkeypatch.undo()
    foreground_calls = _bind_no_foreground(monkeypatch)
    resumed = _resumed(first)
    result = _run_review(resumed)

    assert result.status != StageStatus.APPROVED
    assert len(background_suite_spawns.spawned()) == 1
    assert foreground_calls == []
    assert any("commit a new code state" in line for line in resumed.logs)


@pytest.mark.parametrize("fail_at", ["start-write", "result-write"])
def test_failing_ledger_write_stays_blocked_on_resume_and_names_way_on(
    repo: Path, monkeypatch: pytest.MonkeyPatch, background_suite_spawns: StubSuiteSpawns, fail_at: str
) -> None:
    foreground_calls = _bind_no_foreground(monkeypatch)
    background_suite_spawns.outcome = SUITE_PASSED
    first = deferred_review_context(repo)

    if fail_at == "start-write":
        monkeypatch.setattr(background_run_state, "try_append_ledger_line", lambda *_a, **_k: False)
    else:
        monkeypatch.setattr(background_measurement_record, "try_append_ledger_line", lambda *_a, **_k: False)

    first_result = _run_review(first)
    assert first_result.status != StageStatus.APPROVED
    assert any("commit a new code state" in line for line in first.logs)
    spawns_after_first = len(background_suite_spawns.spawned())
    assert spawns_after_first == (0 if fail_at == "start-write" else 1)

    monkeypatch.undo()
    foreground_calls = _bind_no_foreground(monkeypatch)
    resumed = _resumed(first)
    resumed_result = _run_review(resumed)

    assert resumed_result.status != StageStatus.APPROVED
    assert len(background_suite_spawns.spawned()) == spawns_after_first
    assert foreground_calls == []
    assert any("commit a new code state" in line for line in resumed.logs)


def test_failing_flaky_ledger_write_blocks_first_run_and_resume(
    repo: Path, monkeypatch: pytest.MonkeyPatch, background_suite_spawns: StubSuiteSpawns, failing_id_reruns: Any
) -> None:
    _bind_no_foreground(monkeypatch)
    background_suite_spawns.outcome = TestMeasurement(
        0.9, 9, 1, 0, 1, None, f"FAILED {FAILING_ID}\n1 failed, 9 passed", seconds=5.0
    )
    failing_id_reruns.passes = [True] * 4
    real_append = background_measurement_record.try_append_ledger_line

    def fail_flaky_row(path: str, row: dict[str, Any], **kwargs: Any) -> bool:
        if row.get("flaky_of"):
            return False
        return real_append(path, row, **kwargs)

    monkeypatch.setattr(background_measurement_record, "try_append_ledger_line", fail_flaky_row)
    first = deferred_review_context(repo)

    first_result = _run_review(first)

    assert first_result.status != StageStatus.APPROVED
    assert any("commit a new code state" in line for line in first.logs)
    reruns_after_first = len(failing_id_reruns.calls)
    assert reruns_after_first > 0

    monkeypatch.undo()
    foreground_calls = _bind_no_foreground(monkeypatch)
    failing_id_reruns.passes = [True] * 4
    resumed = _resumed(first)
    resumed_result = _run_review(resumed)

    assert resumed_result.status != StageStatus.APPROVED
    assert len(background_suite_spawns.spawned()) == 1
    assert len(failing_id_reruns.calls) == reruns_after_first
    assert foreground_calls == []
    assert any("commit a new code state" in line for line in resumed.logs)


def test_legacy_interrupted_rerun_without_start_record_stays_blocked_on_resume(
    repo: Path, monkeypatch: pytest.MonkeyPatch, background_suite_spawns: StubSuiteSpawns, failing_id_reruns: Any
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
        "test_measurement_id": "m-legacy-fail",
        "test_failing_ids": [FAILING_ID],
    }
    _append_jsonl(_ledger(repo), failed_row)
    temp_root = Path(tempfile.mkdtemp(prefix="holon-background-tests-"))
    checkout = temp_root / "checkout"
    _git(repo, "worktree", "add", "-q", "--detach", str(checkout), head)
    rerun_record = Path(_rerun_record_path(str(repo)))
    rerun_record.write_text(json.dumps({"commit": head, "checkout": str(checkout)}), encoding="utf-8")
    failing_id_reruns.passes = [True, True, True, True]

    result = _run_review(context)

    assert result.status != StageStatus.APPROVED
    assert not rerun_record.exists()
    assert not checkout.exists()
    assert background_suite_spawns.spawned() == []
    assert failing_id_reruns.calls == []
    assert foreground_calls == []


def test_head_move_before_resume_stops_left_behind_suite_and_clears_state(
    repo: Path, monkeypatch: pytest.MonkeyPatch, background_suite_spawns: StubSuiteSpawns
) -> None:
    old_head = _git(repo, "rev-parse", "HEAD")
    context = deferred_review_context(repo)
    temp_root = Path(tempfile.mkdtemp(prefix="holon-background-tests-"))
    checkout = temp_root / "checkout"
    _git(repo, "worktree", "add", "-q", "--detach", str(checkout), old_head)
    suite_record = Path(suite_record_path(str(repo)))
    suite_record.write_text(
        json.dumps({"commit": old_head, "checkout": str(checkout), "pid": 4242, "process_start_time": "start-4242"}),
        encoding="utf-8",
    )
    background_suite_spawns.start_times[4242] = "start-4242"
    _write_run_state(str(repo), old_head, "started")

    (repo / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", "src/app.py")
    _git(repo, "commit", "-q", "-m", "new code state")
    foreground_calls: list[str] = []
    monkeypatch.setattr(
        local_tests,
        "run_measurement",
        lambda wt, **_k: foreground_calls.append(_git(Path(wt), "rev-parse", "HEAD")) or SUITE_PASSED,
    )

    result = _run_review(context, pr_head=old_head)

    assert result.status == StageStatus.APPROVED
    assert "kill 4242" in background_suite_spawns.events
    assert not suite_record.exists()
    assert not checkout.exists()
    assert not Path(_run_state_path(str(repo))).exists()
    assert len(foreground_calls) == 1 and foreground_calls[0] != old_head


@pytest.mark.parametrize(
    ("exit_code", "run_error"),
    [
        (2, None),
        (3, None),
        (-9, None),
        (TIMEOUT_EXIT_CODE, "the test task timed out"),
    ],
    ids=["exit-2", "exit-3", "killed-minus-9", "timeout-124"],
)
def test_non_passing_suite_end_is_recorded_and_passing_resume_stays_blocked(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    background_suite_spawns: StubSuiteSpawns,
    exit_code: int,
    run_error: str | None,
) -> None:
    foreground_calls = _bind_no_foreground(monkeypatch)
    background_suite_spawns.outcome = TestMeasurement(
        None if run_error else 0.9,
        None if run_error else 9,
        None if run_error else 1,
        None if run_error else 0,
        exit_code,
        run_error,
        f"FAILED {FAILING_ID}\n1 failed, 9 passed",
        seconds=10.0,
    )
    first = deferred_review_context(repo)

    first_result = _run_review(first)
    assert first_result.status != StageStatus.APPROVED
    bg_rows = [r for r in read_merged_rows(str(_ledger(repo))) if r.get("test_measurement") == "background"]
    assert len(bg_rows) == 1
    assert bg_rows[0]["test_exit_code"] == exit_code

    background_suite_spawns.outcome = SUITE_PASSED
    resumed = _resumed(first)
    resumed_result = _run_review(resumed)

    assert resumed_result.status != StageStatus.APPROVED
    assert len(background_suite_spawns.spawned()) == 1
    assert foreground_calls == []


def test_maxfail_incomplete_run_is_recorded_and_passing_resume_stays_blocked(
    repo: Path, monkeypatch: pytest.MonkeyPatch, failing_id_reruns: Any
) -> None:
    foreground_calls = _bind_no_foreground(monkeypatch)
    session_calls = 0

    def maxfail_then_pass(
        argv: list[str], _cwd: str, _timeout: float, env: Mapping[str, str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        nonlocal session_calls
        session_calls += 1
        target = _shim_record_target(env)
        assert target is not None
        record_path, nonce = target
        payload = {
            "schema": "holon-background-run-record-v1",
            "nonce": nonce,
            "collected": list(TWELVE_TESTS),
            "outcomes": dict.fromkeys(TWO_FAILURES, "failed"),
            "session_status": 1,
            "tampered": False,
        }
        Path(record_path).write_text(json.dumps(payload), encoding="utf-8")
        output = "\n".join(f"FAILED {tid}" for tid in TWO_FAILURES) + "\nstopping after 2 failures\n2 failed in 0.2s"
        return subprocess.CompletedProcess(argv, 1, output, "")

    _bind_pipeline(monkeypatch, maxfail_then_pass)
    first = deferred_review_context(repo)

    first_result = _run_review(first)
    assert first_result.status != StageStatus.APPROVED
    bg_rows = [r for r in read_merged_rows(str(_ledger(repo))) if r.get("test_measurement") == "background"]
    assert len(bg_rows) == 1
    assert bg_rows[0].get("test_run_error")

    resumed = _resumed(first)
    resumed_result = _run_review(resumed)

    assert resumed_result.status != StageStatus.APPROVED
    assert session_calls == 1
    assert failing_id_reruns.calls == []
    assert foreground_calls == []


@pytest.mark.parametrize(
    "case",
    [
        (SUITE_PASSED, []),
        (TestMeasurement(0.9, 9, 1, 0, 1, None, f"FAILED {FAILING_ID}\n1 failed, 9 passed", seconds=5.0), [True] * 4),
        (TestMeasurement(0.9, 9, 1, 0, 1, None, f"FAILED {FAILING_ID}\n1 failed, 9 passed", seconds=5.0), [False] * 4),
        (TestMeasurement(None, None, None, None, TIMEOUT_EXIT_CODE, "timed out", "", seconds=5.0), []),
    ],
    ids=["passing", "flaky-pass", "failed-rerun", "timed-out"],
)
def test_every_background_ledger_row_passes_schema_validation(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    background_suite_spawns: StubSuiteSpawns,
    failing_id_reruns: Any,
    case: tuple[TestMeasurement, list[bool]],
) -> None:
    suite_outcome, rerun_passes = case
    _bind_no_foreground(monkeypatch)
    background_suite_spawns.outcome = suite_outcome
    failing_id_reruns.passes = list(rerun_passes)
    head = _git(repo, "rev-parse", "HEAD")
    _append_jsonl(
        _ledger(repo),
        {
            **deferred_stage_3_row(head),
            "plan_branch": "I-1-x/P-2-a-b/_",
            "agent": "antigravity-agent",
            "model": "gemini-4-neon",
        },
    )
    context = background_review_context(repo)

    _run_review(context)

    rows = read_merged_rows(str(_ledger(repo)))
    action_rows = [row for row in rows if row.get("entry_type") == "action"]
    summary_rows = [row for row in rows if row.get("entry_type", "summary") == "summary"]
    assert any(row.get("action") == "background_suite_started" for row in action_rows)
    assert any(row.get("test_measurement") == "background" for row in summary_rows)
    for row in action_rows:
        ActionRecord.from_dict(row).validate()
    for row in summary_rows:
        SummaryRecord.from_dict(row)
