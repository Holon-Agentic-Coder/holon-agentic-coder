from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any

from sandbox_executor.credential_redactor import CredentialRedactor

logger = logging.getLogger(__name__)

MAX_NAMED_FAILURES = 10
NAMES_MAX_CHARS = 600

NO_TEST_NAME_FOUND = "no test name was found in the failing run's output"
NAME_SEPARATOR = ", "
SHORTENED_MARKER = "..."


@dataclass(frozen=True)
class FailedTests:
    names: tuple[str, ...]
    omitted: int = 0

    def log_text(self) -> str:
        if not self.names:
            return NO_TEST_NAME_FOUND
        more = f" (+{self.omitted} more)" if self.omitted else ""
        return "failed tests: " + NAME_SEPARATOR.join(self.names) + more

    def record(self) -> dict[str, Any]:
        record: dict[str, Any] = {"names": list(self.names), "omitted": self.omitted}
        if not self.names:
            record["no_test_name_found"] = True
        return record


NO_FAILED_TEST_NAMED = FailedTests(())


def _shortened_test_id(redacted_id: str) -> str:
    if len(redacted_id) <= NAMES_MAX_CHARS:
        return redacted_id
    return redacted_id[: NAMES_MAX_CHARS - len(SHORTENED_MARKER)] + SHORTENED_MARKER


def bounded_failed_tests(ids: Sequence[str]) -> FailedTests:
    shown: list[str] = []
    used = 0
    for test_id in ids[:MAX_NAMED_FAILURES]:
        redacted_id = _shortened_test_id(CredentialRedactor.redact_text(test_id))
        used += len(redacted_id) + len(NAME_SEPARATOR)
        if shown and used > NAMES_MAX_CHARS:
            break
        shown.append(redacted_id)
    return FailedTests(tuple(shown), len(ids) - len(shown))


FAILED_TESTS_KEY = "failed_tests"

KIND_STAGE_3 = "stage 3"
KIND_CODEMOD = "codemod"
KIND_PARENT_SYNC = "parent sync"
KIND_LOCAL = "local"
KIND_CONSOLIDATED = "consolidated"
KIND_BACKGROUND = "background"
KIND_RESOLVER_PRE_PUSH = "resolver pre-push"
KIND_CONFLICT_RESOLVER = "conflict resolver"
KIND_TRIAL = "trial"
# why: a round ends with these two kinds of run, and only between them does a later run retire an earlier record.
_ROUND_KINDS = frozenset({KIND_CONSOLIDATED, KIND_RESOLVER_PRE_PUSH})

_declared_kind: ContextVar[str | None] = ContextVar("declared_suite_run_kind", default=None)


@contextmanager
def suite_run_kind(kind: str) -> Generator[None]:
    token = _declared_kind.set(kind)
    try:
        yield
    finally:
        _declared_kind.reset(token)


declared_suite_run_kind = _declared_kind.get


@dataclass(frozen=True)
class SuiteRun:
    kind: str
    target: str
    base: str
    passed: bool
    failing_ids: tuple[str, ...] = ()
    selected_tests: tuple[str, ...] = ()
    full_suite: bool = False
    omitted: int = 0
    # why: a conflict is resolved on the branch being synced, which is checked out only while the sync runs.
    branch: str = ""
    # why: resolver passes of one review iteration run beside each other, so only the iteration orders two of them.
    iteration: int | None = None


@dataclass(frozen=True)
class _KeptRun:
    latest: SuiteRun
    # why: a failing run that did not name every test leaves the names incomplete, so only a full run can clear it.
    names_incomplete: bool = False

    def ran_by(self, later: SuiteRun) -> bool:
        if later.full_suite:
            return True
        return not self.names_incomplete and all(
            any(test_id == selected or test_id.startswith(f"{selected}::") for selected in later.selected_tests)
            for test_id in self.latest.failing_ids
        )


# why: the host seam that runs the suite has no flow context, so the halt reads the runs of this process.
_runs_lock = threading.Lock()
_kept_runs: dict[tuple[str, str], _KeptRun] = {}


def _names_too_few(failing: SuiteRun) -> bool:
    return not failing.failing_ids or failing.omitted > 0


def _is_no_later_iteration(run: SuiteRun, earlier: SuiteRun) -> bool:
    return run.iteration is not None and earlier.iteration is not None and run.iteration <= earlier.iteration


