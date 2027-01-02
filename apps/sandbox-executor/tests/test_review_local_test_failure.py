from __future__ import annotations

import logging
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor.entrypoint import resolver_doc_only, resolver_test_failure, review_loop, review_loop_verify
from sandbox_executor.entrypoint.failure_records import (
    UNREADABLE_RECORDS,
    RunRecords,
    TestFailureRecord,
)
from sandbox_executor.entrypoint.test_failure_classify import (
    Diagnosis,
    FailureClass,
    RerunResult,
    pre_existing_untouched,
)
from sandbox_executor.entrypoint.test_failure_loop import LoopOutcome, LoopPorts, TestFailureLoop
from sandbox_executor.entrypoint.test_failure_record import STAGE_4
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow import parked_record_from_ci_status, run_review_loop
from sandbox_executor.flow.review import local_tests
from sandbox_executor.flow.review.head_test_evidence import head_pre_existing_ids
from sandbox_executor.review_target import DiffVerdict

from tests.flow.github.fake_github import FakeGitHub
from tests.process_helpers import checked_git
from tests.review_fakes import FakeEnsemble, install_fake_reviewers, objecting_reviewer
from tests.test_resolver_pre_existing import install_recorded_command
from tests.test_review_ci_wait import CLEAN_MERGE, EXEC_TARGET, PENDING, FakeTime, _context


def _stub_local_failure_env(monkeypatch, failing, outcome):
    monkeypatch.setattr(local_tests, "run_measurement", lambda *_, **__: failing)
    monkeypatch.setattr(
        local_tests, "_review_failure_loop", lambda *_, **__: SimpleNamespace(run=lambda *_, **__: outcome)
    )
    monkeypatch.setattr(shutil, "which", lambda *_, **__: None)
    monkeypatch.setattr("sandbox_executor.flow.review.loop_finalize._resolve_review_commit", lambda *_, **__: "moved")
    monkeypatch.setattr(
        "sandbox_executor.review_target.verify_review_diff",
        lambda *_, **__: (DiffVerdict.VERIFIED, "1 path"),
    )
    monkeypatch.setattr(local_tests, "run_git", lambda *_, **__: SimpleNamespace(returncode=0, stdout="moved\n"))


def test_a_diagnosed_local_failure_reaches_the_resolver_with_ids_and_excerpts(tmp_path, monkeypatch):
    failing = TestMeasurement(0.5, 5, 5, 0, 1, None, "")
    ids = ("tests/test_a.py::test_alpha",)
    outcome = LoopOutcome("exhausted", failing, "introduced", [], "", None, ids, {ids[0]: "E assert 1 == 2"}, "sig")
    _stub_local_failure_env(monkeypatch, failing, outcome)
    install_fake_reviewers(monkeypatch)
    fake = FakeTime()
    resolver_calls = []

    def fake_resolver(target, iteration, findings, action_ids, rejected_findings):
        resolver_calls.append(findings)
        return {"dispositions": [], "head_sha": target.head_sha, "pushed": False}

    run_review_loop(
        _context(tmp_path, {"head_sha": "stage3-head", "test_pass_rate": 1.0, "exit_code": 0}),
        target=EXEC_TARGET,
        max_iterations=1,
        ensemble_size=1,
        auto_pr=False,
        run_ensemble_fn=FakeEnsemble([objecting_reviewer(1)]),
        run_resolver_fn=fake_resolver,
        clock=fake.clock,
        sleep=fake.sleep,
        github=FakeGitHub(probes=[PENDING], merge=CLEAN_MERGE, head_sha="older-pr-head"),
    )

    ci_row = next(f for f in resolver_calls[0] if f.id == "FIND-CI-001")
    assert "(introduced): tests/test_a.py::test_alpha." in ci_row.summary
    assert "E assert 1 == 2" in ci_row.recommendation


