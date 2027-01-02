import logging
import subprocess
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
from sandbox_executor.entrypoint import resolver_test_failure, review_loop, review_loop_verify
from sandbox_executor.entrypoint.failure_records import RecordRequest, RunRecords, TestFailureRecord
from sandbox_executor.entrypoint.review_failure_detail import MAX_NAMED_FAILURES
from sandbox_executor.entrypoint.test_failure_classify import FailureClass, RerunResult
from sandbox_executor.entrypoint.test_failure_loop import LoopOutcome, LoopPorts, TestFailureLoop
from sandbox_executor.entrypoint.test_failure_record import STAGE_4, TestFailureEvidence
from sandbox_executor.entrypoint.test_measurement import measure_from_result

from tests.process_helpers import checked_git, failed_suite_run

PRE_EXISTING_ID = "tests/test_pre.py::test_known"
NEW_ID = "tests/test_new.py::test_introduced"
UNTRACKED_ID = "tests/test_untracked.py::test_fresh"


def _init_repo(tmp_path: Path, *, target_branch: str = "main") -> Path:
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_pre.py").write_text("def test_known(): assert False\n")
    (repo / "tests" / "test_new.py").write_text("def test_introduced(): assert True\n")
    (repo / "app.py").write_text("VALUE = 1\n")
    checked_git(repo, "init", "-q", "-b", target_branch)
    checked_git(repo, "config", "user.name", "Resolver Test")
    checked_git(repo, "config", "user.email", "resolver@example.com")
    checked_git(repo, "add", "--", "tests/test_pre.py", "tests/test_new.py", "app.py")
    checked_git(repo, "commit", "-q", "-m", "base")
    checked_git(repo, "checkout", "-q", "-b", "feature")
    (repo / "app.py").write_text("VALUE = 2\n")
    checked_git(repo, "add", "--", "app.py")
    checked_git(repo, "commit", "-q", "-m", "unrelated app change")
    return repo


def _pytest_output(failures: list[tuple[str, str]]) -> str:
    sections = [f"___ {test_id.rsplit('::', 1)[-1]} ___\nE   {err}" for test_id, err in failures]
    summaries = [f"FAILED {test_id} - {err}" for test_id, err in failures]
    return "\n".join([*sections, "=== short test summary info ===", *summaries, f"{len(failures)} failed in 0.1s"])


def _records_for(failures: list[tuple[str, str]]) -> RunRecords:
    items = tuple(TestFailureRecord(test_id, "failed", "call", err, err, "", "") for test_id, err in failures)
    return RunRecords(tests=len(items), failures=len(items), errors=0, skipped=0, records=items)


def _rerun(failures: list[tuple[str, str]], *, root: str = "") -> RerunResult:
    ids = tuple(test_id for test_id, _err in failures)
    return RerunResult(
        passed=False,
        failing_ids=ids,
        exit_code=1,
        output=_pytest_output(failures),
        cwd=root,
        records=_records_for(failures),
    )


def _repeat_of(seen: RerunResult, request: RecordRequest) -> RerunResult:
    return RerunResult(passed=True, output="1 passed in 0.1s") if request.left_out else seen


def recorded_first_run(monkeypatch, seen: RerunResult) -> resolver_test_failure.FirstRun:
    monkeypatch.setattr(resolver_test_failure, "resolver_serial_rerun", lambda _repo_dir, _ids: seen)
    return resolver_test_failure.FirstRun(seen, lambda request: _repeat_of(seen, request))


def install_recorded_command(monkeypatch, seen: RerunResult) -> None:
    def run_command(_run, _env, request: RecordRequest) -> tuple[subprocess.CompletedProcess[str], RunRecords | None]:
        repeat = _repeat_of(seen, request)
        return subprocess.CompletedProcess(["uv"], repeat.exit_code, repeat.output, ""), repeat.records

    recorded_first_run(monkeypatch, seen)
    monkeypatch.setattr(review_loop_verify, "run_command_with_records", run_command)


def _install_test_output(monkeypatch, output: str) -> None:
    def fake_run(args, cwd=None, env=None, check=True):
        if args[0] == "uv" and args[-1] == "test":
            return failed_suite_run(output)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(review_loop, "run_cmd", fake_run)


def _install_serial_rerun_spy(monkeypatch) -> list[tuple[str, tuple[str, ...]]]:
    calls: list[tuple[str, tuple[str, ...]]] = []

    def serial_rerun(repo_dir: str, ids: tuple[str, ...]) -> RerunResult:
        calls.append((repo_dir, ids))
        return RerunResult(passed=True)

    monkeypatch.setattr(resolver_test_failure, "resolver_serial_rerun", serial_rerun)
    return calls


