from __future__ import annotations

import ast
import functools
import json
import os
import shlex
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint.test_failure_record import recorded_failures
from sandbox_executor.entrypoint.test_measurement import TestMeasurement, measure_from_result, run_in_process_group
from sandbox_executor.entrypoint.uv_lock import frozen_env
from sandbox_executor.flow import FlowContext, StageResult, StageStatus, run_review_stage
from sandbox_executor.flow.review import local_tests
from sandbox_executor.flow.review import loop as review_loop
from sandbox_executor.flow.review.background_run_record import _prepare_run_record, _read_run_record
from sandbox_executor.flow.review.background_suite_run import _measure_background_suite, _SuiteRunHooks
from sandbox_executor.flow.review.background_test_measurement import BackgroundSuite
from sandbox_executor.flow.review.background_verdict import _record_incomplete_reason
from sandbox_executor.git import run_git

from tests.flow.github.fake_github import FakeGitHub, checks_for, merge_view
from tests.flow.helpers import DEFERRED_EXECUTION_BRANCH, _git, _verified_diff, deferred_review_context

GIT_OK = SimpleNamespace(returncode=0, stdout="", stderr="")
REAL_REVIEW_LOOP = review_loop.run_review_loop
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


def _write_record(path: str, nonce: str, collected: tuple[str, ...], outcomes: dict[str, str], status: int) -> None:
    payload = {
        "schema": "holon-background-run-record-v1",
        "nonce": nonce,
        "collected": list(collected),
        "outcomes": outcomes,
        "session_status": status,
        "tampered": False,
    }
    Path(path).write_text(json.dumps(payload), encoding="utf-8")


class _StubRunner:
    def __init__(self, session: Any) -> None:
        self._session = session
        self.last_output = ""

    def __call__(self, argv: list[str], cwd: str, timeout: float) -> subprocess.CompletedProcess[str]:
        result = self._session(argv, cwd, timeout, {"PYTEST_ADDOPTS": "-rfE"})
        self.last_output = "\n".join(part for part in (result.stdout, result.stderr) if part)
        return result


def _stub_run_task(checkout: str, *, runner: Any, cancelled: Any) -> TestMeasurement:
    del cancelled
    completed = runner(["uv", "run", "task", "test"], checkout, 60.0)
    return measure_from_result(completed)


def _bind_real_suite_pipeline(
    monkeypatch: pytest.MonkeyPatch, session_fn: Callable[..., subprocess.CompletedProcess[str]]
) -> None:
    hooks = _SuiteRunHooks(_stub_run_task, recorded_failures, TestMeasurement)
    measure = functools.partial(_measure_background_suite, hooks=hooks)
    suite = BackgroundSuite(measure, _StubRunner, TestMeasurement, 60.0, session_fn, recorded_failures)
    monkeypatch.setattr(local_tests, "background_suite", lambda: suite)
    monkeypatch.setattr(local_tests, "run_git", run_git)
    monkeypatch.setattr(
        local_tests, "run_measurement", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("foreground"))
    )


def _run_review(context: FlowContext) -> StageResult:
    def review_pass(*, context: FlowContext, **_kwargs: Any) -> dict[str, Any]:
        context.review_iterations_done += 1
        repo = Path(context.target_worktree)
        checks = checks_for({"source": "github_cli", "all_passed": True})
        head = _git(repo, "rev-parse", "HEAD")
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


