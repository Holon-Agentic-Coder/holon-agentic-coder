from __future__ import annotations

import os
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from sandbox_executor.budgets import StageTimer, active_stage_timer, load_budgets
from sandbox_executor.entrypoint.rejected_attempt import load_rejected_attempt
from sandbox_executor.entrypoint.review_loop_resolver import _ResolverTurnAttempt
from sandbox_executor.entrypoint.targeted_test_mode import ReviewTestRun
from sandbox_executor.entrypoint.test_run_entries import RESOLVER_PRE_PUSH_RUNS, drained
from sandbox_executor.review_report import FindingDisposition
from sandbox_executor.turn_identity import RESOLVER_REVIEW_FINDING, RESOLVER_TEST_FAILURE, turn_identity

MAX_TEST_REPAIR_TURNS = 2
_clock = time.monotonic
_TESTS_FAILED = "Resolver pre-push test failed ("
_REPAIRABLE_AFTER_A_REPAIR = (_TESTS_FAILED, "Resolver pre-push lint failed (")

_REPAIR_PROMPT = """
## Your fix fails the pre-push check (repair turn {turn} of {turns})

Your change is still in the working tree and is not committed. Keep what is right in it and repair the rest.

Failing tests:
{names}

Result of the check:
```text
{error}
```

Make the check pass. Do not weaken, skip or delete a test to get there; change a test only when your fix makes its
expectation wrong. Then write the complete JSON list of dispositions for every finding again, to the same file.
"""


class CommitResult(NamedTuple):
    dispositions: tuple[FindingDisposition, ...]
    head_sha: str
    lint_ok: bool
    tests_ok: bool
    error: str | None


CommitAnswer = tuple[tuple[FindingDisposition, ...], str, bool, bool, str | None]
Commit = Callable[[list[dict[str, Any]]], CommitAnswer]
TurnResult = tuple[_ResolverTurnAttempt, dict[str, Any] | None, list[dict[str, Any]]]


@dataclass
class TestRepair:
    __test__ = False

    repo_dir: str
    iteration: int
    take_turn: Callable[[str], TurnResult]
    tests: ReviewTestRun
    prompt: str = ""
    quota_park: dict[str, Any] | None = None
    step_downs: list[dict[str, Any]] = field(default_factory=list)
    # why: the host stops its iteration timer before the resolver starts, so the resolver pass counts the budget itself.
    timer: StageTimer = field(
        default_factory=lambda: StageTimer("review", load_budgets(os.environ).stage_seconds("review_iteration"), _clock)
    )

    def first_turn(self, prompt: str) -> _ResolverTurnAttempt:
        self.prompt = prompt
        with turn_identity(RESOLVER_REVIEW_FINDING, "review"):
            return self._recorded_turn(prompt)

    def _recorded_turn(self, prompt: str) -> _ResolverTurnAttempt:
        attempt, self.quota_park, step_downs = self.take_turn(prompt)
        self.step_downs.extend(step_downs)
        return attempt

    def commit_repaired(self, raw_dispositions: list[dict[str, Any]], commit: Commit) -> CommitResult:
        result = CommitResult(*commit(raw_dispositions))
        # why: a run that names no failing test, such as one that timed out, gives a repair turn nothing to work on.
        if not (result.error or "").startswith(_TESTS_FAILED) or not self._failing_names():
            return result
        failing = result
        for turn in range(1, MAX_TEST_REPAIR_TURNS + 1):
            print(f"Resolver: repair turn {turn} of {MAX_TEST_REPAIR_TURNS}: {result.error}", file=sys.stderr)
            if not self.timer.has_time_left():
                return failing._replace(error=f"{failing.error}\nRepair turn {turn} not started: {self.timer.breach()}")
            with active_stage_timer(self.timer), turn_identity(RESOLVER_TEST_FAILURE, "review"):
                attempt = self._recorded_turn(self._repair_prompt(turn, result.error or ""))
            if attempt.error is not None:
                return failing._replace(error=f"{failing.error}\nRepair turn {turn} failed: {attempt.error}")
            _forget_refused_names()
            self._keep_failing_files_selected()
            raw_dispositions = _latest_by_id(raw_dispositions, attempt.raw_dispositions)
            result = CommitResult(*commit(raw_dispositions))
            if not (result.error or "").startswith(_REPAIRABLE_AFTER_A_REPAIR):
                break
            failing = result if result.lint_ok else failing
        if result.error and result is not failing:
            return result._replace(error=f"{result.error}\nBefore that: {failing.error}")
        return result

    def _repair_prompt(self, turn: int, error: str) -> str:
        names = "\n".join(f"- `{name}`" for name in self._failing_names())
        return self.prompt + _REPAIR_PROMPT.format(turn=turn, turns=MAX_TEST_REPAIR_TURNS, names=names, error=error)

    # why: a repair that takes back the change which selected a failing test must still run that test before the push.
    def _keep_failing_files_selected(self) -> None:
        files = (name.split("::", 1)[0] for name in self._failing_names())
        self.tests.named_paths = tuple(dict.fromkeys((*self.tests.named_paths, *files)))

    def _failing_names(self) -> tuple[str, ...]:
        rejected = load_rejected_attempt(self.repo_dir, self.iteration)
        return rejected.failed_tests if rejected else ()


# why: the host posts every refused name as a blocked test, and a test that a repair turn takes on is not blocked.
def _forget_refused_names() -> None:
    kept = [
        {key: value for key, value in entry.items() if key != "refused_failures"}
        for entry in drained(RESOLVER_PRE_PUSH_RUNS)
    ]
    RESOLVER_PRE_PUSH_RUNS.extend(entry for entry in kept if entry)


def _latest_by_id(earlier: list[dict[str, Any]], later: list[dict[str, Any]]) -> list[dict[str, Any]]:
    answered = {item.get("id") for item in later if isinstance(item, dict)}
    return [*(item for item in earlier if isinstance(item, dict) and item.get("id") not in answered), *later]
