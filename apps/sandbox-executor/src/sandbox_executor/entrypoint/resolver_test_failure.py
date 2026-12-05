from __future__ import annotations

import functools
import logging
import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass

from sandbox_executor.entrypoint.review_failure_detail import MAX_NAMED_FAILURES, failed_test_ids
from sandbox_executor.entrypoint.test_failure_classify import BaseSnapshot, FailureClass, RerunResult, run_failing_ids
from sandbox_executor.entrypoint.test_failure_loop import LoopOutcome, LoopPorts, TestFailureLoop, measure_selection
from sandbox_executor.entrypoint.test_failure_record import LEDGER_RELPATH, STAGE_4, record_test_failure
from sandbox_executor.entrypoint.test_measurement import measure_from_result
from sandbox_executor.entrypoint.uv_lock import frozen_env
from sandbox_executor.git import run_git

logger = logging.getLogger(__name__)

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_WORKER_CRASH = re.compile(r"worker '(gw\d+)' crashed while running '([^']+)'")


@dataclass(frozen=True)
class ResolverTestVerdict:
    cleared: bool
    note: str


def crashed_test_ids(output: str) -> tuple[str, ...]:
    ids: dict[str, None] = {}
    for line in _ANSI.sub("", output).splitlines():
        if match := _WORKER_CRASH.search(line):
            ids.setdefault(match.group(2), None)
    return tuple(ids)


def _git_output(repo_dir: str, *args: str) -> str:
    res = run_git(list(args), cwd=repo_dir, check=False)
    return res.stdout.strip() if res.returncode == 0 else ""


def _default_resolver_failure_loop(repo_dir: str) -> TestFailureLoop:
    branch = _git_output(repo_dir, "rev-parse", "--abbrev-ref", "HEAD")
    ports = LoopPorts(
        run_selection=functools.partial(measure_selection, repo_dir),
        rerun_ids=functools.partial(run_failing_ids, cwd=repo_dir),
        base_rerun=BaseSnapshot(repo_dir, os.environ.get("HOLON_TARGET_BRANCH") or "main"),
        record=functools.partial(
            record_test_failure,
            os.path.join(repo_dir, *LEDGER_RELPATH),
            branch=branch,
            execution_id=next((part for part in branch.split("/") if part.startswith("E-")), ""),
        ),
        stage=STAGE_4,
        head_sha=functools.partial(_git_output, repo_dir, "rev-parse", "HEAD"),
        # why: the resolver agent already had its turn; a failing verification goes back to the next iteration.
        fix_turn=None,
    )
    return TestFailureLoop(ports)


# why: a seam tests replace, so a scripted failing test run starts no diagnosis re-run.
resolver_failure_loop: Callable[[str], TestFailureLoop | None] = _default_resolver_failure_loop


def _default_resolver_serial_rerun(repo_dir: str, failing_ids: tuple[str, ...]) -> RerunResult:
    env = frozen_env(cwd=repo_dir)
    return run_failing_ids(failing_ids, env, cwd=repo_dir)


# why: a seam tests replace, so a scripted failing test run starts no real serial pytest.
resolver_serial_rerun: Callable[[str, tuple[str, ...]], RerunResult] = _default_resolver_serial_rerun


def _bounded_rerun(repo_dir: str, ids: tuple[str, ...]) -> RerunResult | None:
    if not ids or len(ids) > MAX_NAMED_FAILURES:
        return None
    return resolver_serial_rerun(repo_dir, ids)


def _rerun_cleared(rerun: RerunResult | None) -> bool:
    return rerun is not None and rerun.ran and rerun.passed


def _named(ids: tuple[str, ...]) -> str:
    return ", ".join(ids[:MAX_NAMED_FAILURES])


def _crash_only_rerun(repo_dir: str, failed: tuple[str, ...], output: str) -> RerunResult | None:
    if not failed or not set(failed) <= set(crashed_test_ids(output)):
        return None
    return _bounded_rerun(repo_dir, failed)


def _diagnosis_outcome(repo_dir: str, result: subprocess.CompletedProcess[str], output: str) -> LoopOutcome | None:
    loop = resolver_failure_loop(repo_dir)
    if loop is None:
        return None
    return loop.run(measure_from_result(result), output)


def _classification_note(outcome: LoopOutcome) -> str:
    if outcome.status == "passed":
        return ""
    rows = ", ".join(str(row.get("action_id")) for row in outcome.rows) or "none"
    return f"Test failure classification: {outcome.classification or 'unclassified'}; ledger rows: {rows}."


def _failed_again_note(rerun: RerunResult | None, rerun_ids: tuple[str, ...]) -> str:
    if rerun is None or rerun.passed:
        return ""
    if not rerun.ran:
        return "Serial rerun could not run."
    return f"Serial rerun failed again: {_named(rerun.failing_ids or rerun_ids)}."


def _not_cleared(*notes: str) -> ResolverTestVerdict:
    return ResolverTestVerdict(False, " ".join(note for note in notes if note))


def _loop_verdict(
    repo_dir: str, outcome: LoopOutcome, spent: RerunResult | None, spent_ids: tuple[str, ...]
) -> ResolverTestVerdict:
    note = _classification_note(outcome)
    if outcome.status == "flaky_passed":
        return ResolverTestVerdict(True, f"{note} Cleared after a passing re-run.")
    rerun, rerun_ids = spent, spent_ids
    if outcome.classification == FailureClass.FLAKY and spent is None:
        rerun, rerun_ids = _bounded_rerun(repo_dir, outcome.failing_ids), outcome.failing_ids
        if _rerun_cleared(rerun):
            return ResolverTestVerdict(True, f"{note} Serial rerun passed: {_named(rerun_ids)}.")
    return _not_cleared(note, _failed_again_note(rerun, rerun_ids))


def _verdict(repo_dir: str, result: subprocess.CompletedProcess[str]) -> ResolverTestVerdict:
    output = "\n".join(part for part in (result.stdout, result.stderr) if part)
    failed = tuple(failed_test_ids(output))
    crash_rerun = _crash_only_rerun(repo_dir, failed, output)
    if _rerun_cleared(crash_rerun):
        return ResolverTestVerdict(True, f"Serial rerun passed for xdist worker crashes: {_named(failed)}.")
    outcome = _diagnosis_outcome(repo_dir, result, output)
    if outcome is None:
        return _not_cleared(_failed_again_note(crash_rerun, failed))
    return _loop_verdict(repo_dir, outcome, crash_rerun, failed)


def resolver_test_verdict(repo_dir: str, result: subprocess.CompletedProcess[str]) -> ResolverTestVerdict:
    try:
        return _verdict(repo_dir, result)
    except Exception:
        # why: a broken diagnosis must not hide the verification failure it was meant to explain.
        logger.exception("Resolver test failure loop failed")
        return ResolverTestVerdict(False, "")


def diagnose_resolver_failure(repo_dir: str, result: subprocess.CompletedProcess[str]) -> str:
    verdict = resolver_test_verdict(repo_dir, result)
    return verdict.note
