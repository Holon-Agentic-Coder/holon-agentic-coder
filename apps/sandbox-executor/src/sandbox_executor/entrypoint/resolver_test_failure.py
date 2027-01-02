from __future__ import annotations

import functools
import logging
import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

from sandbox_executor.entrypoint.failed_test_names import run_failing_ids
from sandbox_executor.entrypoint.failure_comparison import (
    failure_records_match,
    failures_only,
    initial_session_clearable,
)
from sandbox_executor.entrypoint.failure_records import (
    FULL_TEXT_RECORD,
    UNREADABLE_RECORDS,
    RecordRequest,
    extract_failing_ids,
)
from sandbox_executor.entrypoint.review_failure_detail import MAX_NAMED_FAILURES
from sandbox_executor.entrypoint.targeted_test_mode import TEST_MODE_TARGETED
from sandbox_executor.entrypoint.test_failure_classify import (
    PYTEST_NO_TESTS_COLLECTED,
    BaseSnapshot,
    FailureClass,
    RerunResult,
    pre_existing_refusal_reason,
    rerun_result,
)
from sandbox_executor.entrypoint.test_failure_loop import LoopOutcome, LoopPorts, TestFailureLoop, measure_selection
from sandbox_executor.entrypoint.test_failure_record import LEDGER_RELPATH, STAGE_4, record_test_failure
from sandbox_executor.entrypoint.test_measurement import TestMeasurement, measure_from_result
from sandbox_executor.entrypoint.test_run_entries import rerun_entry, run_entry, with_failure_verdict
from sandbox_executor.entrypoint.uv_lock import frozen_env
from sandbox_executor.env_resolve import env_value
from sandbox_executor.git import run_git

logger = logging.getLogger(__name__)

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_WORKER_CRASH = re.compile(r"worker '(gw\d+)' crashed while running '([^']+)'")
_XDIST_PARALLEL = re.compile(r"(?:\[gw\d+\]|\b\d+\s+workers\s+\[)")


@dataclass(frozen=True)
class ResolverTestVerdict:
    cleared: bool
    note: str
    test_runs: tuple[dict[str, Any], ...] = field(default=(), compare=False)


@dataclass(frozen=True)
class FirstRun:
    result: RerunResult
    repeat: Callable[[RecordRequest], RerunResult] | None = None
    mode: str = TEST_MODE_TARGETED


def crashed_test_ids(output: str) -> tuple[str, ...]:
    ids: dict[str, None] = {}
    for line in _ANSI.sub("", output).splitlines():
        if match := _WORKER_CRASH.search(line):
            ids.setdefault(match.group(2), None)
    return tuple(ids)


def _format_failure_names(ids: tuple[str, ...]) -> str:
    shown = ids[:MAX_NAMED_FAILURES]
    omitted = len(ids) - len(shown)
    names = ", ".join(shown)
    return f"{names} (+{omitted} more)" if omitted > 0 else names


def _git_output(repo_dir: str, *args: str) -> str:
    res = run_git(list(args), cwd=repo_dir, check=False)
    return res.stdout.strip() if res.returncode == 0 else ""