def _iteration_of_both(earlier: SuiteRun, run: SuiteRun) -> int | None:
    if earlier.iteration is None or run.iteration is None:
        return None
    return max(earlier.iteration, run.iteration)


def _kept_after(earlier: _KeptRun | None, run: SuiteRun) -> _KeptRun:
    if earlier is None or earlier.latest.passed:
        return _KeptRun(run, names_incomplete=not run.passed and _names_too_few(run))
    if run.passed:
        cleared = earlier.ran_by(run) and not _is_no_later_iteration(run, earlier.latest)
        return _KeptRun(run) if cleared else earlier
    joined = dict.fromkeys((*earlier.latest.failing_ids, *run.failing_ids))
    names_incomplete = earlier.names_incomplete or _names_too_few(run)
    omitted = max(earlier.latest.omitted, run.omitted)
    iteration = _iteration_of_both(earlier.latest, run)
    return _KeptRun(replace(run, failing_ids=tuple(joined), omitted=omitted, iteration=iteration), names_incomplete)


def _is_later_in_the_review(run: SuiteRun, earlier: SuiteRun) -> bool:
    # why: all resolver passes of a round end before its consolidation, which no iteration number records.
    if run.kind == KIND_CONSOLIDATED:
        return True
    if run.iteration is None:
        return False
    return earlier.kind == KIND_CONSOLIDATED or (earlier.iteration is not None and earlier.iteration < run.iteration)


def _names_a_test(test_id: str) -> bool:
    # why: pytest names a file or class alone when it could not collect it, and a run interrupted there starts no test.
    without_parameters = test_id.partition("[")[0]
    _collector, separator, name = without_parameters.rpartition("::")
    return bool(separator) and name.startswith("test")


def _retires(run: SuiteRun, kept: _KeptRun) -> bool:
    earlier = kept.latest
    if earlier.passed or not {run.kind, earlier.kind} <= _ROUND_KINDS:
        return False
    names_the_tests_of_its_round = run.passed or (not _names_too_few(run) and all(map(_names_a_test, run.failing_ids)))
    return names_the_tests_of_its_round and _is_later_in_the_review(run, earlier) and kept.ran_by(run)


def _forget_records_of_other_trees_ran_by(run: SuiteRun, own_key: tuple[str, str]) -> None:
    retired = [key for key, kept in _kept_runs.items() if key != own_key and _retires(run, kept)]
    for key in retired:
        del _kept_runs[key]


def record_suite_run(run: SuiteRun) -> None:
    key = (run.kind, run.target)
    try:
        with _runs_lock:
            earlier = _kept_runs.get(key)
            kept = _kept_after(earlier, run)
            if kept is not earlier:
                _kept_runs.pop(key, None)
                _kept_runs[key] = kept
            _forget_records_of_other_trees_ran_by(run, key)
    except (AttributeError, LookupError, RuntimeError, TypeError, ValueError) as exc:
        # why: a run must keep its result when its names cannot be recorded.
        logger.warning("The tests of a %s run could not be recorded: %s: %s", run.kind, type(exc).__name__, exc)


def _current_failing_runs(is_current: Callable[[str, str], bool]) -> list[SuiteRun]:
    with _runs_lock:
        runs = [kept.latest for kept in _kept_runs.values()]
    failing = [run for run in runs if not run.passed and run.kind != KIND_TRIAL]
    checkouts = dict.fromkeys((run.base, run.branch) for run in failing)
    current = {checkout for checkout in checkouts if is_current(*checkout)}
    return [run for run in failing if (run.base, run.branch) in current]


def _joined_names(runs: Sequence[SuiteRun]) -> FailedTests:
    failed = bounded_failed_tests(list(dict.fromkeys(test_id for run in runs for test_id in run.failing_ids)))
    return replace(failed, omitted=failed.omitted + max(run.omitted for run in runs))


def last_failed_tests(is_current: Callable[[str, str], bool] = lambda _base, _branch: True) -> FailedTests | None:
    current = _current_failing_runs(is_current)
    if not current:
        return None
    newest = current[-1]
    return _joined_names([run for run in current if (run.kind, run.base) == (newest.kind, newest.base)])


def ran_tests() -> bool:
    with _runs_lock:
        return any(kind != KIND_TRIAL for kind, _target in _kept_runs)


def forget_test_runs() -> None:
    with _runs_lock:
        _kept_runs.clear()
