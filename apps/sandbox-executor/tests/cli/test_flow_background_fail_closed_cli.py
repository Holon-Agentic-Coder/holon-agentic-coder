from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from sandbox_executor.cli import main
from sandbox_executor.entrypoint.test_failure_classify import BaseSnapshot, run_failing_ids
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow.review import local_tests
from sandbox_executor.flow.review.background_rerun_checkout import _rerun_record_path
from sandbox_executor.flow.review.background_suite_process import suite_record_path
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.review_ensemble import ConsensusVerdict
from sandbox_executor.review_ensemble_serialization import serialize_review_outcome

from tests.flow.helpers import (
    _EXECUTIONS_LEDGER,
    RECORDED_FAILURE,
    SUITE_PASSED,
    ReviewResume,
    StubSuiteSpawns,
    _git,
    bind_id_reruns,
    bind_suite_stub,
    build_review_resume,
    guard_flow_processes,
    runner_case,
    runner_record_path,
    write_runner_record,
)
from tests.review_fakes import clean_reviewer, objecting_reviewer

FAILING_ID = "tests/test_a.py::test_one"
OTHER_ID = "tests/test_a.py::test_two"
FIFTY_IDS = tuple(f"tests/test_a.py::test_{number:02d}" for number in range(50))
PULL_REQUEST = 7
FIRST_SUITE_PID = 4242
WAIT_BOUND_SECONDS = 30.0
SKIPPED = '<skipped message="skipped"/>'
PASSING_CHECK = {
    "bucket": "pass",
    "name": "ci",
    "state": "SUCCESS",
    "event": "pull_request",
    "workflow": "CI",
    "link": "https://github.com/o/r/actions/runs/100/job/1",
}


def failed_suite(failed: int = 1, named: tuple[str, ...] = (FAILING_ID,), exit_code: int = 1) -> TestMeasurement:
    summary = "\n".join(f"FAILED {test_id}" for test_id in named)
    passed = 100 - failed
    output = f"{summary}\n{failed} failed, {passed} passed"
    return TestMeasurement(passed / 100, passed, failed, 0, exit_code, None, output, seconds=300.0)


@dataclass(frozen=True)
class Suite:
    outcome: TestMeasurement = SUITE_PASSED
    fate: str = "ends"


def every_id_passed(ids: list[str]) -> list[str]:
    return [runner_case(test_id) for test_id in ids]


def every_id_failed(ids: list[str]) -> list[str]:
    return [runner_case(test_id, RECORDED_FAILURE) for test_id in ids]


def writes(record: list[str] | str | None) -> Callable[[list[str]], list[str] | str | None]:
    return lambda _ids: record


@dataclass(frozen=True)
class Rerun:
    record: Callable[[list[str]], list[str] | str | None] = every_id_passed
    returncode: int = 0
    printed: str = "1 passed"
    passing_first: int = 0


PASSES = Suite()
FAILS_ONE = Suite(failed_suite())
PASSING = Rerun()
FAILING = Rerun(every_id_failed, 1, f"FAILED {FAILING_ID}")


class StubHosting:
    def __init__(self, repo: ReviewResume) -> None:
        self._repo = repo
        self.number: int | None = None
        self.draft = True
        self.comments: list[dict[str, str]] = []
        self.ready_calls: list[list[str]] = []
        self.unanswered: list[list[str]] = []
        self.stale_head = ""

    def _view(self, fields: str) -> dict[str, Any]:
        branch = _git(self._repo.host, "rev-parse", "--abbrev-ref", "HEAD")
        known = {
            "number": self.number,
            "title": "feat(x): X",
            "state": "OPEN",
            "isDraft": self.draft,
            "comments": self.comments,
            "headRefOid": self.stale_head or _git(self._repo.origin, "rev-parse", f"refs/heads/{branch}"),
            "headRefName": branch,
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "statusCheckRollup": [],
            "mergeQueueEntry": None,
        }
        return {name: known[name] for name in fields.split(",")}

    def _viewed(self, args: list[str]) -> str:
        return json.dumps(self._view(args[args.index("--json") + 1]))

    def _made_ready(self, args: list[str]) -> str:
        self.ready_calls.append(args)
        self.draft = False
        return ""

    def _commented(self, args: list[str]) -> str:
        self.comments.append({"body": args[args.index("--body") + 1]})
        return ""

    def _answer(self, args: list[str]) -> tuple[int, str]:
        command = " ".join(args[:2])
        if command == "pr create":
            self.number = PULL_REQUEST
            return 0, f"https://github.com/o/r/pull/{PULL_REQUEST}\n"
        if self.number is None:
            return 1, ""
        answers = {
            "pr view": self._viewed,
            "pr ready": self._made_ready,
            "pr comment": self._commented,
            "pr checks": lambda _args: json.dumps([PASSING_CHECK]),
            "pr edit": lambda _args: "",
            "pr review": lambda _args: "",
        }
        if command not in answers:
            self.unanswered.append(args)
            return 1, ""
        return 0, answers[command](args)

    def answer(self, cmd: Any) -> subprocess.CompletedProcess[str] | None:
        if not isinstance(cmd, (list, tuple)) or not cmd or cmd[0] != "gh":
            return None
        code, out = self._answer(list(cmd[1:]))
        return subprocess.CompletedProcess(list(cmd), code, out, "" if code == 0 else "no pull requests found")