class _FakeBaseRerun:
    def __init__(self, result: RerunResult, target_ref: str = "main") -> None:
        self.result = result
        self.target_ref = target_ref

    def __call__(self, ids: tuple[str, ...]) -> RerunResult:
        return self.result


def _install_loop(
    monkeypatch, *, same_env: RerunResult, base: RerunResult, target_ref: str = "main"
) -> list[TestFailureEvidence]:
    recorded: list[TestFailureEvidence] = []

    def record(evidence: TestFailureEvidence) -> dict[str, str]:
        recorded.append(evidence)
        return {"action_id": f"ACT-{len(recorded)}"}

    def loop(_repo_dir: str) -> TestFailureLoop:
        reruns = iter((same_env, same_env))
        return TestFailureLoop(
            LoopPorts(
                run_selection=lambda: (_ for _ in ()).throw(AssertionError("no full re-run expected")),
                rerun_ids=lambda _ids, _env: next(reruns, same_env),
                base_rerun=_FakeBaseRerun(base, target_ref=target_ref),
                record=record,
                stage=STAGE_4,
            )
        )

    monkeypatch.setattr(resolver_test_failure, "resolver_failure_loop", loop)
    return recorded


def test_pre_existing_only_failure_clears_the_gate(tmp_path: Path, monkeypatch, caplog) -> None:
    caplog.set_level(logging.INFO, logger=review_loop.logger.name)
    repo = _init_repo(tmp_path)
    same = _rerun([(PRE_EXISTING_ID, f"AssertionError: boom in {repo}/docs/a.md")], root=str(repo))
    base = _rerun(
        [(PRE_EXISTING_ID, "AssertionError: boom in /tmp/holon-test-base-1/docs/a.md")], root="/tmp/holon-test-base-1"
    )
    recorded = _install_loop(monkeypatch, same_env=same, base=base)
    _install_test_output(monkeypatch, same.output)
    install_recorded_command(monkeypatch, same)

    verdict = resolver_test_failure.resolver_test_verdict(
        str(repo), failed_suite_run(same.output), recorded_first_run(monkeypatch, same)
    )

    assert verdict.cleared is True
    assert "Test failure classification: pre-existing; ledger rows: ACT-1." in verdict.note
    assert PRE_EXISTING_ID in verdict.note
    assert recorded[-1].classification == FailureClass.PRE_EXISTING.value
    assert review_loop._verify_before_push(str(repo)) == (True, True, None)
    assert "Resolver pre-push test failure cleared:" in caplog.text


def test_introduced_and_mixed_failures_block_the_gate(tmp_path: Path, monkeypatch) -> None:
    repo = _init_repo(tmp_path)
    intro = _rerun([(NEW_ID, "AssertionError: new regression")], root=str(repo))
    _install_loop(monkeypatch, same_env=intro, base=RerunResult(passed=True))
    _install_serial_rerun_spy(monkeypatch)
    assert not resolver_test_failure.resolver_test_verdict(str(repo), failed_suite_run(intro.output)).cleared

    mixed = _rerun([(PRE_EXISTING_ID, "AssertionError: old"), (NEW_ID, "AssertionError: new")], root=str(repo))
    base = _rerun([(PRE_EXISTING_ID, "AssertionError: old")], root="/tmp/holon-test-base-1")
    _install_loop(monkeypatch, same_env=mixed, base=base)
    verdict = resolver_test_failure.resolver_test_verdict(str(repo), failed_suite_run(mixed.output))
    assert not verdict.cleared
    assert "Test failure classification: introduced" in verdict.note


def _touch_committed(repo: Path) -> str:
    (repo / "tests" / "test_pre.py").write_text("def test_known(): assert 1 == 2\n")
    checked_git(repo, "add", "--", "tests/test_pre.py")
    checked_git(repo, "commit", "-q", "-m", "touch pre-existing test")
    return PRE_EXISTING_ID


def _touch_staged(repo: Path) -> str:
    (repo / "tests" / "test_pre.py").write_text("def test_known(): assert 1 == 3\n")
    checked_git(repo, "add", "--", "tests/test_pre.py")
    return PRE_EXISTING_ID


def _touch_unstaged(repo: Path) -> str:
    (repo / "tests" / "test_pre.py").write_text("def test_known(): assert 1 == 4\n")
    return PRE_EXISTING_ID


