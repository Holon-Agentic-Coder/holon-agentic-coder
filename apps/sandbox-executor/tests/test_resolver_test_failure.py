import argparse
import logging
import subprocess
from collections.abc import Iterator
from functools import partial
from pathlib import Path

import pytest
from sandbox_executor.entrypoint import (
    resolver_doc_only,
    resolver_test_failure,
    review_loop,
    review_loop_resolver,
    review_loop_verify,
    test_failure_classify,
)
from sandbox_executor.entrypoint.failure_records import (
    RECORD_RERUN_COMMAND,
    RunRecords,
    TestFailureRecord,
    expected_record_key,
)
from sandbox_executor.entrypoint.targeted_test_mode import ReviewTestRun
from sandbox_executor.entrypoint.test_failure_classify import RERUN_COMMAND, RerunResult
from sandbox_executor.entrypoint.test_failure_loop import LoopPorts, TestFailureLoop
from sandbox_executor.entrypoint.test_failure_record import STAGE_4, TestFailureEvidence
from sandbox_executor.entrypoint.test_run_entries import RESOLVER_PRE_PUSH_RUNS, drained
from sandbox_executor.resolver_result import TEST_RUNS_KEY

from tests.process_helpers import checked_git


@pytest.fixture(autouse=True)
def _no_leaked_pre_push_runs() -> Iterator[None]:
    RESOLVER_PRE_PUSH_RUNS.clear()
    yield
    RESOLVER_PRE_PUSH_RUNS.clear()


ALPHA = "tests/test_a.py::test_alpha"
FAILING_OUTPUT = f"E       assert 1 == 2\nFAILED {ALPHA} - assert 1 == 2\n1 failed, 2 passed in 0.1s"


def _fake_run(args, cwd=None, env=None, check=True):
    if args[0] == "uv" and args[-1] == "test":
        return subprocess.CompletedProcess(args, 1, stdout=FAILING_OUTPUT, stderr="")
    return subprocess.CompletedProcess(args, 0, stdout="", stderr="")


def _install_loop(monkeypatch, recorded: list[TestFailureEvidence]) -> None:
    def record(evidence: TestFailureEvidence) -> dict:
        recorded.append(evidence)
        return {"action_id": f"ACT-{len(recorded)}"}

    def loop(_repo_dir: str) -> TestFailureLoop:
        return TestFailureLoop(
            LoopPorts(
                run_selection=lambda: (_ for _ in ()).throw(AssertionError("no full re-run expected")),
                rerun_ids=lambda ids, env: RerunResult(passed=False, failing_ids=(ALPHA,), exit_code=1),
                base_rerun=lambda ids: RerunResult(passed=True),
                record=record,
                stage=STAGE_4,
            )
        )

    monkeypatch.setattr(resolver_test_failure, "resolver_failure_loop", loop)


def test_failing_pre_push_tests_are_recorded_and_classified(tmp_path: Path, monkeypatch) -> None:
    recorded: list[TestFailureEvidence] = []
    _install_loop(monkeypatch, recorded)

    monkeypatch.setattr(review_loop, "run_cmd", _fake_run)
    lint_ok, tests_ok, message = review_loop._verify_before_push(str(tmp_path))

    assert lint_ok and not tests_ok and message is not None
    assert message.startswith("Resolver pre-push test failed (exit code 1)")
    assert "Test failure classification: introduced; ledger rows: ACT-1." in message
    assert recorded and recorded[0].stage == STAGE_4 and recorded[0].failing_ids == (ALPHA,)


def test_a_broken_diagnosis_keeps_the_verification_error(tmp_path: Path, monkeypatch) -> None:
    def broken(_repo_dir: str) -> TestFailureLoop:
        raise RuntimeError("boom")

    monkeypatch.setattr(resolver_test_failure, "resolver_failure_loop", broken)

    monkeypatch.setattr(review_loop, "run_cmd", _fake_run)
    _, tests_ok, message = review_loop._verify_before_push(str(tmp_path))

    assert not tests_ok and message is not None
    assert "Test failure classification" not in message