@dataclass(frozen=True)
class RerunCall:
    directory: str
    head: str
    uncommitted: str
    record: str | None
    registered_worktree: bool
    temp_names: tuple[str, ...]


class StubRerunSession:
    def __init__(self, host: Path) -> None:
        self._host = host
        self.rerun = PASSING
        self.killed_at_the_rerun = False
        self.calls: list[RerunCall] = []
        self.checkout_records: list[str] = []

    def __call__(self, argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]) -> Any:
        if os.path.basename(cwd).startswith("holon-test-base-"):
            raise OSError("the base snapshot has no runner")
        record = runner_record_path(env)
        directory = Path(cwd)
        registered = f"worktree {cwd}\n" in _git(self._host, "worktree", "list", "--porcelain") + "\n"
        head, uncommitted = _git(directory, "rev-parse", "HEAD"), _git(directory, "status", "--porcelain")
        temp_names = tuple(sorted(os.listdir(tempfile.gettempdir())))
        self.calls.append(RerunCall(cwd, head, uncommitted, record, registered, temp_names))
        checkout_record = Path(_rerun_record_path(str(self._host)))
        if checkout_record.exists():
            self.checkout_records.append(checkout_record.read_text(encoding="utf-8"))
        if self.killed_at_the_rerun:
            raise KeyboardInterrupt
        rerun = PASSING if len(self.calls) <= self.rerun.passing_first else self.rerun
        written = rerun.record([argument for argument in argv if "::" in argument])
        if isinstance(written, str) and record is not None:
            Path(record).write_text(written, encoding="utf-8")
        elif written is not None and record is not None:
            write_runner_record(record, written)
        return subprocess.CompletedProcess(argv, rerun.returncode, rerun.printed, "")


class StubAgents:
    def __init__(self, host: Path) -> None:
        self._host = host
        self.objecting_reviews = 0
        self.rejecting_resolver_passes = 0
        self.reviews = 0
        self.resolver_payloads: list[dict[str, Any]] = []

    def __call__(self, role: str, runner: str, model: str, role_args: list[str], **kwargs: Any) -> int:
        assert role == "review-loop"
        result_file = Path(kwargs["result_file"])
        if "--resolve" in role_args:
            return self._resolve(result_file)
        self.reviews += 1
        objecting = self.reviews <= self.objecting_reviews
        reviewers = [objecting_reviewer(1) if objecting else clean_reviewer(1, runner, model)]
        reviewers += [clean_reviewer(index, runner, model) for index in (2, 3)]
        verdict = ConsensusVerdict.CHANGES_REQUESTED if objecting else ConsensusVerdict.APPROVED
        result_file.write_text(json.dumps(serialize_review_outcome(reviewers, verdict)), encoding="utf-8")
        return 0

    def _resolve(self, result_file: Path) -> int:
        payload = json.loads(result_file.read_text(encoding="utf-8"))
        self.resolver_payloads.append(payload)
        # why: a resolver without a result ends the stage at once, so a blocked run needs no further iteration.
        if len(self.resolver_payloads) > self.rejecting_resolver_passes:
            return 1
        rejected = {"disposition": "rejected", "rejection_reason": "inaccurate", "evidence": "src/app.py:12"}
        dispositions = [{"id": finding["id"], **rejected} for finding in payload["findings"]]
        head = _git(self._host, "rev-parse", "HEAD")
        resolved = {"resolver": True, "dispositions": dispositions, "head_sha": head, "error": None}
        result_file.write_text(json.dumps(resolved), encoding="utf-8")
        return 0

    def findings(self, since: int) -> tuple[str, ...]:
        handed = [finding["summary"] for payload in self.resolver_payloads[since:] for finding in payload["findings"]]
        return tuple(re.sub(r" in iteration \d+", "", summary) for summary in handed)

    def names_handed(self, resolver_pass: int, names: tuple[str, ...]) -> tuple[str, ...]:
        handed = json.dumps(self.resolver_payloads[resolver_pass]["findings"])
        return tuple(name for name in names if name in handed)


class ClockOfAHangingSuite:
    def __init__(self) -> None:
        self.spawned = threading.Event()
        self._readings = 0

    def __call__(self) -> float:
        self._readings += 1
        # why: the first reading stamps the start; the wait bound must not run out before the suite process exists.
        assert self._readings == 1 or self.spawned.wait(WAIT_BOUND_SECONDS)
        return time.monotonic()