def test_run_review_loop_surfaces_blocked_on_and_parked_record(tmp_path, monkeypatch):
    failing = TestMeasurement(0.5, 5, 5, 0, 1, None, "")
    ids = ("tests/test_a.py::test_alpha",)
    rows = [{"action_id": "ACT-0", "model_tier": "haiku-x"}, {"action_id": "ACT-1", "model_tier": "opus-x"}]
    outcome = LoopOutcome(
        "exhausted",
        failing,
        "introduced",
        rows,
        "ladder exhausted",
        "opus-x",
        ids,
        {ids[0]: "E assert 1 == 2"},
        "sig-exh",
        "none",
        None,
    )
    _stub_local_failure_env(monkeypatch, failing, outcome)
    install_fake_reviewers(monkeypatch)
    fake = FakeTime()
    ctx = _context(tmp_path, {"head_sha": "stage3-head", "test_pass_rate": 1.0, "exit_code": 0})
    ctx.checkpoint_path = str(tmp_path / "flow_checkpoint.json")

    res = run_review_loop(
        ctx,
        target=EXEC_TARGET,
        max_iterations=1,
        ensemble_size=1,
        auto_pr=False,
        run_ensemble_fn=FakeEnsemble([objecting_reviewer(1)]),
        run_resolver_fn=lambda target, **_: {"dispositions": [], "head_sha": target.head_sha, "pushed": False},
        clock=fake.clock,
        sleep=fake.sleep,
        github=FakeGitHub(probes=[PENDING], merge=CLEAN_MERGE, head_sha="older-pr-head"),
    )

    tf = res["ci_checks"]["test_failure"]
    assert tf["blocked_on"] == "none"
    assert tf["parked_record"]["checkpoint_path"] == ctx.checkpoint_path
    assert tf["parked_record"]["rows"] == rows
    normalized = parked_record_from_ci_status(res["ci_checks"])
    assert normalized is not None
    assert normalized["blocked_on"] == "none"
    assert normalized["signature"] == "sig-exh"
    assert normalized["checkpoint_path"] == ctx.checkpoint_path
    assert normalized["rows"] == rows


def _feature_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_a.py").write_text("def test_alpha(): assert False\n", encoding="utf-8")
    (repo / "app.py").write_text("X = 1\n", encoding="utf-8")
    checked_git(repo, "init", "-q", "-b", "main")
    checked_git(repo, "add", "--", "tests/test_a.py", "app.py")
    checked_git(repo, "commit", "-q", "-m", "base")
    checked_git(repo, "checkout", "-q", "-b", "feature")
    (repo / "app.py").write_text("X = 2\n", encoding="utf-8")
    checked_git(repo, "add", "--", "app.py")
    checked_git(repo, "commit", "-q", "-m", "change")
    return repo


def test_review_local_test_path_blocks_on_strict_failure_comparison(tmp_path: Path) -> None:
    repo = _feature_repo(tmp_path)
    test_id = "tests/test_a.py::test_alpha"
    same_rec = RunRecords(1, 1, 0, 0, (TestFailureRecord(test_id, "failed", "call", "expected 1, got 2", "", "", ""),))
    base_rec = RunRecords(1, 1, 0, 0, (TestFailureRecord(test_id, "failed", "call", "expected 1, got 3", "", "", ""),))
    diagnosis = Diagnosis(
        FailureClass.PRE_EXISTING,
        same_env=RerunResult(passed=False, failing_ids=(test_id,), exit_code=1, records=same_rec),
        base=RerunResult(passed=False, failing_ids=(test_id,), exit_code=1, records=base_rec),
    )
    outcome = LoopOutcome(
        "blocked",
        TestMeasurement(0.0, 0, 1, 0, 1, None, ""),
        FailureClass.PRE_EXISTING.value,
        failing_ids=(test_id,),
        diagnosis=diagnosis,
    )
    loop = SimpleNamespace(ports=SimpleNamespace(base_rerun=SimpleNamespace(target_ref="main")))

    assert head_pre_existing_ids(str(repo), loop, outcome, pre_existing_untouched) == ()