def test_the_default_loop_records_stage_4_rows_without_a_fix_turn(tmp_path: Path) -> None:
    loop = resolver_test_failure._default_resolver_failure_loop(str(tmp_path))

    assert loop.ports.stage == STAGE_4
    assert loop.ports.fix_turn is None
    assert loop.ports.record.args[0] == str(tmp_path / "holon-knowledge" / "ledger" / "executions.jsonl")


def test_diagnose_resolver_failure_still_returns_the_classification_note(tmp_path: Path, monkeypatch) -> None:
    _install_loop(monkeypatch, [])

    note = resolver_test_failure.diagnose_resolver_failure(
        str(tmp_path), subprocess.CompletedProcess(["uv"], 1, stdout=FAILING_OUTPUT, stderr="")
    )

    assert note == "Test failure classification: introduced; ledger rows: ACT-1."


def test_the_serial_rerun_keeps_the_quiet_command_and_the_loop_reruns_with_the_record_command(
    tmp_path: Path, monkeypatch
) -> None:
    (tmp_path / "uv.lock").write_text("")
    launches: list[tuple[list[str], str, dict]] = []

    def session(argv, cwd, _timeout, env):
        launches.append((argv, cwd, dict(env)))
        return subprocess.CompletedProcess(argv, 0, stdout="1 passed in 0.1s", stderr="")

    recorded_rerun = partial(test_failure_classify.run_failing_ids, session=session)
    monkeypatch.setattr(resolver_test_failure, "run_failing_ids", recorded_rerun)

    result = resolver_test_failure._default_resolver_serial_rerun(str(tmp_path), (ALPHA,))

    [(argv, cwd, env)] = launches
    assert argv == [*RERUN_COMMAND, ALPHA]
    assert "-n" not in argv
    assert cwd == str(tmp_path)
    assert env["UV_FROZEN"] == "1"
    assert result.passed and result.ran and result.records is None

    compared = resolver_test_failure._default_resolver_failure_loop(str(tmp_path)).ports.rerun_ids((ALPHA,), {})
    *record_command, record_flag, record_id = launches[-1][0]
    assert record_command == list(RECORD_RERUN_COMMAND)
    assert record_flag.startswith("--junitxml=") and record_id == ALPHA
    assert compared.records is not None and not compared.records.readable


CRASH_OUTPUT = f"{FAILING_OUTPUT}\n[gw0] node down: worker 'gw0' crashed while running '{ALPHA}'"


CRASH_RUN = subprocess.CompletedProcess(["uv"], 1, stdout=CRASH_OUTPUT, stderr="")
FAILING_RUN = subprocess.CompletedProcess(["uv"], 1, stdout=FAILING_OUTPUT, stderr="")


def test_a_crash_only_serial_rerun_is_reported_as_its_own_entry(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        resolver_test_failure, "resolver_serial_rerun", lambda _repo, _ids: RerunResult(passed=True, seconds=4.0)
    )

    verdict = resolver_test_failure.resolver_test_verdict(str(tmp_path), CRASH_RUN)

    assert verdict.cleared
    assert verdict.test_runs == (
        {
            "source": "serial_rerun",
            "test_mode": "targeted",
            "test_seconds": 4.0,
            "cleared_failures": ["tests/test_a.py::test_alpha"],
        },
    )


