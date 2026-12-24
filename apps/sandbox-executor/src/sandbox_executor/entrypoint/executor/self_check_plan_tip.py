from __future__ import annotations

import math
import os
import re
import subprocess
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field

from sandbox_executor.entrypoint.review_failure_detail import failed_test_ids
from sandbox_executor.entrypoint.test_failure_classify import (
    PYTEST_NO_TESTS_COLLECTED,
    BaseRerun,
    BaseSnapshot,
    RerunResult,
    SessionRun,
    base_check_of,
    rerun_ids_command,
)

UNCHANGED_EXIT_CODES = (0, PYTEST_NO_TESTS_COLLECTED)
CASE_FAILURE_EXIT_CODE = 1
UNBOUNDED_TIMEOUT = math.inf
NODE_SEPARATOR = "::"
COLLECT_ONLY_FLAG = "--collect-only"
ABSENT_CHECK = "absent"
# why: the failed-line pattern cuts an id at its first space, hyphen, space, so a cut id prefixes the full id.
_CUT_ID_REMAINDER = re.compile(r"\s+-\s")


@dataclass(frozen=True)
class PlanTipVerdicts:
    changed: tuple[str, ...] = ()
    uncomparable: tuple[str, ...] = ()


@dataclass(frozen=True)
class ResolvedIds:
    resolved: tuple[str, ...] = ()
    unresolved: tuple[str, ...] = ()


def named_by(case: str, reported_ids: Iterable[str]) -> bool:
    for reported in reported_ids:
        cut_from_case = case.startswith(reported) and _CUT_ID_REMAINDER.match(case, len(reported)) is not None
        if case == reported or cut_from_case:
            return True
    return False


def looks_cut(failed_id: str) -> bool:
    return "[" in failed_id and not failed_id.endswith("]")


def resolve_failed_ids(parsed: Iterable[str], collected: Iterable[str]) -> ResolvedIds:
    collected_ids = tuple(collected)
    resolved: list[str] = []
    unresolved: list[str] = []
    for failed_id in parsed:
        matches = (
            [failed_id]
            if failed_id in collected_ids
            else [full for full in collected_ids if named_by(full, (failed_id,))]
        )
        if len(matches) == 1:
            resolved.append(matches[0])
        else:
            unresolved.append(failed_id)
    return ResolvedIds(tuple(dict.fromkeys(resolved)), tuple(unresolved))


def absent_at_plan_tip(result: RerunResult) -> bool:
    return base_check_of(result) == ABSENT_CHECK


def errored_for_the_whole_file(result: RerunResult) -> bool:
    if result.exit_code in UNCHANGED_EXIT_CODES:
        return False
    return result.exit_code != CASE_FAILURE_EXIT_CODE or not result.failing_ids


@dataclass(frozen=True)
class PlanTipComparison:
    worktree: str
    plan_tip: str
    session: SessionRun
    deadline: float
    clock: Callable[[], float] = field(default=time.monotonic)

    def budgeted_session(
        self, argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
    ) -> subprocess.CompletedProcess[str]:
        remaining_seconds = self.deadline - self.clock()
        if remaining_seconds <= 0:
            raise subprocess.TimeoutExpired(argv, 0.0)
        return self.session(argv, cwd, min(timeout, remaining_seconds), env)

    def still_failing_on_head(self, failing_ids: tuple[str, ...], env: Mapping[str, str]) -> tuple[str, ...]:
        try:
            result = self.budgeted_session(rerun_ids_command(failing_ids), self.worktree, UNBOUNDED_TIMEOUT, env)
        except subprocess.TimeoutExpired:
            # why: a rerun stopped by the budget proves nothing, so every case stays listed.
            return failing_ids
        if result.returncode in UNCHANGED_EXIT_CODES:
            return ()
        output = "\n".join(part for part in (result.stdout, result.stderr) if part)
        reported_again = failed_test_ids(output)
        return tuple(case for case in failing_ids if named_by(case, reported_again)) or failing_ids

    def collected_ids(self, run_path: str, env: Mapping[str, str]) -> tuple[str, ...]:
        argv = [*rerun_ids_command(()), COLLECT_ONLY_FLAG, run_path]
        try:
            result = self.budgeted_session(argv, self.worktree, UNBOUNDED_TIMEOUT, env)
        except subprocess.TimeoutExpired:
            # why: a collection stopped by the budget names no id, so every cut id stays unresolved and is reported.
            return ()
        run_name = os.path.basename(run_path)
        lines = (line.strip() for line in (result.stdout or "").splitlines())
        # why: collect-only prints ids relative to the pytest rootdir, which can differ from the run path.
        return tuple(
            line
            for line in lines
            if NODE_SEPARATOR in line and os.path.basename(line.partition(NODE_SEPARATOR)[0]) == run_name
        )

    def resolved_head_ids(self, parsed: tuple[str, ...], run_path: str, env: Mapping[str, str]) -> ResolvedIds:
        if not any(looks_cut(failed_id) for failed_id in parsed):
            return ResolvedIds(parsed)
        return resolve_failed_ids(parsed, self.collected_ids(run_path, env))

    def changed_against_plan_tip(self, original_ids: tuple[str, ...]) -> PlanTipVerdicts:
        if not original_ids:
            return PlanTipVerdicts()
        plan_tip_run = BaseSnapshot(self.worktree, self.plan_tip, self.budgeted_session)
        result = plan_tip_run(original_ids)
        if not result.ran:
            return PlanTipVerdicts(original_ids)
        if absent_at_plan_tip(result):
            return compared_one_by_one(original_ids, plan_tip_run)
        if errored_for_the_whole_file(result):
            return PlanTipVerdicts()
        return PlanTipVerdicts(tuple(case for case in original_ids if not named_by(case, result.failing_ids)))


def compared_one_by_one(original_ids: tuple[str, ...], plan_tip_run: BaseRerun) -> PlanTipVerdicts:
    changed: list[str] = []
    uncomparable: list[str] = []
    for case in original_ids:
        result = plan_tip_run((case,))
        if result.ran and absent_at_plan_tip(result):
            uncomparable.append(case)
        elif not result.ran or result.passed:
            changed.append(case)
    return PlanTipVerdicts(tuple(changed), tuple(uncomparable))