def _default_resolver_failure_loop(
    repo_dir: str, run_selection: Callable[[], tuple[TestMeasurement, str]] | None = None
) -> TestFailureLoop:
    branch = _git_output(repo_dir, "rev-parse", "--abbrev-ref", "HEAD")
    ports = LoopPorts(
        run_selection=run_selection or functools.partial(measure_selection, repo_dir),
        # why: both sides run the one record command, so the comparison reads two runner records of the same shape.
        rerun_ids=functools.partial(run_failing_ids, cwd=repo_dir, records=FULL_TEXT_RECORD),
        base_rerun=BaseSnapshot(repo_dir, env_value("HOLON_TARGET_BRANCH") or "main", records=True),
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
resolver_failure_loop: Callable[..., TestFailureLoop | None] = _default_resolver_failure_loop


def _default_resolver_serial_rerun(repo_dir: str, failing_ids: tuple[str, ...]) -> RerunResult:
    env = frozen_env(cwd=repo_dir)
    # why: the runner's default text style is the one the first run used, so the two records can be compared.
    return run_failing_ids(failing_ids, env, cwd=repo_dir, records=RecordRequest())


# why: a seam tests replace, so a scripted failing test run starts no real serial pytest.
resolver_serial_rerun: Callable[[str, tuple[str, ...]], RerunResult] = _default_resolver_serial_rerun


def _bounded_rerun(repo_dir: str, ids: tuple[str, ...]) -> RerunResult | None:
    if not ids or len(ids) > MAX_NAMED_FAILURES:
        return None
    return resolver_serial_rerun(repo_dir, ids)


def _rerun_cleared(rerun: RerunResult | None) -> bool:
    return rerun is not None and rerun.ran and rerun.passed


def _serial_rerun_entries(rerun: RerunResult | None) -> tuple[dict[str, Any], ...]:
    entry = rerun_entry("serial_rerun", rerun)
    return () if entry is None else (entry,)


def _crash_only_rerun(repo_dir: str, failed: tuple[str, ...], output: str) -> RerunResult | None:
    if not failed or not set(failed) <= set(crashed_test_ids(output)):
        return None
    return _bounded_rerun(repo_dir, failed)


def _diagnosis_outcome(
    repo_dir: str, result: subprocess.CompletedProcess[str], first: RerunResult, selection: dict[str, Any]
) -> tuple[LoopOutcome, str] | None:
    # why: the selection is passed only for a targeted verification, so the default call keeps its single argument.
    loop = resolver_failure_loop(repo_dir, **selection)
    if loop is None:
        return None
    target_ref = getattr(loop.ports.base_rerun, "target_ref", None) or "main"
    return loop.run(measure_from_result(result), first.output, first.failing_ids), target_ref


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
    return f"Serial rerun failed again: {_format_failure_names(rerun.failing_ids or rerun_ids)}."


def _failures_to_name(outcome: LoopOutcome, all_failed: tuple[str, ...]) -> tuple[str, ...]:
    # why: the selection re-run can fail with other tests than the first run, and the loop keeps a limited id list.
    selection_ids = extract_failing_ids(outcome.selection_output or "")
    return tuple(dict.fromkeys((*all_failed, *outcome.failing_ids, *selection_ids)))


def _selection_rerun_refusal(outcome: LoopOutcome) -> str | None:
    output = outcome.selection_output
    if output is None or initial_session_clearable(outcome.measurement.exit_code, output, outcome.failing_ids):
        return None
    return "the selection re-run did not end with explained test failures"


def _pre_existing_refusal(
    repo_dir: str, target_ref: str, outcome: LoopOutcome, all_failed: tuple[str, ...]
) -> str | None:
    if outcome.classification != FailureClass.PRE_EXISTING:
        return None
    if not all_failed or set(all_failed) != set(outcome.failing_ids):
        return "not all failing tests were compared"
    if refusal := _selection_rerun_refusal(outcome):
        return refusal
    return pre_existing_refusal_reason(repo_dir, target_ref, outcome.classification, all_failed, outcome.diagnosis)


def _rest_of_the_session_passes(first: RerunResult, rest: RerunResult) -> bool:
    if rest.passed:
        return not (rest.records or UNREADABLE_RECORDS).ended_early
    measured = first.records or UNREADABLE_RECORDS
    remaining = rest.records or UNREADABLE_RECORDS
    # why: a session that held only the cleared failures has no other test left, and the runner ends it with this code.
    only_the_failures_ran = measured.readable and measured.tests == len(first.failing_ids)
    nothing_left = remaining.readable and remaining.tests == 0
    return rest.exit_code == PYTEST_NO_TESTS_COLLECTED and only_the_failures_ran and nothing_left


def _first_session_refusal(
    repo_dir: str, outcome: LoopOutcome, first_run: FirstRun
) -> tuple[str | None, tuple[dict[str, Any], ...]]:
    first, repeat = first_run.result, first_run.repeat
    ids, records = first.failing_ids, first.records
    if repeat is None or records is None or not records.readable:
        return "the first run left no readable runner record", ()
    entries: list[dict[str, Any]] = []

    def repeated(mode: str, **selected: Any) -> RerunResult:
        rerun = repeat(RecordRequest(**selected))
        entries.append(run_entry("selection_rerun", mode, rerun.seconds or 0.0))
        return rerun

    serial = resolver_serial_rerun(repo_dir, ids)
    entries.extend(_serial_rerun_entries(serial))
    seen_first = replace(first, records=failures_only(records))
    if not failure_records_match(ids, seen_first, serial):
        return "a failure of the first run differs from its serial re-run", tuple(entries)
    same_env = outcome.diagnosis.same_env if outcome.diagnosis else None
    # why: a failure can differ only under the first command's parallel workers, and only the full text shows it all.
    if not failure_records_match(ids, same_env, repeated(TEST_MODE_TARGETED, full_text=True, only=ids)):
        return "a failure differs under the first run's own command", tuple(entries)
    if not _rest_of_the_session_passes(first, repeated(first_run.mode, left_out=ids)):
        return "the test session fails without the pre-existing failures too", tuple(entries)
    return None, tuple(entries)


def _flaky_serial_fallback(
    repo_dir: str, outcome: LoopOutcome, verdict: ResolverTestVerdict, all_failed: tuple[str, ...]
) -> ResolverTestVerdict:
    if refusal := _selection_rerun_refusal(outcome):
        return replace(verdict, note=f"{verdict.note} Flaky clearing refused: {refusal}.")
    # why: a name is cleared only with a passing serial re-run of its own.
    named = _failures_to_name(outcome, all_failed)
    rerun = _bounded_rerun(repo_dir, named)
    # why: the refused verdict already put its names on its entries, and a failure is either cleared or refused.
    runs = (*outcome.test_runs, *_serial_rerun_entries(rerun))
    note = _classification_note(outcome)
    if _rerun_cleared(rerun):
        return ResolverTestVerdict(
            True,
            f"{note} Serial rerun passed: {_format_failure_names(named)}.",
            with_failure_verdict(runs, cleared=named),
        )
    failed_note = " ".join(part for part in (verdict.note, _failed_again_note(rerun, named)) if part)
    return ResolverTestVerdict(False, failed_note, with_failure_verdict(runs, refused=named))


def _loop_verdict(
    repo_dir: str,
    outcome: LoopOutcome,
    spent: RerunResult | None,
    first_run: FirstRun,
    target_ref: str = "main",
) -> ResolverTestVerdict:
    all_failed = first_run.result.failing_ids
    named = _failures_to_name(outcome, all_failed)
    note = _classification_note(outcome)
    runs = (*_serial_rerun_entries(spent), *outcome.test_runs)
    if outcome.status == "flaky_passed":
        return ResolverTestVerdict(
            True,
            f"{note} Cleared after a passing re-run.",
            with_failure_verdict(runs, cleared=named),
        )
    if outcome.classification == FailureClass.PRE_EXISTING:
        refusal = _pre_existing_refusal(repo_dir, target_ref, outcome, all_failed)
        if refusal is None:
            refusal, checks = _first_session_refusal(repo_dir, outcome, first_run)
            runs = (*runs, *checks)
        if refusal is None:
            return ResolverTestVerdict(
                True,
                f"{note} Not blocking because the failure is pre-existing on the base with matching runner records"
                f" and untouched by this change: {_format_failure_names(all_failed)}.",
                with_failure_verdict(runs, cleared=all_failed),
            )
        refusal_note = f"Pre-existing clearing refused: {refusal}."
    else:
        refusal_note = ""
    failed_note = " ".join(part for part in (note, refusal_note, _failed_again_note(spent, all_failed)) if part)
    return ResolverTestVerdict(False, failed_note, with_failure_verdict(runs, refused=named))


def _verdict(
    repo_dir: str, result: subprocess.CompletedProcess[str], first_run: FirstRun, selection: dict[str, Any]
) -> ResolverTestVerdict:
    first = first_run.result
    output, failed = first.output, first.failing_ids
    if not initial_session_clearable(result.returncode, output, failed, first.records or UNREADABLE_RECORDS):
        return ResolverTestVerdict(
            False,
            "Pre-existing clearing refused: initial test session did not end with explained test failures.",
            test_runs=with_failure_verdict((), refused=failed),
        )
    crash_rerun = _crash_only_rerun(repo_dir, failed, output)
    if _rerun_cleared(crash_rerun):
        return ResolverTestVerdict(
            True,
            f"Serial rerun passed for xdist worker crashes: {_format_failure_names(failed)}.",
            test_runs=with_failure_verdict(_serial_rerun_entries(crash_rerun), cleared=failed),
        )
    diagnosed = _diagnosis_outcome(repo_dir, result, first, selection)
    if diagnosed is None:
        return ResolverTestVerdict(
            False,
            _failed_again_note(crash_rerun, failed),
            test_runs=with_failure_verdict(_serial_rerun_entries(crash_rerun), refused=failed),
        )
    outcome, target_ref = diagnosed
    verdict = _loop_verdict(repo_dir, outcome, crash_rerun, first_run, target_ref)
    # why: parallel xdist failures must not be cleared by a serial rerun fallback, which hides parallel-only races.
    if (
        not verdict.cleared
        and outcome.classification == FailureClass.FLAKY
        and crash_rerun is None
        and _XDIST_PARALLEL.search(_ANSI.sub("", output)) is None
    ):
        return _flaky_serial_fallback(repo_dir, outcome, verdict, failed)
    return verdict


def resolver_test_verdict(
    repo_dir: str,
    result: subprocess.CompletedProcess[str],
    first_run: FirstRun | None = None,
    **selection: Any,
) -> ResolverTestVerdict:
    failed: tuple[str, ...] = ()
    try:
        known = first_run or FirstRun(rerun_result(result, 0.0, repo_dir, None))
        failed = known.result.failing_ids
        return _verdict(repo_dir, result, known, selection)
    except Exception:
        # why: a broken diagnosis must not hide the verification failure it was meant to explain.
        logger.exception("Resolver test failure loop failed")
        return ResolverTestVerdict(False, "", with_failure_verdict((), refused=failed))


def diagnose_resolver_failure(repo_dir: str, result: subprocess.CompletedProcess[str]) -> str:
    verdict = resolver_test_verdict(repo_dir, result)
    return verdict.note