def refuse_real_reviewers(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("the review ensemble would start real reviewer agents")


def refuse_to_start(*_args: Any, **_kwargs: Any) -> Any:
    raise OSError("the suite runner is not installed")


SUITE_FINDING = "CI checks failed: local_tests."
IDS_FINDING = f"Local tests failed (introduced): {FAILING_ID}."
REVIEWER_FINDING = "important problem in the handler"
PASSED_ROW = "exit code 0"
FAILED_ROW = "exit code 1"
FLAKY_ROW = "passed_with_flaky"
FAILED_RERUN_ROW = "failed_rerun"


@dataclass(frozen=True)
class Seen:
    exit_code: int
    ready_calls: int
    review_status: str
    suites: int = 0
    reruns: int = 0
    foreground_suites: int = 0
    findings: tuple[str, ...] = ()
    rows: tuple[str, ...] = ()


class Start(NamedTuple):
    suite: Suite
    rerun: Rerun
    expected: Seen


GRANTED = partial(Seen, 0, 1, "approved")
BLOCKED = partial(Seen, 1, 0, "failed", findings=(SUITE_FINDING,))
BLOCKED_BY_IDS = partial(Seen, 1, 0, "failed", findings=(IDS_FINDING,))


@dataclass(frozen=True)
class SlotWait:
    record: str
    temp_names: tuple[str, ...]


class ReviewResumeRun:
    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch
        self.repo = build_review_resume(root)
        self.host = self.repo.host
        self.hosting = StubHosting(self.repo)
        self.spawns = bind_suite_stub(monkeypatch, StubSuiteSpawns())
        self.session = StubRerunSession(self.host)
        self.agents = StubAgents(self.host)
        self.foreground_suites: list[tuple[str, dict[str, Any]]] = []
        self.slot_waits: list[SlotWait] = []
        self.spawn_records: list[str] = []
        self.suite_record = Path(suite_record_path(str(self.host)))
        self._hanging_clock = ClockOfAHangingSuite()
        self._stub_session = self.spawns.session
        self.spawns.measure = self._measure
        self.spawns.session = self._session
        guard_flow_processes(monkeypatch, self.hosting.answer)
        bind_id_reruns(
            monkeypatch, partial(run_failing_ids, session=self.session), partial(BaseSnapshot, session=self.session)
        )
        monkeypatch.setattr(local_tests, "run_measurement", self._foreground_suite)
        monkeypatch.setattr("sandbox_executor.launcher.role_dispatch.dispatch_role_agent", self.agents)
        monkeypatch.setattr("sandbox_executor.flow.review.loop_iteration.run_ensemble", refuse_real_reviewers)
        monkeypatch.chdir(self.host)

    def _measure(self, checkout: str, **run: Any) -> TestMeasurement:
        temp_names = tuple(sorted(os.listdir(tempfile.gettempdir())))
        self.slot_waits.append(SlotWait(self.suite_record.read_text(encoding="utf-8"), temp_names))
        return self.spawns.run_suite(checkout, **run)

    def _session(self, *args: Any, on_spawn: Any) -> Any:
        def recorded_spawn(process: Any) -> None:
            on_spawn(process)
            self.spawn_records.append(self.suite_record.read_text(encoding="utf-8"))
            self._hanging_clock.spawned.set()

        return self._stub_session(*args, on_spawn=recorded_spawn)

    def _foreground_suite(self, repo_dir: str, **targeted: Any) -> TestMeasurement:
        self.foreground_suites.append((repo_dir, targeted))
        return self.spawns.outcome

    def arrange(self, suite: Suite = PASSES, rerun: Rerun = PASSING) -> None:
        self.spawns.outcome = suite.outcome
        self.spawns.finished = suite.fate != "hangs"
        self.spawns.wait_seconds = 0.0 if suite.fate == "hangs" else 60.0
        self._hanging_clock = ClockOfAHangingSuite()
        self.spawns.clock = self._hanging_clock if suite.fate == "hangs" else time.monotonic
        self.spawns.exit_code = -9 if suite.fate == "is killed" else 0
        self.spawns.session = refuse_to_start if suite.fate == "cannot start" else self._session
        self.session.rerun = rerun

    def _counted(self) -> list[int]:
        counted = (self.hosting.ready_calls, self.spawns.spawned(), self.session.calls, self.foreground_suites)
        return [len(calls) for calls in counted]

    def start(self, *options: str, switch: bool = True) -> None:
        # why: an approved run leaves the pull request ready, so every run starts from a draft and needs its own call.
        self.hosting.draft = True
        named = ["--background-test-measurement"] if switch else []
        resume = ["--checkpoint", str(self.repo.checkpoint), "--from-stage", "review", "--skip-calibrate"]
        self.monkeypatch.setattr(sys, "argv", ["holon", "flow", *resume, *named, *options])

    def run(self, *options: str, switch: bool = True) -> Seen:
        self.start(*options, switch=switch)
        before, resolver_passes = self._counted(), len(self.agents.resolver_payloads)
        with pytest.raises(SystemExit) as stopped:
            main()
        assert self.left_behind() == []
        ready, suites, reruns, foreground = (
            now - earlier for now, earlier in zip(self._counted(), before, strict=True)
        )
        status = self.checkpoint()["context"]["stage_results"]["review"]["status"]
        findings = self.agents.findings(resolver_passes)
        return Seen(int(stopped.value.code or 0), ready, status, suites, reruns, foreground, findings, self.rows())

    def judged(self, start: Start, *options: str, switch: bool = True) -> Seen:
        self.arrange(start.suite, start.rerun)
        return self.run(*options, switch=switch)

    def checkpoint(self) -> dict[str, Any]:
        return json.loads(self.repo.checkpoint.read_text(encoding="utf-8"))

    def ledger_rows(self) -> list[dict[str, Any]]:
        return read_merged_rows(str(self.host.joinpath(*_EXECUTIONS_LEDGER)))

    def background_rows(self) -> list[dict[str, Any]]:
        rows = [row for row in self.ledger_rows() if row.get("test_measurement") == "background"]
        assert {row["head_sha"] for row in rows} <= {self.repo.measured}
        return rows

    def rows(self) -> tuple[str, ...]:
        rows = self.background_rows()
        linked = [row for row in rows if row.get("test_outcome")]
        measured = {row.get("test_measurement_id") for row in rows if row not in linked}
        assert all((row.get("flaky_of") or row.get("failed_rerun_of")) in measured for row in linked)
        return tuple(row.get("test_outcome") or f"exit code {row['test_exit_code']}" for row in rows)

    def left_behind(self) -> list[str]:
        records = [str(self.suite_record), _rerun_record_path(str(self.host))]
        worktrees = _git(self.host, "worktree", "list", "--porcelain").count("worktree ") - 1
        return [
            *sorted(os.listdir(tempfile.gettempdir())),
            *filter(os.path.lexists, records),
            *["worktree"] * worktrees,
        ]

    def leave_behind(self, record: str, record_path: str) -> Path:
        checkout = Path(json.loads(record)["checkout"])
        checkout.parent.mkdir()
        _git(self.host, "worktree", "add", "-q", "--detach", str(checkout), self.repo.measured)
        Path(record_path).write_text(record, encoding="utf-8")
        return checkout

    def move_head(self, change: str) -> None:
        if change == "moved into a bookkeeping directory":
            (self.host / "executions").mkdir()
            _git(self.host, "mv", "src/app.py", "executions/app.py")
        else:
            changed = self.host / ("plans/note.md" if change == "bookkeeping only" else "src/app.py")
            changed.parent.mkdir(exist_ok=True)
            changed.write_text("print('changed')\n", encoding="utf-8")
            _git(self.host, "add", "-A")
        _git(self.host, "commit", "-q", "-m", change)
        _git(self.host, "push", "-q", "origin", "HEAD")
        # why: the checks of the older head are green, so only a test run of the new head is evidence for it.
        self.hosting.stale_head = self.repo.measured


@pytest.fixture
def flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[ReviewResumeRun]:
    temp_root = tmp_path.resolve() / "temp"
    temp_root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp_root))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    # why: these two variables switch the loop to in-process reviewers, which would start real agent commands.
    monkeypatch.delenv("HOLON_ROLE", raising=False)
    monkeypatch.delenv("HOLON_IN_SANDBOX", raising=False)
    monkeypatch.setattr(shutil, "which", lambda name, *_args, **_kwargs: f"/usr/bin/{name}")
    run = ReviewResumeRun(tmp_path.resolve(), monkeypatch)
    yield run
    run.spawns.finish()
    assert run.hosting.unanswered == []