def _touch_untracked(repo: Path) -> str:
    (repo / "tests" / "test_untracked.py").write_text("def test_fresh(): assert False\n")
    return UNTRACKED_ID


@pytest.mark.parametrize(
    "mutator",
    [_touch_committed, _touch_staged, _touch_unstaged, _touch_untracked],
    ids=["committed", "staged", "unstaged", "untracked"],
)
def test_touched_failing_test_file_blocks_the_gate(tmp_path: Path, monkeypatch, mutator: Callable[[Path], str]) -> None:
    repo = _init_repo(tmp_path)
    test_id = mutator(repo)
    rerun = _rerun([(test_id, "AssertionError: same")], root=str(repo))
    _install_loop(monkeypatch, same_env=rerun, base=rerun)
    serial_calls = _install_serial_rerun_spy(monkeypatch)
    _install_test_output(monkeypatch, rerun.output)

    verdict = resolver_test_failure.resolver_test_verdict(str(repo), failed_suite_run(rerun.output))
    assert verdict.cleared is False
    assert "a failing test file was changed" in verdict.note
    assert serial_calls == []


def test_record_mismatch_and_missing_records_fail_closed(tmp_path: Path, monkeypatch) -> None:
    repo = _init_repo(tmp_path)
    same = _rerun([(PRE_EXISTING_ID, "ValueError: new failure mode")], root=str(repo))
    base = _rerun([(PRE_EXISTING_ID, "AssertionError: old failure mode")], root="/tmp/holon-test-base-1")
    _install_loop(monkeypatch, same_env=same, base=base)
    _install_serial_rerun_spy(monkeypatch)
    verdict = resolver_test_failure.resolver_test_verdict(str(repo), failed_suite_run(same.output))
    assert not verdict.cleared
    assert "failure records differ from the base" in verdict.note

    no_records = RerunResult(passed=False, failing_ids=(PRE_EXISTING_ID,), exit_code=1, output=same.output)
    _install_loop(monkeypatch, same_env=no_records, base=no_records)
    empty_verdict = resolver_test_failure.resolver_test_verdict(str(repo), failed_suite_run(same.output))
    assert not empty_verdict.cleared
    assert "failure records differ from the base" in empty_verdict.note

    outcome_no_diag = LoopOutcome(
        "blocked",
        measure_from_result(failed_suite_run(same.output)),
        FailureClass.PRE_EXISTING.value,
        failing_ids=(PRE_EXISTING_ID,),
        diagnosis=None,
    )
    no_diag = resolver_test_failure._loop_verdict(
        str(repo), outcome_no_diag, None, resolver_test_failure.FirstRun(same)
    )
    assert not no_diag.cleared
    assert "tests did not all fail on the base" in no_diag.note


def test_unverifiable_changed_paths_and_custom_target_ref(tmp_path: Path, monkeypatch) -> None:
    rerun = _rerun([(PRE_EXISTING_ID, "AssertionError: boom")])
    _install_serial_rerun_spy(monkeypatch)
    _install_loop(monkeypatch, same_env=rerun, base=rerun)
    non_repo = resolver_test_failure.resolver_test_verdict(str(tmp_path), failed_suite_run(rerun.output))
    assert not non_repo.cleared
    assert "changed files could not be read" in non_repo.note

    repo = _init_repo(tmp_path, target_branch="release")
    _install_loop(monkeypatch, same_env=rerun, base=rerun, target_ref="nonexistent-branch")
    assert not resolver_test_failure.resolver_test_verdict(str(repo), failed_suite_run(rerun.output)).cleared

    _install_loop(monkeypatch, same_env=rerun, base=rerun, target_ref="release")
    first_run = recorded_first_run(monkeypatch, rerun)
    assert resolver_test_failure.resolver_test_verdict(str(repo), failed_suite_run(rerun.output), first_run).cleared


def test_cleared_note_states_omitted_count_and_entries_keep_all_ids(tmp_path: Path, monkeypatch) -> None:
    repo = _init_repo(tmp_path)
    ids = tuple(f"tests/test_pre.py::test_known_{index:02d}" for index in range(MAX_NAMED_FAILURES + 2))
    rerun = _rerun([(test_id, f"AssertionError: fail {index}") for index, test_id in enumerate(ids)], root=str(repo))
    _install_loop(monkeypatch, same_env=rerun, base=rerun)

    verdict = resolver_test_failure.resolver_test_verdict(
        str(repo), failed_suite_run(rerun.output), recorded_first_run(monkeypatch, rerun)
    )

    assert verdict.cleared is True
    assert "(+2 more)" in verdict.note
    assert verdict.test_runs[-1]["cleared_failures"] == list(ids)