@pytest.mark.parametrize(
    "session_end",
    [
        "2 failed, 1 passed in 0.1s",
        "1 failed, 1 error in 0.1s",
        "!!!!!!!! _pytest.outcomes.Exit: stop !!!!!!!!\n1 failed, 2 passed in 0.1s",
        "",
    ],
    ids=["unnamed_failure", "unnamed_error", "pytest_exit", "missing_footer"],
)
def test_a_worker_crash_in_an_unexplained_session_starts_no_rerun_and_adds_no_run_entry(
    tmp_path: Path, monkeypatch, session_end: str
) -> None:
    monkeypatch.setattr(
        resolver_test_failure,
        "resolver_serial_rerun",
        lambda _repo, _ids: (_ for _ in ()).throw(AssertionError("no serial re-run expected")),
    )
    crash = f"FAILED {ALPHA} - assert 1 == 2\n[gw0] node down: worker 'gw0' crashed while running '{ALPHA}'"
    run = subprocess.CompletedProcess(["uv"], 1, stdout=f"{crash}\n{session_end}", stderr="")

    verdict = resolver_test_failure.resolver_test_verdict(str(tmp_path), run)

    assert not verdict.cleared
    assert "initial test session did not end with explained test failures" in verdict.note
    assert verdict.test_runs == ({"refused_failures": [ALPHA]},)


def _install_flaky_then_failing_loop(monkeypatch) -> None:
    passed_then_failed = [RerunResult(passed=True, seconds=1.5), RerunResult(passed=False, seconds=2.5)]

    def loop(_repo_dir: str) -> TestFailureLoop:
        return TestFailureLoop(
            LoopPorts(
                run_selection=lambda: (_ for _ in ()).throw(AssertionError("no selection re-run expected")),
                rerun_ids=lambda ids, env: passed_then_failed.pop(0),
                base_rerun=lambda ids: RerunResult(passed=True),
                record=lambda _evidence: None,
                stage=STAGE_4,
            )
        )

    monkeypatch.setattr(resolver_test_failure, "resolver_failure_loop", loop)


def test_a_flaky_serial_fallback_clear_names_the_failure_as_cleared_and_never_as_refused(
    tmp_path: Path, monkeypatch
) -> None:
    _install_flaky_then_failing_loop(monkeypatch)
    monkeypatch.setattr(
        resolver_test_failure, "resolver_serial_rerun", lambda _repo, _ids: RerunResult(passed=True, seconds=2.0)
    )

    verdict = resolver_test_failure.resolver_test_verdict(str(tmp_path), FAILING_RUN)

    assert verdict.cleared
    assert [(entry["source"], entry.get("cleared_failures")) for entry in verdict.test_runs] == [
        ("rerun_same_env", None),
        ("flaky_rerun", None),
        ("serial_rerun", [ALPHA]),
    ]
    assert all("refused_failures" not in entry for entry in verdict.test_runs)


def test_diagnosis_reruns_block_flaky_when_selection_does_not_pass(tmp_path: Path, monkeypatch) -> None:
    _install_flaky_then_failing_loop(monkeypatch)
    monkeypatch.setattr(
        resolver_test_failure,
        "resolver_serial_rerun",
        lambda _repo, _ids: (_ for _ in ()).throw(AssertionError("no serial fallback expected")),
    )

    parallel_run = subprocess.CompletedProcess(["uv"], 1, stdout=f"[gw0] {FAILING_OUTPUT}", stderr="")
    verdict = resolver_test_failure.resolver_test_verdict(str(tmp_path), parallel_run)

    assert not verdict.cleared
    assert [(entry["source"], entry["test_seconds"]) for entry in verdict.test_runs] == [
        ("rerun_same_env", 1.5),
        ("flaky_rerun", 2.5),
    ]
    assert verdict.test_runs[-1]["refused_failures"] == [ALPHA]
    assert verdict == resolver_test_failure.ResolverTestVerdict(verdict.cleared, verdict.note)