FLAKY_PASS = GRANTED(suites=1, reruns=3, rows=(FAILED_ROW, FLAKY_ROW))
FAILED_RERUN = BLOCKED_BY_IDS(suites=1, reruns=2, rows=(FAILED_ROW, FAILED_RERUN_ROW))
INCOMPLETE_EXIT_CODES = (2, 3, 4, 5, 124, -9)
FIRST_RUNS = {
    "suite-passes": Start(PASSES, PASSING, GRANTED(suites=1, rows=(PASSED_ROW,))),
    "one-failure-passes-every-re-run": Start(FAILS_ONE, PASSING, FLAKY_PASS),
    "one-failure-fails-the-re-run": Start(FAILS_ONE, FAILING, FAILED_RERUN),
    "fifty-failures-fifty-names": Start(Suite(failed_suite(50, FIFTY_IDS)), PASSING, FLAKY_PASS),
    "sixty-failures-fifty-names": Start(
        Suite(failed_suite(60, FIFTY_IDS)), PASSING, BLOCKED(suites=1, rows=(FAILED_ROW,))
    ),
    **{
        f"exit-code-{code}-with-a-partial-summary": Start(
            Suite(failed_suite(exit_code=code)), PASSING, BLOCKED(suites=1, rows=(f"exit code {code}",))
        )
        for code in INCOMPLETE_EXIT_CODES
    },
    "suite-hangs": Start(Suite(fate="hangs"), PASSING, BLOCKED(suites=1)),
    "suite-is-killed": Start(Suite(fate="is killed"), PASSING, BLOCKED(suites=1)),
    "suite-cannot-start": Start(Suite(fate="cannot start"), PASSING, BLOCKED()),
}