def test_review_local_test_path_blocks_unreadable_records_via_test_failure_loop(tmp_path: Path) -> None:
    repo = _feature_repo(tmp_path)
    test_id = "tests/test_a.py::test_alpha"
    same_rec = RunRecords(1, 1, 0, 0, (TestFailureRecord(test_id, "failed", "call", "boom", "boom", "", ""),))
    same_result = RerunResult(passed=False, failing_ids=(test_id,), exit_code=1, output="1 failed", records=same_rec)
    unreadable_base = RerunResult(passed=False, failing_ids=(test_id,), exit_code=1, output="1 failed", records=None)

    class _BaseRerun:
        target_ref = "main"

        def __call__(self, _ids: tuple[str, ...]) -> RerunResult:
            return unreadable_base

    ports = LoopPorts(
        run_selection=lambda: (TestMeasurement(0.0, 0, 1, 0, 1, None, ""), "1 failed"),
        rerun_ids=lambda _ids, _env: same_result,
        base_rerun=_BaseRerun(),
        record=lambda _evidence: None,
        stage="stage_4",
        environment=dict,
    )
    loop = TestFailureLoop(ports)
    outcome = loop.run(TestMeasurement(0.0, 0, 1, 0, 1, None, ""), f"FAILED {test_id} - boom\n1 failed in 0.1s")

    assert outcome.classification == FailureClass.PRE_EXISTING.value
    assert not pre_existing_untouched(str(repo), "main", outcome.classification, outcome.failing_ids, outcome.diagnosis)
    assert head_pre_existing_ids(str(repo), loop, outcome, pre_existing_untouched) == ()


def test_equal_printed_text_clears_a_run_without_records_and_never_a_record_run_that_is_unreadable(
    tmp_path: Path,
) -> None:
    repo = _feature_repo(tmp_path)
    test_id = "tests/test_a.py::test_alpha"
    output = f"___ test_alpha ___\nE   assert False\nFAILED {test_id} - assert False\n1 failed in 0.1s"

    def untouched(records: RunRecords | None) -> bool:
        rerun = RerunResult(passed=False, failing_ids=(test_id,), exit_code=1, output=output, records=records)
        diagnosis = Diagnosis(FailureClass.PRE_EXISTING, same_env=rerun, base=rerun, base_check="failed")
        return pre_existing_untouched(str(repo), "main", FailureClass.PRE_EXISTING.value, (test_id,), diagnosis)

    assert untouched(None)
    assert not untouched(UNREADABLE_RECORDS)


SCAN_FILE = resolver_doc_only._REPO_WIDE_SCAN_TESTS[0]
SCAN_TEST_ID = f"{SCAN_FILE}::test_scan_rule"


def _doc_only_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    scan_path = repo / SCAN_FILE
    scan_path.parent.mkdir(parents=True)
    scan_path.write_text("def test_scan_rule(): assert False\n")
    (repo / "notes.md").write_text("base\n")
    checked_git(repo, "init", "-q", "-b", "main")
    checked_git(repo, "config", "user.name", "Resolver Test")
    checked_git(repo, "config", "user.email", "resolver@example.com")
    checked_git(repo, "add", "--", SCAN_FILE, "notes.md")
    checked_git(repo, "commit", "-q", "-m", "base")
    checked_git(repo, "checkout", "-q", "-b", "feature")
    (repo / "notes.md").write_text("updated\n")
    return repo


def _scan_output(error_line: str) -> str:
    return f"___ test_scan_rule ___\nE   {error_line}\nFAILED {SCAN_TEST_ID} - {error_line}\n1 failed in 0.1s"


def _doc_only_callbacks(output: str, exit_code: int = 1) -> review_loop_verify.VerifyCallbacks:
    real = review_loop.run_cmd

    def run_cmd(args, cwd=None, env=None, check=True):
        if args[:4] == ["uv", "run", "pytest", "-q"]:
            return subprocess.CompletedProcess(args, exit_code, stdout=output, stderr="")
        return real(args, cwd=cwd, env=env, check=check)

    return review_loop_verify.VerifyCallbacks(run_cmd, lambda *_a, **_k: None, lambda *_a, **_k: None)


def _install_doc_scan_loop(monkeypatch, same_env: RerunResult, base: RerunResult) -> None:
    install_recorded_command(monkeypatch, same_env)

    def loop(_repo_dir: str, **_selection) -> TestFailureLoop:
        reruns = iter((same_env, same_env))
        return TestFailureLoop(
            LoopPorts(
                run_selection=lambda: (_ for _ in ()).throw(AssertionError("no selection re-run expected")),
                rerun_ids=lambda _ids, _env: next(reruns, same_env),
                base_rerun=lambda _ids: base,
                record=lambda _evidence: {"action_id": "ACT-SCAN"},
                stage=STAGE_4,
            )
        )

    monkeypatch.setattr(resolver_test_failure, "resolver_failure_loop", loop)