def test_differing_relative_paths_and_digits_block(tmp_path: Path, monkeypatch) -> None:
    repo = _init_repo(tmp_path)
    _install_serial_rerun_spy(monkeypatch)

    same_path = _rerun([(PRE_EXISTING_ID, f"AssertionError: bad {repo}/docs/new.md")], root=str(repo))
    base_path = _rerun(
        [(PRE_EXISTING_ID, "AssertionError: bad /tmp/holon-test-base-1/docs/old.md")], root="/tmp/holon-test-base-1"
    )
    _install_loop(monkeypatch, same_env=same_path, base=base_path)
    assert not resolver_test_failure.resolver_test_verdict(str(repo), failed_suite_run(same_path.output)).cleared

    same_digits = _rerun([(PRE_EXISTING_ID, "AssertionError: count 1 != 2")], root=str(repo))
    base_digits = _rerun([(PRE_EXISTING_ID, "AssertionError: count 1 != 3")], root="/tmp/holon-test-base-1")
    _install_loop(monkeypatch, same_env=same_digits, base=base_digits)
    assert not resolver_test_failure.resolver_test_verdict(str(repo), failed_suite_run(same_digits.output)).cleared


def test_base_setup_error_and_unexplained_suite_failure_block(tmp_path: Path, monkeypatch) -> None:
    repo = _init_repo(tmp_path)
    same = _rerun([(PRE_EXISTING_ID, "AssertionError: real failure")], root=str(repo))
    setup_err = RunRecords(
        tests=1,
        failures=0,
        errors=1,
        skipped=0,
        records=(TestFailureRecord(PRE_EXISTING_ID, "error", "setup", "git failed", "", "", ""),),
    )
    base = RerunResult(passed=False, failing_ids=(PRE_EXISTING_ID,), exit_code=1, output="ERROR", records=setup_err)
    recorded = _install_loop(monkeypatch, same_env=same, base=base)
    _install_serial_rerun_spy(monkeypatch)

    verdict = resolver_test_failure.resolver_test_verdict(str(repo), failed_suite_run(same.output))
    assert not verdict.cleared
    assert recorded[-1].classification == FailureClass.INTRODUCED.value
    assert recorded[-1].base_check == "unmeasured"

    unexplained = (
        f"___ test_known ___\nE   AssertionError: old\nFAILED {PRE_EXISTING_ID} - AssertionError: old\n"
        "1 failed, 1 error in 0.1s"
    )
    _install_loop(monkeypatch, same_env=same, base=same)
    assert not resolver_test_failure.resolver_test_verdict(str(repo), failed_suite_run(unexplained)).cleared


def test_a_pre_existing_failure_stays_refused_without_an_equal_first_run_and_a_passing_rest(
    tmp_path: Path, monkeypatch
) -> None:
    repo = _init_repo(tmp_path)
    seen = _rerun([(PRE_EXISTING_ID, "AssertionError: old")], root=str(repo))
    other = _rerun([(PRE_EXISTING_ID, "AssertionError: other")], root=str(repo))
    rest_fails = RerunResult(passed=False, exit_code=1)
    empty_rest = RerunResult(passed=False, exit_code=5, records=RunRecords(0, 0, 0, 0, ()))
    one_more_test = replace(seen, records=replace(_records_for([(PRE_EXISTING_ID, "AssertionError: old")]), tests=2))

    def verdict_for(first: RerunResult, serial: RerunResult, only: RerunResult, rest: RerunResult):
        _install_loop(monkeypatch, same_env=seen, base=seen)
        first_run = replace(recorded_first_run(monkeypatch, serial), result=first)
        first_run = replace(first_run, repeat=lambda request: rest if request.left_out else only)
        return resolver_test_failure.resolver_test_verdict(str(repo), failed_suite_run(first.output), first_run)

    assert verdict_for(seen, seen, seen, empty_rest).cleared
    refusals = {
        "no readable runner record": verdict_for(replace(seen, records=None), seen, seen, empty_rest),
        "differs from its serial re-run": verdict_for(seen, other, seen, empty_rest),
        "differs under the first run's own command": verdict_for(seen, seen, other, empty_rest),
        "fails without the pre-existing failures": verdict_for(seen, seen, seen, rest_fails),
    }
    for reason, verdict in refusals.items():
        assert not verdict.cleared and reason in verdict.note
        assert verdict.test_runs[-1]["refused_failures"] == [PRE_EXISTING_ID]
    assert not verdict_for(one_more_test, seen, seen, empty_rest).cleared