@pytest.mark.parametrize("start", list(FIRST_RUNS.values()), ids=list(FIRST_RUNS))
def test_the_first_review_after_a_deferred_stage_3_is_granted_only_by_a_passing_measurement(flow, start):
    assert flow.judged(start) == start.expected


def one_of_them_skipped(ids: list[str]) -> list[str]:
    return [runner_case(ids[0], SKIPPED), *every_id_passed(ids[1:])]


FLAKY_FINDING = f"Local tests failed (flaky): {FAILING_ID}."
FAILED_THIRD_RERUN = Seen(1, 0, "failed", 1, 3, findings=(FLAKY_FINDING,), rows=FAILED_RERUN.rows)
UNPROVEN_RERUNS = {
    "skipped": (Rerun(writes([runner_case(FAILING_ID, SKIPPED)])), FAILED_RERUN),
    "deselected": (Rerun(writes([]), returncode=5, printed="1 deselected"), FAILED_RERUN),
    "another-id-only": (Rerun(writes([runner_case(OTHER_ID)])), FAILED_RERUN),
    "no-record-and-printed-passed": (Rerun(writes(None)), FAILED_RERUN),
    "unknown-outcome": (Rerun(writes([runner_case(FAILING_ID, "<rerun/>")])), FAILED_RERUN),
    "unparseable-record": (Rerun(writes("<testsuites><testsuite")), FAILED_RERUN),
    "passing-record-with-exit-code-1": (Rerun(returncode=1), FAILED_RERUN),
    "failure-record-with-exit-code-0-and-printed-passed": (Rerun(every_id_failed), FAILED_RERUN),
    "skipped-in-the-third-re-run": (
        Rerun(writes([runner_case(FAILING_ID, SKIPPED)]), passing_first=2),
        FAILED_THIRD_RERUN,
    ),
}


@pytest.mark.parametrize(("rerun", "expected"), list(UNPROVEN_RERUNS.values()), ids=list(UNPROVEN_RERUNS))
def test_a_failed_run_is_blocked_unless_the_runner_record_shows_every_id_passing_every_rerun(flow, rerun, expected):
    flow.arrange(FAILS_ONE, rerun)

    assert flow.run() == expected


def one_of_them_missing(ids: list[str]) -> list[str]:
    return every_id_passed(ids[1:])


@pytest.mark.parametrize(
    ("record", "not_passed"), [(one_of_them_skipped, 1), (one_of_them_missing, 50)], ids=["one-skipped", "one-missing"]
)
def test_fifty_failed_ids_are_blocked_unless_the_record_shows_every_one_of_them_passing(flow, record, not_passed):
    flow.arrange(Suite(failed_suite(50, FIFTY_IDS)), Rerun(record))

    seen = flow.run()

    assert (seen.review_status, seen.ready_calls, seen.suites, seen.reruns) == ("failed", 0, 1, 2)
    assert seen.rows == FAILED_RERUN.rows
    assert len(flow.background_rows()[1]["failed_rerun_test_ids"]) == not_passed