def _scan_rerun(message: str, root: str, text: str = "") -> RerunResult:
    rec = TestFailureRecord(SCAN_TEST_ID, "failed", "call", message, text or message, "", "")
    records = RunRecords(tests=1, failures=1, errors=0, skipped=0, records=(rec,))
    return RerunResult(
        passed=False,
        failing_ids=(SCAN_TEST_ID,),
        exit_code=1,
        output=_scan_output(message),
        cwd=root,
        records=records,
    )


def test_doc_only_scan_pre_existing_base_failure_clears_and_logs(tmp_path: Path, monkeypatch, caplog) -> None:
    caplog.set_level(logging.INFO, logger=review_loop_verify.logger.name)
    repo = _doc_only_repo(tmp_path)
    same = _scan_rerun(f"AssertionError: bad {repo}/notes.md", str(repo))
    base = _scan_rerun("AssertionError: bad /tmp/holon-test-base-xyz/notes.md", "/tmp/holon-test-base-xyz")
    _install_doc_scan_loop(monkeypatch, same, base)

    result = review_loop_verify._verify_tests(str(repo), 1, callbacks=_doc_only_callbacks(same.output))

    assert result == (True, True, None)
    assert "Resolver pre-push test failure cleared:" in caplog.text
    assert SCAN_TEST_ID in caplog.text


def test_doc_only_scan_introduced_or_differing_failure_blocks(tmp_path: Path, monkeypatch) -> None:
    intro_repo = _doc_only_repo(tmp_path / "introduced")
    intro_same = _scan_rerun(f"AssertionError: bad {intro_repo}/notes.md", str(intro_repo))
    _install_doc_scan_loop(monkeypatch, intro_same, RerunResult(passed=True))
    lint_ok, tests_ok, message = review_loop_verify._verify_tests(
        str(intro_repo), 1, callbacks=_doc_only_callbacks(intro_same.output)
    )
    assert lint_ok is True and tests_ok is False and message is not None
    assert "Test failure classification: introduced" in message

    diff_repo = _doc_only_repo(tmp_path / "differing")
    diff_same = _scan_rerun(f"AssertionError: bad {diff_repo}/notes.md", str(diff_repo))
    other_base = _scan_rerun("AssertionError: bad /tmp/holon-test-base-xyz/other.md", "/tmp/holon-test-base-xyz")
    _install_doc_scan_loop(monkeypatch, diff_same, other_base)
    lint_ok, tests_ok, diff_message = review_loop_verify._verify_tests(
        str(diff_repo), 1, callbacks=_doc_only_callbacks(diff_same.output)
    )
    assert lint_ok is True and tests_ok is False and diff_message is not None
    assert "Test failure classification: pre-existing" in diff_message
    assert "failure records differ from the base" in diff_message


def test_doc_only_scan_extra_violation_with_constant_first_line_blocks(tmp_path: Path, monkeypatch) -> None:
    repo = _doc_only_repo(tmp_path)
    base_text = "AssertionError: hygiene violations found\n  - docs/existing.md: broken link"
    same_text = "AssertionError: hygiene violations found\n  - docs/existing.md: broken link\n  - notes.md: broken link"
    same = _scan_rerun("AssertionError: hygiene violations found", str(repo), same_text)
    base = _scan_rerun("AssertionError: hygiene violations found", "/tmp/holon-test-base-xyz", base_text)
    _install_doc_scan_loop(monkeypatch, same, base)

    lint_ok, tests_ok, message = review_loop_verify._verify_tests(
        str(repo), 1, callbacks=_doc_only_callbacks(same.output)
    )

    assert lint_ok is True and tests_ok is False and message is not None
    assert "failure records differ from the base" in message


@pytest.mark.parametrize("ending", ["no tests ran in 0.01s", "!!!!! _pytest.outcomes.Exit: stop !!!!!"])
def test_doc_only_scan_that_ends_with_the_no_tests_code_blocks(tmp_path: Path, ending: str) -> None:
    repo = _doc_only_repo(tmp_path)

    lint_ok, tests_ok, message = review_loop_verify._verify_tests(
        str(repo), 1, callbacks=_doc_only_callbacks(ending, exit_code=5)
    )

    assert lint_ok is True and tests_ok is False and message is not None
    assert "did not end with explained test failures" in message
