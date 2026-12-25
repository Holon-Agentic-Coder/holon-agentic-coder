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

BASE_TEST_SECONDS_BUDGET = 600.0
STOPPED_BY_BUDGET = f"stopped by the {BASE_TEST_SECONDS_BUDGET:.0f} seconds budget"
UNCHANGED_EXIT_CODES = (0, PYTEST_NO_TESTS_COLLECTED)
CASE_FAILURE_EXIT_CODE = 1
COLLECTION_ERROR_EXIT_CODE = 2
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
    stopped: tuple[str, ...] = ()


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


def on_run_path(failed_id: str, run_path: str) -> str:
    _file_part, separator, node = failed_id.partition(NODE_SEPARATOR)
    return f"{run_path}{separator}{node}"


def failing_run_ids(result: subprocess.CompletedProcess[str], run_path: str) -> tuple[str, ...]:
    output = "\n".join(part for part in (result.stdout, result.stderr) if part)
    run_name = os.path.basename(run_path)
    return tuple(
        on_run_path(failed_id, run_path)
        for failed_id in failed_test_ids(output)
        if os.path.basename(failed_id.partition(NODE_SEPARATOR)[0]) == run_name
    )


def rebased_onto(reported_ids: Iterable[str], cases: Iterable[str]) -> tuple[str, ...]:
    run_paths = {os.path.basename(path): path for path in (case.partition(NODE_SEPARATOR)[0] for case in cases)}
    rebased: list[str] = []
    for reported in reported_ids:
        file_part = reported.partition(NODE_SEPARATOR)[0]
        run_path = run_paths.get(os.path.basename(file_part))
        rebased.append(on_run_path(reported, run_path) if run_path else reported)
    return tuple(rebased)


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
    return result.exit_code == COLLECTION_ERROR_EXIT_CODE


def failed_without_a_verdict(result: RerunResult) -> bool:
    if result.exit_code in (*UNCHANGED_EXIT_CODES, COLLECTION_ERROR_EXIT_CODE):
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
        # why: pytest reports ids relative to its rootdir, which can differ from the worktree-relative run path.
        reported_again = rebased_onto(failed_test_ids(output), failing_ids)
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
            on_run_path(line, run_path)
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
        plan_tip_run = self.plan_tip_run()
        result = plan_tip_run(original_ids)
        if not result.ran:
            return PlanTipVerdicts(original_ids)
        if absent_at_plan_tip(result):
            return compared_one_by_one(original_ids, plan_tip_run, self.out_of_time)
        if errored_for_the_whole_file(result):
            return PlanTipVerdicts()
        if failed_without_a_verdict(result):
            # why: an internal error or an unparsed failure proves nothing, so every case stays listed.
            return PlanTipVerdicts(original_ids)
        # why: pytest reports ids relative to its rootdir, which can differ from the worktree-relative case ids.
        failing_at_plan_tip = rebased_onto(result.failing_ids, original_ids)
        return PlanTipVerdicts(tuple(case for case in original_ids if not named_by(case, failing_at_plan_tip)))

    def plan_tip_run(self, session: SessionRun | None = None) -> BaseRerun:
        return BaseSnapshot(self.worktree, self.plan_tip, session or self.budgeted_session)

    def out_of_time(self) -> bool:
        return self.deadline - self.clock() <= 0


def compared_one_by_one(
    original_ids: tuple[str, ...], plan_tip_run: BaseRerun, out_of_time: Callable[[], bool]
) -> PlanTipVerdicts:
    changed: list[str] = []
    uncomparable: list[str] = []
    for index, case in enumerate(original_ids):
        if out_of_time():
            # why: each run extracts a whole plan tip snapshot first, so the budget is checked before it starts.
            return PlanTipVerdicts(tuple(changed), tuple(uncomparable), original_ids[index:])
        result = plan_tip_run((case,))
        if result.ran and absent_at_plan_tip(result):
            uncomparable.append(case)
        elif not result.ran or result.passed or failed_without_a_verdict(result):
            changed.append(case)
    return PlanTipVerdicts(tuple(changed), tuple(uncomparable))