RESUMES = {
    "recorded-pass": ("suite-passes", Start(FAILS_ONE, FAILING, GRANTED(rows=(PASSED_ROW,)))),
    "recorded-flaky-pass": (
        "one-failure-passes-every-re-run",
        Start(FAILS_ONE, FAILING, GRANTED(rows=FLAKY_PASS.rows)),
    ),
    "recorded-failed-re-run": ("one-failure-fails-the-re-run", Start(PASSES, PASSING, BLOCKED(rows=FAILED_RERUN.rows))),
    "recorded-fifty-of-fifty": ("fifty-failures-fifty-names", Start(FAILS_ONE, FAILING, GRANTED(rows=FLAKY_PASS.rows))),
    "recorded-sixty-with-fifty-names": (
        "sixty-failures-fifty-names",
        Start(PASSES, PASSING, BLOCKED(rows=(FAILED_ROW,))),
    ),
    "exit-code-2-then-a-passing-suite": (
        "exit-code-2-with-a-partial-summary",
        Start(PASSES, PASSING, GRANTED(suites=1, rows=("exit code 2", PASSED_ROW))),
    ),
    "exit-code-2-then-a-failed-re-run": (
        "exit-code-2-with-a-partial-summary",
        Start(FAILS_ONE, FAILING, BLOCKED_BY_IDS(suites=1, reruns=2, rows=("exit code 2", *FAILED_RERUN.rows))),
    ),
    "hung-then-a-passing-suite": ("suite-hangs", FIRST_RUNS["suite-passes"]),
    "hung-then-a-failed-re-run": ("suite-hangs", FIRST_RUNS["one-failure-fails-the-re-run"]),
    "killed-then-a-passing-suite": ("suite-is-killed", FIRST_RUNS["suite-passes"]),
    "not-started-then-a-passing-suite": ("suite-cannot-start", FIRST_RUNS["suite-passes"]),
    "not-started-then-not-started": ("suite-cannot-start", FIRST_RUNS["suite-cannot-start"]),
}


@pytest.mark.parametrize("switch_named", [True, False], ids=["switch-named", "switch-kept"])
@pytest.mark.parametrize(("first", "resumed"), list(RESUMES.values()), ids=list(RESUMES))
def test_a_resume_reads_the_recorded_verdict_and_measures_again_only_without_a_completed_run(
    flow, first, resumed, switch_named
):
    assert flow.judged(FIRST_RUNS[first]) == FIRST_RUNS[first].expected

    assert flow.judged(resumed, switch=switch_named) == resumed.expected


UNJUDGED_RUNS = [
    (Suite(failed_suite(60, FIFTY_IDS)), FIFTY_IDS),
    (Suite(failed_suite(exit_code=2)), (FAILING_ID,)),
    (Suite(failed_suite(exit_code=3)), (FAILING_ID,)),
]


@pytest.mark.parametrize(("suite", "names"), UNJUDGED_RUNS, ids=["sixty-failures-fifty-names", "exit-2", "exit-3"])
def test_the_names_of_a_blocked_failed_run_reach_the_resolver_on_the_first_run_and_on_a_resume(flow, suite, names):
    flow.arrange(suite)

    resolver_calls = [len(flow.run().findings), len(flow.run().findings)]

    assert resolver_calls == [1, 1]
    assert [flow.agents.names_handed(resolver_pass, names) for resolver_pass in (0, 1)] == [names, names]
    assert flow.session.calls == []


RESUMES_WITHOUT_A_LINKED_ROW = [
    (PASSING, GRANTED(reruns=3, rows=FLAKY_PASS.rows)),
    (FAILING, BLOCKED_BY_IDS(reruns=2, rows=FAILED_RERUN.rows)),
]


@pytest.mark.parametrize(("rerun", "expected"), RESUMES_WITHOUT_A_LINKED_ROW, ids=["passing", "failing"])
def test_a_flow_killed_at_an_id_rerun_is_cleaned_up_and_judged_by_the_reruns_of_the_resume(flow, rerun, expected):
    flow.arrange(FAILS_ONE)
    flow.session.killed_at_the_rerun = True
    flow.start()
    with pytest.raises(KeyboardInterrupt):
        main()
    assert (flow.rows(), flow.left_behind()) == ((FAILED_ROW,), [])
    left = flow.leave_behind(flow.session.checkout_records[0], _rerun_record_path(str(flow.host)))
    flow.session.killed_at_the_rerun = False
    flow.arrange(PASSES, rerun)

    assert flow.run() == expected
    assert [left.parent.name in call.temp_names for call in flow.session.calls] == [True, *[False] * expected.reruns]


@pytest.mark.parametrize(
    ("captured_at", "stopped"),
    [("slot wait", []), ("spawn", [f"kill {FIRST_SUITE_PID}"])],
    ids=["at-the-slot-wait", "at-the-spawn"],
)
def test_a_start_removes_the_suite_run_a_killed_flow_left_behind_before_its_own_run(flow, captured_at, stopped):
    flow.arrange(Suite(fate="is killed"))
    assert flow.run() == BLOCKED(suites=1)
    at_the_slot_wait, at_the_spawn = json.loads(flow.slot_waits[0].record), json.loads(flow.spawn_records[0])
    checkout = Path(at_the_slot_wait["checkout"])
    assert at_the_slot_wait == {"commit": flow.repo.measured, "checkout": str(checkout)}
    assert at_the_spawn == {
        **at_the_slot_wait,
        "pid": FIRST_SUITE_PID,
        "process_start_time": f"start-{FIRST_SUITE_PID}",
    }
    assert (checkout.name, checkout.parent.parent) == ("checkout", Path(tempfile.gettempdir()))
    record = flow.slot_waits[0].record if captured_at == "slot wait" else flow.spawn_records[0]
    left = flow.leave_behind(record, str(flow.suite_record))
    events_before = len(flow.spawns.events)
    flow.arrange(PASSES)

    assert flow.run() == GRANTED(suites=1, rows=(PASSED_ROW,))
    own_slot_wait = flow.slot_waits[1]
    assert left.parent.name not in own_slot_wait.temp_names
    assert json.loads(own_slot_wait.record)["checkout"] != str(left)
    assert flow.spawns.events[events_before:] == ["suite", *stopped, f"spawn {FIRST_SUITE_PID + 1}"]