@pytest.mark.parametrize(
    ("reason_id", "stdout_tail"),
    [
        ("xdist-worker-restart-limit", "maximum crashed workers reached: 4\n2 failed in 0.50s"),
        ("maxfail-early-stop", "stopping after 2 failures\n2 failed in 0.20s"),
    ],
)
def test_incomplete_run_blocks_approval_and_cannot_be_approved_by_reruns(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    failing_id_reruns: Any,
    reason_id: str,
    stdout_tail: str,
) -> None:
    del reason_id
    failing_id_reruns.passes = [True, True, True]

    def incomplete_session(
        argv: list[str], _cwd: str, _timeout: float, env: Mapping[str, str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        target = _shim_record_target(env)
        assert target is not None
        record_path, nonce = target
        _write_record(record_path, nonce, TWELVE_TESTS, dict.fromkeys(TWO_FAILURES, "failed"), 1)
        output = "\n".join(f"FAILED {tid}" for tid in TWO_FAILURES) + f"\n{stdout_tail}"
        return subprocess.CompletedProcess(argv, 1, output, "")

    _bind_real_suite_pipeline(monkeypatch, incomplete_session)
    context = deferred_review_context(repo)

    result = _run_review(context)

    assert result.status != StageStatus.APPROVED
    assert failing_id_reruns.calls == []


def test_missing_runner_record_blocks_approval(
    repo: Path, monkeypatch: pytest.MonkeyPatch, failing_id_reruns: Any
) -> None:
    _bind_real_suite_pipeline(
        monkeypatch,
        lambda argv, _cwd, _timeout, _env, **_kwargs: subprocess.CompletedProcess(argv, 0, "10 passed in 0.10s", ""),
    )
    context = deferred_review_context(repo)

    result = _run_review(context)

    assert result.status != StageStatus.APPROVED
    assert failing_id_reruns.calls == []


def test_background_suite_record_plugin_runs_under_overlaid_environment_and_catches_maxfail(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    tests_dir = root / "mini"
    tests_dir.mkdir()
    test_file = tests_dir / "test_three.py"
    test_file.write_text(
        "def test_ok():\n    assert True\n\n"
        "def test_fail_one():\n    assert False\n\n"
        "def test_fail_two():\n    assert False\n",
        encoding="utf-8",
    )
    base_env = {k: v for k, v in frozen_env(cwd=str(root)).items() if not k.startswith(("PYTEST_", "COV_CORE_"))}

    full_dir = root / "rec_full"
    full_dir.mkdir()
    env_full, path_full, nonce_full = _prepare_run_record(str(full_dir), base_env)
    proc_full = run_in_process_group(
        [sys.executable, "-m", "pytest", "-q", "-rfE", str(test_file)], str(root), 30.0, env_full
    )
    record_full = _read_run_record(path_full, nonce_full)
    measured_full = measure_from_result(proc_full)
    full_ids, _ = recorded_failures(f"{proc_full.stdout}\n{proc_full.stderr}")

    assert record_full is not None
    assert len(record_full.collected) == 3
    assert set(record_full.collected) == set(record_full.outcomes)
    assert _record_incomplete_reason(measured_full, record_full, tuple(full_ids)) is None

    cut_dir = root / "rec_cut"
    cut_dir.mkdir()
    env_cut, path_cut, nonce_cut = _prepare_run_record(str(cut_dir), base_env)
    proc_cut = run_in_process_group(
        [sys.executable, "-m", "pytest", "-q", "-rfE", "--maxfail=1", str(test_file)], str(root), 30.0, env_cut
    )
    record_cut = _read_run_record(path_cut, nonce_cut)
    measured_cut = measure_from_result(proc_cut)
    cut_ids, _ = recorded_failures(f"{proc_cut.stdout}\n{proc_cut.stderr}")

    assert record_cut is not None
    assert len(record_cut.collected) == 3
    assert len(record_cut.outcomes) < 3
    assert _record_incomplete_reason(measured_cut, record_cut, tuple(cut_ids)) == (
        "not every collected test has an outcome in the runner record"
    )


def test_background_suite_record_plugin_handles_filtered_serial_run(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    tests_dir = root / "filtered"
    tests_dir.mkdir()
    test_file = tests_dir / "test_select.py"
    test_file.write_text(
        "def test_selected():\n    assert True\n\ndef test_deselected():\n    assert False\n",
        encoding="utf-8",
    )
    base_env = {k: v for k, v in frozen_env(cwd=str(root)).items() if not k.startswith(("PYTEST_", "COV_CORE_"))}
    rec_dir = root / "rec_filtered"
    rec_dir.mkdir()
    env_filtered, path_filtered, nonce_filtered = _prepare_run_record(str(rec_dir), base_env)

    proc = run_in_process_group(
        [sys.executable, "-m", "pytest", "-q", "-k", "selected and not deselected", str(test_file)],
        str(root),
        30.0,
        env_filtered,
    )
    record = _read_run_record(path_filtered, nonce_filtered)
    measured = measure_from_result(proc)

    assert proc.returncode == 0
    assert record is not None
    assert len(record.collected) == 1
    assert record.collected[0].endswith("::test_selected")
    assert set(record.collected) == set(record.outcomes)
    assert _record_incomplete_reason(measured, record, ()) is None


def test_background_suite_record_plugin_handles_unexpectedly_passing_reasonless_xfail(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    tests_dir = root / "xfail_case"
    tests_dir.mkdir()
    test_file = tests_dir / "test_xfail.py"
    test_file.write_text(
        "import pytest\n\n"
        "def test_ok():\n    assert True\n\n"
        "@pytest.mark.xfail\n"
        "def test_xpass_no_reason():\n    assert True\n",
        encoding="utf-8",
    )
    base_env = {k: v for k, v in frozen_env(cwd=str(root)).items() if not k.startswith(("PYTEST_", "COV_CORE_"))}
    rec_dir = root / "rec_xfail"
    rec_dir.mkdir()
    env_xfail, path_xfail, nonce_xfail = _prepare_run_record(str(rec_dir), base_env)

    proc = run_in_process_group(
        [sys.executable, "-m", "pytest", "-q", "-rfE", str(test_file)], str(root), 30.0, env_xfail
    )
    record = _read_run_record(path_xfail, nonce_xfail)
    measured = measure_from_result(proc)

    assert proc.returncode == 0
    assert measured.rate == 1.0 and measured.passed == 1 and measured.failed == 0 and measured.errored == 0
    assert record is not None
    assert len(record.collected) == 2
    xpass_id = next(nodeid for nodeid in record.collected if nodeid.endswith("::test_xpass_no_reason"))
    ok_id = next(nodeid for nodeid in record.collected if nodeid.endswith("::test_ok"))
    assert record.outcomes == {ok_id: "passed", xpass_id: "xpassed"}
    assert _record_incomplete_reason(measured, record, ()) is None
