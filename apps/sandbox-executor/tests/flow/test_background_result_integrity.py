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
from sandbox_executor.entrypoint.test_failure_classify import RerunResult, run_failing_ids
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
from sandbox_executor.ledger import read_merged_rows

from tests.flow.github.fake_github import FakeGitHub, checks_for, merge_view
from tests.flow.helpers import (
    DEFERRED_EXECUTION_BRANCH,
    SUITE_PASSED,
    _git,
    _verified_diff,
    background_review_context,
    bind_id_reruns,
    deferred_review_context,
)

GIT_OK = SimpleNamespace(returncode=0, stdout="", stderr="")
REAL_REVIEW_LOOP = review_loop.run_review_loop
TEN_TESTS = tuple(f"tests/test_suite.py::test_{idx:02d}" for idx in range(10))
FAILING_ID = TEN_TESTS[0]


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
    return measure_from_result(runner(["uv", "run", "task", "test"], checkout, 60.0))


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
    "tamper_mode",
    ["pre-existing-tampered-record", "wrong-nonce", "altered-record-contradicting-exit-code"],
)
def test_measured_test_writing_to_result_file_never_approves(
    repo: Path, monkeypatch: pytest.MonkeyPatch, tamper_mode: str
) -> None:
    def tampered_session(
        argv: list[str], _cwd: str, _timeout: float, env: Mapping[str, str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        target = _shim_record_target(env)
        assert target is not None
        record_path, nonce = target
        payload = {
            "schema": "holon-background-run-record-v1",
            "nonce": "wrong-nonce" if tamper_mode == "wrong-nonce" else nonce,
            "collected": list(TEN_TESTS),
            "outcomes": dict.fromkeys(TEN_TESTS, "passed"),
            "session_status": 0,
            "tampered": tamper_mode == "pre-existing-tampered-record",
        }
        Path(record_path).write_text(json.dumps(payload), encoding="utf-8")
        returncode = 1 if tamper_mode == "altered-record-contradicting-exit-code" else 0
        return subprocess.CompletedProcess(argv, returncode, "10 passed in 0.10s", "")

    _bind_real_suite_pipeline(monkeypatch, tampered_session)
    context = deferred_review_context(repo)

    result = _run_review(context)

    assert result.status != StageStatus.APPROVED


def test_real_child_pytest_test_writing_to_record_file_is_flagged_as_tampered(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    rec_dir = root / "rec"
    rec_dir.mkdir()
    base_env = {k: v for k, v in frozen_env(cwd=str(root)).items() if not k.startswith(("PYTEST_", "COV_CORE_"))}
    overlaid, record_path, nonce = _prepare_run_record(str(rec_dir), base_env)
    test_file = root / "test_tamper.py"
    test_file.write_text(
        "from pathlib import Path\n"
        f"def test_forges_record():\n    Path({record_path!r}).write_text('{{}}', encoding='utf-8')\n",
        encoding="utf-8",
    )

    proc = run_in_process_group([sys.executable, "-m", "pytest", "-q", str(test_file)], str(root), 30.0, overlaid)
    record = _read_run_record(record_path, nonce)
    measured = measure_from_result(proc)

    assert record is not None and record.tampered is True
    assert _record_incomplete_reason(measured, record, ()) == "the background runner record was tampered with"


def test_real_child_pytest_spawning_nested_pytest_does_not_tamper_outer_record(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    rec_dir = root / "rec_nested"
    rec_dir.mkdir()
    base_env = {k: v for k, v in frozen_env(cwd=str(root)).items() if not k.startswith(("PYTEST_", "COV_CORE_"))}
    overlaid, record_path, nonce = _prepare_run_record(str(rec_dir), base_env)
    inner_file = root / "inner_case.py"
    inner_file.write_text("def test_inner():\n    assert True\n", encoding="utf-8")
    outer_file = root / "test_outer.py"
    outer_file.write_text(
        "import subprocess, sys\n"
        "def test_spawns_nested_pytest():\n"
        f"    proc = subprocess.run([sys.executable, '-m', 'pytest', '-q', {str(inner_file)!r}], check=False)\n"
        "    assert proc.returncode == 0\n",
        encoding="utf-8",
    )

    proc = run_in_process_group([sys.executable, "-m", "pytest", "-q", str(outer_file)], str(root), 30.0, overlaid)
    record = _read_run_record(record_path, nonce)
    measured = measure_from_result(proc)

    assert proc.returncode == 0
    assert record is not None
    assert record.tampered is False
    assert len(record.collected) == 1
    assert record.collected[0].endswith("::test_spawns_nested_pytest")
    assert _record_incomplete_reason(measured, record, ()) is None


def test_measured_test_printing_fake_passing_summary_never_approves(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def forged_summary_session(
        argv: list[str], _cwd: str, _timeout: float, env: Mapping[str, str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        target = _shim_record_target(env)
        assert target is not None
        record_path, nonce = target
        outcomes = {tid: ("failed" if tid == FAILING_ID else "passed") for tid in TEN_TESTS}
        payload = {
            "schema": "holon-background-run-record-v1",
            "nonce": nonce,
            "collected": list(TEN_TESTS),
            "outcomes": outcomes,
            "session_status": 1,
            "tampered": False,
        }
        Path(record_path).write_text(json.dumps(payload), encoding="utf-8")
        output = f"FAILED {FAILING_ID}\n1 failed, 9 passed in 0.50s\n10 passed in 0.01s"
        return subprocess.CompletedProcess(argv, 1, output, "")

    _bind_real_suite_pipeline(monkeypatch, forged_summary_session)
    context = deferred_review_context(repo)

    result = _run_review(context)

    assert result.status != StageStatus.APPROVED


@pytest.mark.parametrize("addopts_attack", ["drop-record-plugin", "inject-maxfail", "alter-junitxml-on-rerun"])
def test_pytest_addopts_tampering_never_approves(
    repo: Path, monkeypatch: pytest.MonkeyPatch, addopts_attack: str
) -> None:
    def session_under_attack(
        argv: list[str], _cwd: str, _timeout: float, env: Mapping[str, str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        target = _shim_record_target(env)
        assert target is not None
        record_path, nonce = target
        if addopts_attack == "drop-record-plugin":
            return subprocess.CompletedProcess(argv, 0, "10 passed in 0.10s", "")
        if addopts_attack == "inject-maxfail":
            payload = {
                "schema": "holon-background-run-record-v1",
                "nonce": nonce,
                "collected": list(TEN_TESTS),
                "outcomes": {FAILING_ID: "failed"},
                "session_status": 1,
                "tampered": False,
            }
            Path(record_path).write_text(json.dumps(payload), encoding="utf-8")
            return subprocess.CompletedProcess(argv, 1, f"FAILED {FAILING_ID}\n1 failed in 0.10s", "")
        outcomes = {tid: ("failed" if tid == FAILING_ID else "passed") for tid in TEN_TESTS}
        payload = {
            "schema": "holon-background-run-record-v1",
            "nonce": nonce,
            "collected": list(TEN_TESTS),
            "outcomes": outcomes,
            "session_status": 1,
            "tampered": False,
        }
        Path(record_path).write_text(json.dumps(payload), encoding="utf-8")
        return subprocess.CompletedProcess(argv, 1, f"FAILED {FAILING_ID}\n1 failed, 9 passed in 0.50s", "")

    # why: models a test or environment redirecting --junitxml= away from the expected record path.
    _bind_real_suite_pipeline(monkeypatch, session_under_attack)
    bind_id_reruns(
        monkeypatch,
        lambda ids, env, cwd: run_failing_ids(
            ids,
            env,
            cwd,
            session=lambda argv, _cwd, _timeout, _env: subprocess.CompletedProcess(argv, 0, "1 passed in 0.01s", ""),
        ),
        lambda _ws, _ref: lambda _ids: RerunResult(passed=False, ran=False),
    )
    context = deferred_review_context(repo)

    result = _run_review(context)

    assert result.status != StageStatus.APPROVED


def test_switch_off_writes_no_background_record_or_rerun_rows(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    foreground_calls: list[str] = []

    def foreground_measure(repo_dir: str, **_targeted: Any) -> TestMeasurement:
        foreground_calls.append(repo_dir)
        return SUITE_PASSED

    monkeypatch.setattr(local_tests, "run_measurement", foreground_measure)
    monkeypatch.setattr(local_tests, "run_git", run_git)
    monkeypatch.setattr(
        local_tests, "background_suite", lambda: (_ for _ in ()).throw(AssertionError("background suite started"))
    )
    context = background_review_context(repo, background_test_measurement=False)

    result = _run_review(context)

    ledger = repo / "holon-knowledge" / "ledger" / "executions.jsonl"
    rows = read_merged_rows(str(ledger)) if ledger.exists() else []
    assert result.status == StageStatus.APPROVED
    assert not any(row.get("category") == "background_rerun" for row in rows)
    assert not any(str(row.get("action") or "").startswith("background_") for row in rows)
    assert not any(row.get("test_measurement") == "background" for row in rows)
    assert foreground_calls == []