@pytest.mark.parametrize(
    ("rerun", "expected"), [(PASSING, FLAKY_PASS), (FAILING, FAILED_RERUN)], ids=["passing", "failing"]
)
def test_every_id_rerun_runs_in_its_own_clean_checkout_of_the_measured_commit(flow, rerun, expected):
    flow.arrange(FAILS_ONE, rerun)

    assert flow.run() == expected
    calls = flow.session.calls
    temp_root = Path(tempfile.gettempdir())
    checkouts = [Path(call.directory) for call in calls]
    records = [Path(call.record or "") for call in calls]
    assert {(call.head, call.uncommitted, call.registered_worktree) for call in calls} == {
        (flow.repo.measured, "", True)
    }
    assert {(checkout.name, checkout.parent.parent) for checkout in checkouts} == {("checkout", temp_root)}
    assert {record.parent.parent for record in records} == {temp_root}
    assert (len(set(checkouts)), len(set(records))) == (len(calls), len(calls))
    assert _git(flow.host, "rev-parse", "HEAD") != flow.repo.measured
    assert not any(path.parent.exists() for path in (*checkouts, *records))
    assert _git(flow.host, "worktree", "list", "--porcelain").count("worktree ") == 1


AFTER_A_PASS, AFTER_A_FAILED_RERUN = "suite-passes", "one-failure-fails-the-re-run"
IN_THE_FLOW_WORKTREE = {"foreground_suites": 1, "rows": (PASSED_ROW,)}
HEAD_MOVES = {
    "source-change-then-a-passing-suite": (
        AFTER_A_PASS,
        "source file changed",
        PASSES,
        GRANTED(**IN_THE_FLOW_WORKTREE),
    ),
    "source-change-then-a-failing-suite": (
        AFTER_A_PASS,
        "source file changed",
        FAILS_ONE,
        BLOCKED_BY_IDS(reruns=2, **IN_THE_FLOW_WORKTREE),
    ),
    "rename-then-a-passing-suite": (
        AFTER_A_PASS,
        "moved into a bookkeeping directory",
        PASSES,
        GRANTED(**IN_THE_FLOW_WORKTREE),
    ),
    "rename-then-a-failing-suite": (
        AFTER_A_PASS,
        "moved into a bookkeeping directory",
        FAILS_ONE,
        BLOCKED_BY_IDS(reruns=2, **IN_THE_FLOW_WORKTREE),
    ),
    "rename-after-a-failed-re-run-then-a-passing-suite": (
        AFTER_A_FAILED_RERUN,
        "moved into a bookkeeping directory",
        PASSES,
        GRANTED(foreground_suites=1, rows=FAILED_RERUN.rows),
    ),
    "bookkeeping-only-after-a-pass": (AFTER_A_PASS, "bookkeeping only", FAILS_ONE, GRANTED(rows=(PASSED_ROW,))),
    "bookkeeping-only-after-a-failed-re-run": (
        AFTER_A_FAILED_RERUN,
        "bookkeeping only",
        PASSES,
        BLOCKED(rows=FAILED_RERUN.rows),
    ),
}


@pytest.mark.parametrize(("first", "change", "suite", "expected"), list(HEAD_MOVES.values()), ids=list(HEAD_MOVES))
def test_a_recorded_result_decides_only_for_a_head_with_the_same_code_state(flow, first, change, suite, expected):
    assert flow.judged(FIRST_RUNS[first]) == FIRST_RUNS[first].expected
    background_reruns = len(flow.session.calls)
    flow.move_head(change)
    flow.arrange(suite, FAILING)

    assert flow.run() == expected
    assert flow.foreground_suites == [(str(flow.host), {})] * expected.foreground_suites
    flow_worktree_reruns = flow.session.calls[background_reruns:]
    assert {(call.directory, call.record) for call in flow_worktree_reruns} <= {(str(flow.host), None)}


TARGETED_RUNS = [(PASSES, GRANTED(foreground_suites=1)), (FAILS_ONE, BLOCKED_BY_IDS(foreground_suites=1, reruns=2))]