def test_the_resolver_payload_carries_the_collected_reruns_once(tmp_path: Path) -> None:
    args = argparse.Namespace(target="pr", iteration=1)
    result = review_loop_resolver._ResolverRunOutcome(
        (), "sha", True, True, None, "", test_fields={"test_mode": "full", "test_seconds": 10.0}
    )
    entry = {"source": "serial_rerun", "test_mode": "targeted", "test_seconds": 4.0}
    RESOLVER_PRE_PUSH_RUNS.append(entry)

    first = review_loop_resolver._build_resolver_outcome(args, "branch", str(tmp_path), [], result)
    second = review_loop_resolver._build_resolver_outcome(args, "branch", str(tmp_path), [], result)

    assert (first["test_seconds"], first[TEST_RUNS_KEY]) == (10.0, [entry])
    assert TEST_RUNS_KEY not in second


def test_the_primary_pre_push_seconds_leave_the_reruns_out(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        resolver_test_failure, "resolver_serial_rerun", lambda _repo, _ids: RerunResult(passed=True, seconds=40.0)
    )
    monkeypatch.setattr(review_loop, "run_cmd", lambda args, **_kw: CRASH_RUN)
    tests = ReviewTestRun()

    verify_tests = partial(review_loop_verify._run_pre_push_tests, str(tmp_path), 1, review_loop.run_cmd)
    verify_tests(review_loop_verify._PrePushTests(("uv", "run", "task", "test"), {}), tests)

    assert tests.seconds is not None and tests.seconds < 40.0
    assert [entry["test_seconds"] for entry in drained(RESOLVER_PRE_PUSH_RUNS)] == [40.0]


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


def _doc_only_callbacks(repo: Path, output: str) -> review_loop_verify.VerifyCallbacks:
    real = review_loop.run_cmd

    def run_cmd(args, cwd=None, env=None, check=True):
        if args[:4] == ["uv", "run", "pytest", "-q"]:
            return subprocess.CompletedProcess(args, 1, stdout=output, stderr="")
        return real(args, cwd=cwd, env=env, check=check)

    return review_loop_verify.VerifyCallbacks(run_cmd, lambda *_a, **_k: None, lambda *_a, **_k: None)


def _install_doc_scan_loop(monkeypatch, same_env: RerunResult, base: RerunResult) -> None:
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
    rec = TestFailureRecord(*expected_record_key(SCAN_TEST_ID), "failed", "call", message, text or message, "", "")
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

    result = review_loop_verify._verify_tests(str(repo), 1, callbacks=_doc_only_callbacks(repo, same.output))

    assert result == (True, True, None)
    assert "Resolver pre-push test failure cleared:" in caplog.text
    assert SCAN_TEST_ID in caplog.text


def test_doc_only_scan_introduced_or_differing_failure_blocks(tmp_path: Path, monkeypatch) -> None:
    intro_repo = _doc_only_repo(tmp_path / "introduced")
    intro_same = _scan_rerun(f"AssertionError: bad {intro_repo}/notes.md", str(intro_repo))
    _install_doc_scan_loop(monkeypatch, intro_same, RerunResult(passed=True))
    lint_ok, tests_ok, message = review_loop_verify._verify_tests(
        str(intro_repo), 1, callbacks=_doc_only_callbacks(intro_repo, intro_same.output)
    )
    assert lint_ok is True and tests_ok is False and message is not None
    assert "Test failure classification: introduced" in message

    diff_repo = _doc_only_repo(tmp_path / "differing")
    diff_same = _scan_rerun(f"AssertionError: bad {diff_repo}/notes.md", str(diff_repo))
    other_base = _scan_rerun("AssertionError: bad /tmp/holon-test-base-xyz/other.md", "/tmp/holon-test-base-xyz")
    _install_doc_scan_loop(monkeypatch, diff_same, other_base)
    lint_ok, tests_ok, diff_message = review_loop_verify._verify_tests(
        str(diff_repo), 1, callbacks=_doc_only_callbacks(diff_repo, diff_same.output)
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
        str(repo), 1, callbacks=_doc_only_callbacks(repo, same.output)
    )

    assert lint_ok is True and tests_ok is False and message is not None
    assert "failure records differ from the base" in message