@pytest.mark.parametrize(("suite", "expected"), TARGETED_RUNS, ids=["suite-passes", "suite-fails"])
def test_targeted_review_tests_after_a_deferred_stage_3_still_need_the_full_suite(flow, suite, expected):
    flow.arrange(suite, FAILING)

    assert flow.run("--targeted-review-tests") == expected
    assert flow.foreground_suites == [(str(flow.host), {})]
    assert flow.spawns.spawned() == []


SECOND_ITERATIONS = {
    "suite-passes": (PASSES, PASSING, GRANTED(suites=1, findings=(REVIEWER_FINDING,), rows=(PASSED_ROW,))),
    "passes-every-re-run": (
        FAILS_ONE,
        PASSING,
        GRANTED(suites=1, reruns=3, findings=(REVIEWER_FINDING,), rows=FLAKY_PASS.rows),
    ),
    "fails-the-re-run": (
        FAILS_ONE,
        FAILING,
        Seen(1, 0, "failed", 1, 2, findings=(REVIEWER_FINDING, IDS_FINDING, SUITE_FINDING), rows=FAILED_RERUN.rows),
    ),
}


@pytest.mark.parametrize(("suite", "rerun", "expected"), list(SECOND_ITERATIONS.values()), ids=list(SECOND_ITERATIONS))
def test_a_second_review_iteration_gets_the_same_answer_without_a_second_suite(flow, suite, rerun, expected):
    flow.agents.objecting_reviews = 1
    flow.agents.rejecting_resolver_passes = 1
    flow.arrange(suite, rerun)

    assert flow.run() == expected
    assert flow.agents.reviews == 2


def keys(names: str) -> frozenset[str]:
    return frozenset(names.split())


ACTION_KEYS = "action action_id category created_at entry_type execution_id outcome target"
REVIEW_ACTION_KEYS = f"{ACTION_KEYS} action_origin labels review_iteration"
FINDING_KEYS = f"{REVIEW_ACTION_KEYS} error_context review_finding_ids review_severity"
SWITCH_OFF_ROW_KEYS = {
    keys(
        f"{ACTION_KEYS} action_origin base_check branch classification environment error_context event_type"
        " failing_test_ids failure_signature head_sha iteration model_tier run_id stage test_excerpts"
    ),
    keys(f"{FINDING_KEYS} review_convergence test_mode test_seconds"),
    keys(f"{FINDING_KEYS} review_agent review_counts review_model review_reviewer_index review_status review_verdict"),
    keys(FINDING_KEYS),
    keys(f"{REVIEW_ACTION_KEYS} test_mode test_run_source test_seconds"),
    keys(
        "agent agent_version ci_checks_summary created_at entry_type execution_branch execution_id max_iterations"
        " model plan_branch review_post_withheld status summary total_iterations trailers"
    ),
    keys(f"{ACTION_KEYS} context_fingerprint error_context labels verdict"),
}
SWITCH_OFF_CHECKPOINT_KEYS = keys("completed_stages context current_stage intent_slug schema_version timestamp")
SWITCH_OFF_CONTEXT_KEYS = keys(
    "agent allow_overlap amendment_superseded_execution auto_calibrate background_test_measurement calibrated_branch"
    " carried_review_findings closing_issue dry_run execution_branch intent_branch intent_data logs"
    " max_review_iterations mitm_web model plan_branch proxy_attach replan_attempts review_ensemble_size"
    " review_iterations_done review_scope_paths review_state schema_version skip_calibrate skip_push stage_results"
    " step_timings superseded_pull_requests target_worktree targeted_execute_tests targeted_review_tests token_reduce"
    " token_usage"
)


def test_without_the_switch_the_review_measures_in_the_flow_worktree_and_writes_the_rows_of_before(flow):
    flow.hosting.stale_head = flow.repo.measured
    recorded_before = flow.ledger_rows()

    assert flow.judged(FIRST_RUNS["one-failure-fails-the-re-run"], switch=False) == BLOCKED_BY_IDS(
        foreground_suites=1, reruns=2
    )
    reruns = flow.session.calls
    assert (flow.spawns.events, flow.slot_waits, flow.session.checkout_records) == ([], [], [])
    assert [(call.directory, call.record) for call in reruns] == [(str(flow.host), None)] * 2
    assert [name for call in reruns for name in call.temp_names if name.startswith("holon-background")] == []
    assert {frozenset(row) for row in flow.ledger_rows() if row not in recorded_before} == SWITCH_OFF_ROW_KEYS
    checkpoint = flow.checkpoint()
    assert (keys(" ".join(checkpoint)), keys(" ".join(checkpoint["context"]))) == (
        SWITCH_OFF_CHECKPOINT_KEYS,
        SWITCH_OFF_CONTEXT_KEYS,
    )
    assert checkpoint["context"]["background_test_measurement"] is False
    assert flow.judged(FIRST_RUNS["suite-passes"], switch=False) == GRANTED(foreground_suites=1)
