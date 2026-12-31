from __future__ import annotations

import json
import os
import subprocess
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import run_review_loop
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.github.ci_failure_detail import _job_failure_detail
from sandbox_executor.flow.review import (
    ci_noise_rerun,
    loop_iteration,
    loop_resolver_step,
    timing_gate_block,
    timing_gate_touch,
)
from sandbox_executor.flow.review.approval_gates import DiffGate, mark_pipeline_red, pipeline_gate_of, record_diff_gate
from sandbox_executor.flow.review.ci_failure_routing import (
    BLOCK,
    MAIN_BASELINE,
    NOISE_TIMING,
    RERUN,
    RESOLVE,
    FailedRun,
    _last_routing,
    _ReasonedBlock,
    _reruns_spent,
    baseline_block_of,
    record_routing,
    retire_baseline_block,
)
from sandbox_executor.flow.review.consensus_withdrawal import withdraw_consensus
from sandbox_executor.flow.review.main_baseline_guard import BaselineSeams
from sandbox_executor.flow.review.timing_gate_touch import (
    _block_of_job,
    _GateOutput,
    _GateReaders,
    _gh_reader,
    _parse_gate_output,
    _timed_jobs,
    _UnreadableError,
)
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.review_target import ReviewTarget

from scripts import check_ci_runtime_budget, ci_timing_gate
from tests.ci_timing_fixtures import (
    GITHUB_RUN_VARIABLES,
    fake_fetcher,
    fixed_clock,
    gate_args,
    unit_timing_record,
    write_junit,
)
from tests.flow.github.fake_github import ci_check_row
from tests.flow.helpers import _git
from tests.review_fakes import FakeEnsemble, clean_reviewer, objecting_reviewer
from tests.review_loop_stubs import _LoopStubs

RUN_ID = "77"
JOB = "Canary guard (ubuntu-latest)"
ROLLUP = "unit (ubuntu-latest)"
GATE_COMMAND = 'python3 scripts/ci_timing_gate.py "$TIMING_MODE" \\'
BUDGET_COMMAND = 'python3 "${GITHUB_WORKSPACE}/scripts/check_ci_runtime_budget.py" \\'
WORKFLOW_PATH = ".github/workflows/bench.yml"
WORKFLOW = """name: Bench
on: pull_request
jobs:
  guard:
    # why: the matrix value is appended to the name
    name: Canary guard
    strategy:
      matrix:
        os: [ubuntu-latest]
    steps:
      - name: Run guard
        run: |
          uv run pytest pkg/tests/test_guard.py::TestGuard -q

      - name: Timing gate
        run: python3 scripts/ci_timing_gate.py record
  unit-shard:
    name: unit-shard (${{ matrix.os }}, shard ${{ matrix.shard }} of 2)
    steps:
      - run: make unit
  unit:
    name: unit (ubuntu-latest)
    needs: unit-shard
"""
GUARD_TEST = "pkg/tests/test_guard.py"
HELPERS = "pkg/tests/helpers.py"
INDIRECT_HELPER = "pkg/tests/clocks.py"
CONFTEST = "pkg/tests/conftest.py"
CONFTEST_HELPER = "pkg/tests/fixtures_for_all.py"
NEIGHBOURING_CONFTEST = "pkg/tests/cli/conftest.py"
GROWN_TEST = "pkg/tests/unit/test_slow.py"
CONFTEST_OF_GROWN_TEST = "pkg/tests/unit/conftest.py"
OWN = "pkg/src/app.py"
TARGET_FILES = {
    WORKFLOW_PATH: WORKFLOW,
    "scripts/ci_timing_noise.py": "LIMIT = 1\n",
    GUARD_TEST: "from tests.helpers import start\nfrom src.app import run\n",
    HELPERS: "from tests.clocks import now\ndef start(): ...\n",
    INDIRECT_HELPER: "def now(): ...\n",
    CONFTEST: "from tests.fixtures_for_all import repo\n",
    CONFTEST_HELPER: "def repo(): ...\n",
    "pkg/tests/__init__.py": "from tests.package_setup import prepare\n",
    "pkg/tests/package_setup.py": "def prepare(): ...\n",
    NEIGHBOURING_CONFTEST: "A = 1\n",
    "pkg/tests/cli/__init__.py": "A = 1\n",
    CONFTEST_OF_GROWN_TEST: "A = 1\n",
    ".github/actions/ci-timing-gate/action.yml": "name: Gate\n",
    "scripts/check_ci_runtime_budget.py": "LIMIT = 1\n",
    GROWN_TEST: "A = 1\n",
    "pkg/tests/test_other.py": "A = 1\n",
    "pkg/tests/unit/test_slow_too.py": "A = 1\n",
    OWN: "def run(): ...\n",
}
TOUCHING_PATHS = {
    "workflow": WORKFLOW_PATH,
    "gate-script": "scripts/ci_timing_noise.py",
    "named-test": GUARD_TEST,
    "imported-module": HELPERS,
    "grown-test": GROWN_TEST,
    "conftest": CONFTEST,
    "indirect-helper": INDIRECT_HELPER,
    "conftest-helper": CONFTEST_HELPER,
    "package": "pkg/tests/__init__.py",
    "package-helper": "pkg/tests/package_setup.py",
    "gate-action": ".github/actions/ci-timing-gate/action.yml",
    "budget-script": "scripts/check_ci_runtime_budget.py",
}
TIMING_RUN = FailedRun(JOB, RUN_ID, "failure")
OFFENDER = "`tests.unit.test_slow.TestSlow::test_x` 1.0 s -> 400.0 s"


def relative_error(seconds: int, offenders: str = OFFENDER) -> str:
    return (
        f"##[error]Timing regression: suite test time was {seconds} s against a baseline median of 800 s over 5 main "
        f"runs (tolerance 50%, minimum delta 60 s). Speed the job up. Offenders: {offenders}."
    )


def job_log(*output: str, command: str = GATE_COMMAND, job: str = JOB) -> str:
    lines = [
        "##[group]Run uv run pytest",
        "##[endgroup]",
        "##[error]Timing regression: job took 9 s against a baseline median of 1 s over 5 main runs "
        "(tolerance 1%, minimum delta 1 s) `tests.test_other::test_prints_a_gate_line`",
        f"##[group]Run {command}",
        "##[endgroup]",
        *output,
        "##[error]Process completed with exit code 1.",
        "Post job cleanup.",
    ]
    return "".join(f"{job}\tUNKNOWN STEP\t2026-12-30T07:51:02.2598379Z {line}\n" for line in lines)


def red_job(name: str = JOB, job_id: int = 1, steps: tuple[str, ...] = ("Timing gate",)) -> dict[str, Any]:
    failed = [{"name": step, "conclusion": "failure"} for step in steps]
    return {
        "name": name,
        "databaseId": job_id,
        "conclusion": "failure",
        "steps": [{"name": "Set up job", "conclusion": "success"}, *failed],
    }


@dataclass
class TimedRunOnGitHub:
    jobs: dict[int, list[dict[str, Any]]] = field(default_factory=lambda: {1: [red_job()], 2: [red_job(job_id=2)]})
    logs: dict[str, str] = field(
        default_factory=lambda: {"1": job_log(relative_error(1380)), "2": job_log(relative_error(1328))}
    )
    path: str = WORKFLOW_PATH
    failing: dict[str, int] = field(default_factory=dict)
    calls: list[list[str]] = field(default_factory=list)

    @staticmethod
    def kind(args: list[str]) -> str:
        return "run" if args[0] == "api" else "jobs" if "--json" in args else "log"

    def _answer(self, kind: str, args: list[str]) -> str | None:
        if kind == "run":
            assert args == ["api", f"repos/{{owner}}/{{repo}}/actions/runs/{RUN_ID}"]
            return json.dumps({"path": self.path, "run_attempt": max(self.jobs)})
        assert args[:3] == ["run", "view", RUN_ID]
        attempt = int(args[args.index("--attempt") + 1])
        if kind == "jobs":
            return json.dumps({"jobs": self.jobs[attempt]})
        job_id = args[args.index("--job") + 1]
        assert job_id in {str(job["databaseId"]) for job in self.jobs[attempt]}
        return self.logs.get(job_id)

    def __call__(self, args: list[str]) -> str | None:
        self.calls.append(args)
        kind = self.kind(args)
        if self.failing.get(kind, 0) > 0:
            self.failing[kind] -= 1
            return None
        return self._answer(kind, args)

    @property
    def reads(self) -> Counter[str]:
        return Counter(map(self.kind, self.calls))


def commit_files(repo: Path, files: dict[str, str], message: str) -> str:
    for name, body in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(body, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def branch_changing(repo: Path, *paths: str) -> tuple[FlowContext, str]:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    target = commit_files(repo, TARGET_FILES, "target")
    _git(repo, "update-ref", "refs/remotes/origin/main", target)
    _git(repo, "checkout", "-q", "-b", "feature")
    head = commit_files(repo, {path: f"{TARGET_FILES[path]}# changed\n" for path in paths}, "own change")
    (repo / "holon-knowledge" / "ledger").mkdir(parents=True)
    context = FlowContext(repo_dir=str(repo), execution_branch="I-1-x/P-1-A/E-1-A/_", agent="a", model="m")
    return context, head


@pytest.fixture(autouse=True)
def _without_github_run_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in GITHUB_RUN_VARIABLES:
        monkeypatch.delenv(name, raising=False)


def _gate_message(capsys: pytest.CaptureFixture[str], *args: str, seconds: float, baseline: Any) -> str:
    assert ci_timing_gate.main([*args], clock=fixed_clock(seconds), fetcher=fake_fetcher([baseline] * 5)) == 1
    return capsys.readouterr().out


@pytest.mark.parametrize("runner_spelling", [False, True], ids=["as-printed", "as-shown-by-the-runner"])
def test_the_messages_of_the_real_gate_give_time_and_limit(
    capsys: pytest.CaptureFixture[str], runner_spelling: bool
) -> None:
    baseline = unit_timing_record(duration=100.0)
    messages = {
        (260.0, 220.0): _gate_message(capsys, *gate_args("compare"), seconds=260.0, baseline=baseline),
        (682.0, 600.0): _gate_message(capsys, *gate_args("record"), seconds=682.0, baseline=baseline),
    }
    for (seconds, limit), printed in messages.items():
        shown = printed.replace("::error::", "##[error]") if runner_spelling else printed
        assert _parse_gate_output(job_log(*shown.splitlines())) == _GateOutput(seconds, limit, frozenset())


def test_the_real_gate_names_the_grown_and_the_new_tests(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    before = {f"tests.quick::test_{index}": 1.0 for index in range(25)}
    now = {**before, "tests.quick::test_3": 90.0, "tests.added.TestAdded::test_new": 200.0}
    write_junit(tmp_path / "unit.xml", now)
    printed = _gate_message(
        capsys,
        *gate_args("compare", "--junit", str(tmp_path / "unit.xml")),
        seconds=400.0,
        baseline=unit_timing_record(duration=100.0, tests=before),
    )
    assert "`tests.added.TestAdded::test_new` new ->" in printed
    output = _parse_gate_output(job_log(*printed.splitlines()))
    assert output is not None and output.test_classes == {"tests.quick", "tests.added.TestAdded"}


def test_the_message_of_the_real_runtime_budget_gives_time_and_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(check_ci_runtime_budget.time, "time", lambda: 1_000_312.4)
    assert check_ci_runtime_budget.main(["--start-epoch", "1000000"]) == 1
    printed = capsys.readouterr().out.splitlines()
    assert _parse_gate_output(job_log(*printed, command=BUDGET_COMMAND)) == _GateOutput(312.4, 300.0, frozenset())


@pytest.mark.parametrize(
    "log",
    [
        "",
        job_log("no verdict"),
        job_log(relative_error(9).replace("##[error]", "##[warning]")),
        job_log(relative_error(9), command="make unit"),
    ],
    ids=["empty", "no-message", "only-a-warning", "not-the-gate-step"],
)
def test_a_log_without_a_verdict_of_the_gate_is_not_readable(log: str) -> None:
    assert _parse_gate_output(log) is None


@pytest.mark.parametrize(
    ("workflow", "shown_name", "own_words"),
    [
        ("test-unit.yml", "unit (macos-latest, shard 1 of 2)", "macos"),
        ("test-unit.yml", "unit-shard (ubuntu-latest, shard 1 of 3)", "matrix.shard"),
        ("test-stress.yml", "Hermetic canary guard (ubuntu-latest)", "test_sandbox_hermetic_guard.py"),
        ("test-stress.yml", "Workspace survival shard (ubuntu-latest, shard 2 of 2)", "test_workspace_survival_stress"),
        ("test-hygiene.yml", "hygiene (ubuntu-latest)", "ci-timing-gate"),
        ("docker-build.yml", "build", "docker"),
    ],
)
def test_the_job_names_of_the_real_workflows_lead_to_their_job(workflow: str, shown_name: str, own_words: str) -> None:
    workflows = Path(__file__).resolve().parents[5] / ".github" / "workflows"
    block = _block_of_job((workflows / workflow).read_text(encoding="utf-8"), shown_name)
    assert block is not None and own_words in block


@pytest.mark.parametrize(
    ("workflow", "shown_name"),
    [
        (WORKFLOW, "Canary"),
        (
            WORKFLOW.replace("name: unit (ubuntu-latest)", "name: unit-shard (a, shard 1 of 2)"),
            "unit-shard (a, shard 1 of 2)",
        ),
        (WORKFLOW.replace("name: unit (ubuntu-latest)", "name: >-\n      Canary"), JOB),
        (WORKFLOW.replace("name: unit (ubuntu-latest)", "name: unit\n      (ubuntu-latest)"), JOB),
        (WORKFLOW.replace("  unit:\n", "  unit: &unit\n"), JOB),
        ("on: push\n", JOB),
    ],
    ids=["no-match", "two-matches", "block-scalar", "two-lines", "anchor", "no-jobs"],
)
def test_a_job_without_exactly_one_readable_name_is_not_found(workflow: str, shown_name: str) -> None:
    assert _block_of_job(workflow, shown_name) is None


@pytest.mark.parametrize("path", TOUCHING_PATHS.values(), ids=TOUCHING_PATHS.keys())
def test_each_listed_kind_of_change_touches_the_job(tmp_path: Path, path: str) -> None:
    context, head = branch_changing(tmp_path, OWN, path)
    [job] = _timed_jobs(context, head, [TIMING_RUN], _GateReaders(TimedRunOnGitHub()))
    assert not job.untouched


def test_any_other_change_leaves_the_job_untouched_and_both_runs_are_read(tmp_path: Path) -> None:
    others = ("pkg/tests/test_other.py", "pkg/tests/unit/test_slow_too.py", NEIGHBOURING_CONFTEST)
    context, head = branch_changing(tmp_path, OWN, "pkg/tests/cli/__init__.py", *others)
    github = TimedRunOnGitHub(path=f"{WORKFLOW_PATH}@refs/pull/5/merge")
    [job] = _timed_jobs(context, head, [TIMING_RUN], _GateReaders(github))
    classes = frozenset({"tests.unit.test_slow.TestSlow"})
    assert (job.job, job.run_id, job.untouched) == (JOB, RUN_ID, True)
    assert (job.newest, job.earlier) == (_GateOutput(1328, 1200, classes), _GateOutput(1380, 1200, classes))
    assert github.reads == {"run": 1, "jobs": 2, "log": 2}


def _is_untouched(context: FlowContext, head: str, unread: str = "") -> bool:
    readers = _GateReaders(TimedRunOnGitHub())
    source_at = readers.source_at
    readers = replace(readers, source_at=lambda *args: None if args[-1] == unread else source_at(*args))
    [job] = _timed_jobs(context, head, [TIMING_RUN], readers)
    return job.untouched


def test_helpers_that_import_each_other_end_the_walk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(TARGET_FILES, INDIRECT_HELPER, "from tests.helpers import start\n")
    assert _is_untouched(*branch_changing(tmp_path / "other", OWN))
    assert not _is_untouched(*branch_changing(tmp_path / "helper", INDIRECT_HELPER))


def test_a_deleted_indirect_helper_touches_the_job(tmp_path: Path) -> None:
    context, _ = branch_changing(tmp_path, OWN)
    (tmp_path / INDIRECT_HELPER).unlink()
    assert not _is_untouched(context, commit_files(tmp_path, {}, "delete the helper"))


@pytest.mark.parametrize("unread", [HELPERS, INDIRECT_HELPER, CONFTEST])
def test_an_unread_helper_counts_only_when_no_other_loaded_file_changed(tmp_path: Path, unread: str) -> None:
    changed = CONFTEST if unread == HELPERS else HELPERS
    assert not _is_untouched(*branch_changing(tmp_path / "changed", OWN, changed), unread)
    with pytest.raises(_UnreadableError, match=r"^the workflow of the job$"):
        _is_untouched(*branch_changing(tmp_path / "unchanged", OWN), unread)


NAMED_TEST_COMMAND = "uv run pytest pkg/tests/test_guard.py::TestGuard -q"


@pytest.mark.parametrize(
    ("command", "changed", "untouched"),
    [
        ("uv run pytest -q @shard-files.txt", NEIGHBOURING_CONFTEST, False),
        ("uv run pytest -q @shard-files.txt", CONFTEST_HELPER, True),
        ("make images", CONFTEST, True),
    ],
    ids=["pytest-and-a-conftest", "pytest-and-a-helper-of-a-conftest", "no-pytest"],
)
def test_a_job_that_names_no_test_file_is_touched_by_every_conftest_when_it_runs_pytest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, changed: str, untouched: bool
) -> None:
    monkeypatch.setitem(TARGET_FILES, WORKFLOW_PATH, WORKFLOW.replace(NAMED_TEST_COMMAND, command))
    context, head = branch_changing(tmp_path, OWN, changed)
    unnamed = job_log(relative_error(1328, "none"))
    readers = _GateReaders(TimedRunOnGitHub(logs={"1": unnamed, "2": unnamed}))
    [job] = _timed_jobs(context, head, [TIMING_RUN], readers)
    assert job.untouched is untouched


@pytest.mark.parametrize(
    ("conftest", "untouched"),
    [(CONFTEST_OF_GROWN_TEST, False), (CONFTEST, False), ("conftest.py", False), (NEIGHBOURING_CONFTEST, True)],
)
def test_a_conftest_that_applies_to_a_test_the_gate_names_touches_the_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, conftest: str, untouched: bool
) -> None:
    monkeypatch.setitem(TARGET_FILES, WORKFLOW_PATH, WORKFLOW.replace(NAMED_TEST_COMMAND, "make unit"))
    monkeypatch.setitem(TARGET_FILES, "conftest.py", "A = 1\n")
    assert _is_untouched(*branch_changing(tmp_path, OWN, conftest)) is untouched


def test_a_test_only_the_earlier_run_names_is_touched_too(tmp_path: Path) -> None:
    context, head = branch_changing(tmp_path, "pkg/tests/test_other.py")
    named = relative_error(1380, "`tests.test_other::test_y` new -> 300.0 s")
    github = TimedRunOnGitHub(logs={"1": job_log(named), "2": job_log(relative_error(1328))})
    [job] = _timed_jobs(context, head, [TIMING_RUN], _GateReaders(github))
    assert not job.untouched


def test_an_earlier_run_that_cannot_be_read_ends_the_reading(tmp_path: Path) -> None:
    context, head = branch_changing(tmp_path, OWN)
    github = TimedRunOnGitHub(logs={"1": job_log("cut off"), "2": job_log(relative_error(1328))})
    with pytest.raises(_UnreadableError, match=r"^the gate output$"):
        _timed_jobs(context, head, [TIMING_RUN], _GateReaders(github))
    assert github.reads["log"] == 3


def test_a_job_that_ran_only_once_has_no_earlier_time(tmp_path: Path) -> None:
    context, head = branch_changing(tmp_path, OWN)
    [job] = _timed_jobs(context, head, [TIMING_RUN], _GateReaders(TimedRunOnGitHub(jobs={1: [red_job()]})))
    assert job.untouched and job.newest is not None and job.earlier is None


def test_each_red_shard_behind_a_rollup_is_judged_alone(tmp_path: Path) -> None:
    context, head = branch_changing(tmp_path, OWN)
    shards = [red_job(f"unit-shard (ubuntu-latest, shard {n} of 2)", n) for n in (1, 2)]
    shards[1] = {**shards[1], "steps": [{"name": "Run unit tests", "conclusion": "failure"}]}
    jobs = [*shards, red_job(ROLLUP, 9, ("Verify shard roll-up",))]
    github = TimedRunOnGitHub(jobs={1: jobs, 2: jobs}, logs={"1": job_log(relative_error(1328))})
    judged = _timed_jobs(context, head, [replace(TIMING_RUN, name=ROLLUP)], _GateReaders(github))
    assert [(job.check, job.job, job.untouched) for job in judged] == [
        (ROLLUP, "unit-shard (ubuntu-latest, shard 1 of 2)", True),
        (ROLLUP, "unit-shard (ubuntu-latest, shard 2 of 2)", False),
    ]


@pytest.mark.parametrize(
    ("kind", "missing"),
    [("run", "the workflow of the job"), ("jobs", "the test result"), ("log", "the gate output")],
)
def test_an_unreadable_answer_is_read_twice_and_then_named(tmp_path: Path, kind: str, missing: str) -> None:
    context, head = branch_changing(tmp_path, OWN)
    once = TimedRunOnGitHub(failing={kind: 1})
    [job] = _timed_jobs(context, head, [TIMING_RUN], _GateReaders(once))
    assert job.untouched and job.earlier is not None
    never = TimedRunOnGitHub(failing={kind: 9})
    with pytest.raises(_UnreadableError, match=f"^{missing}$"):
        _timed_jobs(context, head, [TIMING_RUN], _GateReaders(never))
    assert never.reads[kind] == 2


def test_unknown_changes_of_the_branch_end_the_reading_before_github_is_asked(tmp_path: Path) -> None:
    context, head = branch_changing(tmp_path, OWN)
    _git(tmp_path, "update-ref", "-d", "refs/remotes/origin/main")
    github, tries = TimedRunOnGitHub(), []
    readers = _GateReaders(github)
    counted = replace(readers, branch_changes=lambda *args: tries.append(args) or readers.branch_changes(*args))
    with pytest.raises(_UnreadableError, match=r"^the changes of the branch$"):
        _timed_jobs(context, head, [TIMING_RUN], counted)
    assert len(tries) == 2 and github.calls == []


@pytest.mark.parametrize("path", ["", "../secret.yml", ".github/workflows/unknown.yml", "dynamic/codeql"])
def test_a_workflow_path_outside_the_tracked_workflows_is_not_read(tmp_path: Path, path: str) -> None:
    context, head = branch_changing(tmp_path, OWN)
    with pytest.raises(_UnreadableError, match="the workflow of the job"):
        _timed_jobs(context, head, [TIMING_RUN], _GateReaders(TimedRunOnGitHub(path=path)))
    with pytest.raises(_UnreadableError, match="the workflow of the job"):
        _timed_jobs(context, head, [replace(TIMING_RUN, run_id=None)], _GateReaders(TimedRunOnGitHub()))


GH_STUB = """#!/bin/sh
here="$(dirname "$0")"
printf '%s|%s|%s\\n' "$HTTPS_PROXY" "$DOCKER_CLI_HINTS" "$*" >> "$here/seen"
case "$*" in
  api*) cat "$here/run.json" ;;
  *--json*) cat "$here/jobs.json" ;;
  *) cat "$here/job.log" ;;
esac
"""


def test_the_default_readers_start_gh_under_the_proxy_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    context, head = branch_changing(tmp_path / "repo", OWN)
    stub_dir = tmp_path / "bin"
    answers = {
        "gh": GH_STUB,
        "run.json": json.dumps({"path": WORKFLOW_PATH, "run_attempt": 2}),
        "jobs.json": json.dumps({"jobs": [red_job(job_id=2)]}),
        "job.log": job_log(relative_error(1328)),
    }
    stub_dir.mkdir()
    for name, text in answers.items():
        (stub_dir / name).write_text(text, encoding="utf-8")
    (stub_dir / "gh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{stub_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    readers = _GateReaders(_gh_reader(context.target_worktree, {"HTTPS_PROXY": "http://proxy.invalid:3128"}))
    [job] = _timed_jobs(context, head, [TIMING_RUN], readers)
    assert job.untouched and job.earlier is not None
    seen = (stub_dir / "seen").read_text(encoding="utf-8").splitlines()
    assert len(seen) == 5 and all(line.startswith("http://proxy.invalid:3128|false|") for line in seen)


def test_a_missing_gh_is_an_unreadable_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(["gh"], 30)

    context, head = branch_changing(tmp_path, OWN)
    readers = _GateReaders(_gh_reader(context.target_worktree, {}))
    monkeypatch.setattr(type(timing_gate_touch._run_gh), "__call__", refuse)
    with pytest.raises(_UnreadableError, match="the workflow of the job"):
        _timed_jobs(context, head, [TIMING_RUN], readers)


HEAD = "a" * 40
SLOW_RUNNER = "the runner was slow"


def _plain_context(tmp_path: Path) -> FlowContext:
    (tmp_path / "holon-knowledge" / "ledger").mkdir(parents=True, exist_ok=True)
    context = FlowContext(repo_dir=str(tmp_path), execution_branch="I-1-x/P-1-A/E-1-A/_", agent="a", model="m")
    mark_pipeline_red(context, HEAD, [{"run_id": RUN_ID}])
    return context


def _routings(context: FlowContext) -> list[dict[str, Any]]:
    rows = read_merged_rows(str(Path(context.target_worktree) / "holon-knowledge" / "ledger" / "executions.jsonl"))
    return [row["ci_failure_routing"] for row in rows if "ci_failure_routing" in row]


def _stop(context: FlowContext, reason: str) -> None:
    if reason == MAIN_BASELINE:
        record_routing(context, HEAD, MAIN_BASELINE, BLOCK, [TIMING_RUN])
    else:
        record_routing(context, HEAD, NOISE_TIMING, _ReasonedBlock(reason), [TIMING_RUN])


def test_a_stop_carries_its_own_reason_through_the_checkpoint_until_it_is_judged_anew(tmp_path: Path) -> None:
    context = _plain_context(tmp_path)
    assert baseline_block_of(context, HEAD) is None
    _stop(context, SLOW_RUNNER)
    restored = FlowContext.from_dict(json.loads(json.dumps(context.to_dict())))
    assert baseline_block_of(restored, HEAD) == {"head_sha": HEAD, "finding_ids": [], "reason": SLOW_RUNNER}
    gate = pipeline_gate_of(restored)
    assert gate is not None and gate.classification == NOISE_TIMING
    assert baseline_block_of(restored, "b" * 40) is None
    retire_baseline_block(restored)
    assert baseline_block_of(restored, HEAD) is None and _last_routing(restored) is None


def test_a_stop_without_a_recorded_reason_is_the_one_of_the_target_branch(tmp_path: Path) -> None:
    context = _plain_context(tmp_path)
    _stop(context, MAIN_BASELINE)
    _stop(context, SLOW_RUNNER)
    of_target, of_runner = _routings(context)
    assert "reason" not in of_target and of_runner["reason"] == SLOW_RUNNER
    assert of_target.keys() | {"reason"} == of_runner.keys()
    _stop(context, MAIN_BASELINE)
    block = baseline_block_of(context, HEAD)
    assert block is not None and block["reason"] == MAIN_BASELINE


@pytest.mark.parametrize(
    ("reason", "said"),
    [
        (MAIN_BASELINE, "is inherited from the target branch (main-baseline-failing)."),
        (SLOW_RUNNER, f"the flow stopped on the CI failure of {HEAD}: {SLOW_RUNNER}"),
    ],
)
def test_a_consensus_kept_on_a_stop_names_the_recorded_reason(tmp_path: Path, reason: str, said: str) -> None:
    context = _plain_context(tmp_path)
    record_diff_gate(context, DiffGate(True, HEAD))
    _stop(context, reason)
    kept = withdraw_consensus(context, {"head_sha": HEAD, "runs": []})
    assert kept["withdrawn"] is False
    assert kept["reason"] == kept["comment"]["reason"] == reason
    assert said in context.logs[-1]
    assert ("inherited" in context.logs[-1]) is (reason == MAIN_BASELINE)


DOCS = "docs (ubuntu-latest)"
DOCS_JOB = red_job(DOCS, 8, ("Build docs",))
STOP = [(NOISE_TIMING, RERUN), (NOISE_TIMING, BLOCK)]
RESOLVED = [(NOISE_TIMING, RERUN), (NOISE_TIMING, RESOLVE)]


def _failed_checks(*names: str) -> list[dict[str, Any]]:
    return [ci_check_row(name, "78" if name == DOCS else RUN_ID, "fail") for name in names]


@dataclass
class _Review:
    context: FlowContext
    head: str
    github: TimedRunOnGitHub = field(default_factory=TimedRunOnGitHub)
    checks: list[dict[str, Any]] = field(default_factory=lambda: _failed_checks(JOB))
    baseline: BaselineSeams = field(default_factory=lambda: BaselineSeams(target_head=lambda: None))
    rerun_ok: bool = True
    ensemble: FakeEnsemble = field(default_factory=FakeEnsemble)
    unread_after_rerun: int = 0
    result: dict[str, Any] = field(default_factory=dict)
    handed_over: list[list[Any]] = field(default_factory=list)
    reruns: list[str] = field(default_factory=list)

    def _resolve(self, target: Any, findings: Any, **_rest: Any) -> dict[str, Any]:
        self.handed_over.append(list(findings))
        return {"dispositions": [], "head_sha": target.head_sha, "pushed": False}

    def run(self, monkeypatch: pytest.MonkeyPatch) -> _Review:
        now = [0.0]

        def sleep(seconds: float) -> None:
            now[0] += seconds

        def detail(check: dict[str, Any]) -> dict[str, Any] | None:
            if self.unread_after_rerun and _reruns_spent(self.context, self.head, RUN_ID):
                self.unread_after_rerun -= 1
                return None
            return _job_failure_detail(check["name"], self.github.jobs[max(self.github.jobs)])

        monkeypatch.setattr(ci_noise_rerun, "gh_detail_lookup", lambda *_: detail)
        monkeypatch.setattr(loop_resolver_step, "gh_timing_seams", lambda *_: (detail, lambda _check: []))
        target = ReviewTarget(raw="feature", head_branch=self.context.execution_branch, head_sha=self.head)
        monkeypatch.setattr(loop_iteration, "_resolve_reviewed_target", lambda *_: (target, None))
        monkeypatch.setattr(ci_noise_rerun, "BaselineSeams", lambda **_: self.baseline)
        monkeypatch.setattr(timing_gate_block, "_gh_reader", lambda *_: self.github)
        self.context.stage_results["execute"] = StageResult(
            FlowStage.EXECUTE, StageStatus.SUCCESS, payload={"test_pass_rate": 1.0, "exit_code": 0}
        )
        with _LoopStubs() as stubs:
            stubs.github.checks, stubs.github.head_sha, stubs.github.rerun_ok = self.checks, self.head, self.rerun_ok
            self.result = run_review_loop(
                self.context,
                target=self.context.execution_branch,
                max_iterations=1,
                ensemble_size=3,
                run_ensemble_fn=self.ensemble,
                run_resolver_fn=self._resolve,
                clock=lambda: now[0],
                sleep=sleep,
            )
        self.reruns = [args[0] for name, args in stubs.github.calls if name == "rerun_run"]
        return self

    def decisions(self) -> list[tuple[str, str]]:
        return [(row["classification"], row["decision"]) for row in _routings(self.context)]

    def ci_summary(self) -> str:
        [findings] = self.handed_over
        [summary] = [finding.summary for finding in findings if finding.id == "FIND-CI-001"]
        return summary


def _stopped_reason(review: _Review) -> str:
    assert review.handed_over == [] and review.result["consensus"]["approved"] is False
    block = baseline_block_of(review.context, review.head)
    assert block is not None
    return block["reason"]


def test_the_review_stops_with_its_reason_when_only_an_untouched_timing_gate_stays_red(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    review = _Review(*branch_changing(tmp_path, OWN)).run(monkeypatch)
    reason = _stopped_reason(review)
    assert reason == (
        "only the timing gate is red, also after the rerun: Canary guard (ubuntu-latest) (last two runs 1380 s and "
        "1328 s, limit 1200 s); all tests passed and the branch does not touch the job. Run the failed job again with "
        "`gh run rerun 77 --failed`, then resume with "
        "`holon flow --checkpoint <the flow checkpoint> --from-stage review`"
    )
    assert review.reruns == [RUN_ID] and review.decisions() == STOP
    assert _routings(review.context)[-1]["reason"] == reason
    assert review.result["error"] == review.result["blocked_on"]["reason"] == reason
    [logged] = [line for line in review.context.logs if "the resolver is not dispatched" in line]
    assert reason in logged and "routing row ACT-CIROUTE-" in logged


def test_a_resumed_review_of_the_same_red_head_stops_again_without_another_rerun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    review = _Review(*branch_changing(tmp_path / "repo", OWN)).run(monkeypatch)
    context = FlowContext.from_dict(json.loads(json.dumps(review.context.to_dict())))
    context.checkpoint_path = "/work/flow state.json"
    jobs = {**review.github.jobs, 3: [red_job(job_id=3)]}
    logs = {**review.github.logs, "3": job_log(relative_error(1250))}
    again = _Review(context, review.head, TimedRunOnGitHub(jobs=jobs, logs=logs)).run(monkeypatch)
    reason = _stopped_reason(again)
    assert "last two runs 1328 s and 1250 s" in reason and "1380" not in reason
    assert "`holon flow --checkpoint '/work/flow state.json' --from-stage review`" in reason
    assert again.reruns == [] and again.decisions() == [*STOP, (NOISE_TIMING, BLOCK)]


@pytest.mark.parametrize("path", TOUCHING_PATHS.values(), ids=TOUCHING_PATHS.keys())
def test_a_touched_job_still_red_after_its_rerun_goes_to_the_resolver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    review = _Review(*branch_changing(tmp_path, OWN, path)).run(monkeypatch)
    assert JOB in review.ci_summary() and "timing gate" in review.ci_summary()
    assert review.reruns == [RUN_ID] and review.decisions() == RESOLVED
    assert baseline_block_of(review.context, review.head) is None


SHARDS = ("unit-shard (ubuntu-latest, shard 1 of 2)", "unit-shard (ubuntu-latest, shard 2 of 2)")
GROWN_IN_SHARD = relative_error(1328, "`tests.helpers::test_y` new -> 300.0 s")


def test_only_the_touched_of_two_red_gates_goes_to_the_resolver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs = {n: [red_job(job_id=n), red_job(ROLLUP, 10 + n)] for n in (1, 2)}
    untouched, touched = job_log(relative_error(1328, "none")), job_log(GROWN_IN_SHARD)
    github = TimedRunOnGitHub(jobs=jobs, logs={"1": untouched, "2": untouched, "11": touched, "12": touched})
    context, head = branch_changing(tmp_path, OWN, "pkg/tests/test_other.py")
    github.logs |= {name: log.replace("tests.helpers", "tests.test_other") for name, log in github.logs.items()}
    review = _Review(context, head, github, _failed_checks(JOB, ROLLUP)).run(monkeypatch)
    assert ROLLUP in review.ci_summary() and JOB not in review.ci_summary()
    assert review.decisions() == RESOLVED
    assert any(f"the branch does not touch {JOB};" in line for line in context.logs)


@pytest.mark.parametrize("second_step", ["Run guard", "Set up job"])
def test_a_job_red_in_another_step_too_is_a_real_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, second_step: str
) -> None:
    jobs = {1: [red_job(steps=(second_step, "Timing gate"))]}
    review = _Review(*branch_changing(tmp_path, OWN), TimedRunOnGitHub(jobs=jobs)).run(monkeypatch)
    assert JOB in review.ci_summary()
    assert review.decisions() == [("defect", RESOLVE)] and review.github.calls == []


@pytest.mark.parametrize(
    ("steps_of_second_shard", "decisions"),
    [(("Timing gate",), STOP), (("Run unit tests",), [("defect", RESOLVE)])],
    ids=["both-only-slow", "one-with-failed-tests"],
)
def test_the_shards_behind_a_rollup_decide(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, steps_of_second_shard: tuple[str, ...], decisions: Any
) -> None:
    shards = [red_job(SHARDS[0], 1), red_job(SHARDS[1], 2, steps_of_second_shard)]
    jobs = [*shards, red_job(ROLLUP, 9, ("Verify shard roll-up",))]
    review = _Review(*branch_changing(tmp_path, OWN), TimedRunOnGitHub(jobs={1: jobs, 2: jobs}), _failed_checks(ROLLUP))
    review.run(monkeypatch)
    assert review.decisions() == decisions
    if decisions == STOP:
        assert all(shard in _stopped_reason(review) for shard in SHARDS)
    else:
        assert ROLLUP in review.ci_summary()


@pytest.mark.parametrize(
    ("break_reading", "missing"),
    [
        (
            lambda repo, _github: _git(repo, "update-ref", "-d", "refs/remotes/origin/main"),
            "the changes of the branch",
        ),
        (lambda _repo, github: github.failing.update(run=99), "the workflow of the job"),
        (lambda _repo, github: github.failing.update(jobs=99), "the test result"),
        (lambda _repo, github: github.failing.update(log=99), "the gate output"),
        (lambda _repo, github: github.logs.update({"2": job_log("cut off")}), "the gate output"),
        (lambda _repo, github: github.logs.update({"1": job_log("cut off")}), "the gate output"),
        (lambda _repo, github: github.jobs.pop(2), "a second run of the job"),
    ],
    ids=["changes", "workflow", "test-result", "log", "newest-log-cut", "earlier-log-cut", "no-second-run"],
)
def test_something_unreadable_leads_to_the_resolver_and_is_named_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, break_reading: Any, missing: str
) -> None:
    review = _Review(*branch_changing(tmp_path, OWN))
    break_reading(tmp_path, review.github)
    review.run(monkeypatch)
    assert JOB in review.ci_summary() and review.decisions() == RESOLVED
    [logged] = [line for line in review.context.logs if "could not be read" in line]
    assert f": {missing} could not be read" in logged


@pytest.mark.parametrize(
    ("unread", "decisions"), [(1, STOP), (2, [(NOISE_TIMING, RERUN), ("defect", RESOLVE)])], ids=["once", "twice"]
)
def test_a_test_result_that_is_not_there_after_the_rerun_is_read_once_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unread: int, decisions: Any
) -> None:
    review = _Review(*branch_changing(tmp_path, OWN), unread_after_rerun=unread).run(monkeypatch)
    assert review.reruns == [RUN_ID] and review.decisions() == decisions
    logged = [line for line in review.context.logs if "could not be read" in line]
    if decisions == STOP:
        assert JOB in _stopped_reason(review) and logged == []
    else:
        assert JOB in review.ci_summary() and len(logged) == 1
        assert f"the test result of {JOB} could not be read" in logged[0]


def test_a_test_result_that_is_read_again_later_is_not_logged_as_a_real_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context, head = branch_changing(tmp_path, OWN)
    context.review_state["ci_routing"] = {"reruns": {head: {RUN_ID: 1}}}
    review = _Review(context, head, unread_after_rerun=2).run(monkeypatch)
    assert JOB in _stopped_reason(review) and review.reruns == []
    [logged] = [line for line in context.logs if "could not be read" in line]
    assert logged.endswith(f"the test result of {JOB} could not be read.")


def test_a_failure_of_the_target_branch_keeps_its_own_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    inherited = BaselineSeams(
        target_head=lambda: "b" * 40,
        probe=lambda _sha: [{"name": ROLLUP, "status": "completed", "conclusion": "failure", "run_id": "21"}],
        failing_paths=lambda _run_id: (GUARD_TEST,),
        changed_paths=lambda _target, _head: (OWN,),
    )
    jobs = {n: [red_job(ROLLUP, n)] for n in (1, 2)}
    branch = branch_changing(tmp_path, OWN)
    review = _Review(*branch, TimedRunOnGitHub(jobs=jobs), _failed_checks(ROLLUP), inherited).run(monkeypatch)
    assert _stopped_reason(review) == MAIN_BASELINE and review.github.calls == []


def test_a_rerun_that_could_not_be_sent_does_not_stop_the_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    review = _Review(*branch_changing(tmp_path, OWN), rerun_ok=False).run(monkeypatch)
    assert JOB in review.ci_summary() and review.decisions() == [(NOISE_TIMING, RESOLVE)]
    assert review.github.calls == [] and _reruns_spent(review.context, review.head, RUN_ID) == 0


@pytest.mark.parametrize("spent", [False, True], ids=["rerun-open", "rerun-used-up"])
def test_only_the_real_failure_beside_an_untouched_gate_goes_to_the_resolver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spent: bool
) -> None:
    context, head = branch_changing(tmp_path, OWN)
    github = TimedRunOnGitHub(jobs={n: [red_job(job_id=n), DOCS_JOB] for n in (1, 2)})
    if spent:
        context.review_state["ci_routing"] = {"reruns": {head: {RUN_ID: 1}}}
    review = _Review(context, head, github, _failed_checks(JOB, DOCS)).run(monkeypatch)
    assert DOCS in review.ci_summary() and JOB not in review.ci_summary()
    assert review.reruns == ([] if spent else [RUN_ID])
    assert _routings(context)[-1]["run_ids"] == ["78"]


@pytest.mark.parametrize("spent", [False, True], ids=["rerun-open", "rerun-used-up"])
def test_the_untouched_gate_is_left_out_beside_a_real_failure_and_reviewer_findings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spent: bool
) -> None:
    context, head = branch_changing(tmp_path, OWN)
    github = TimedRunOnGitHub(jobs={n: [red_job(job_id=n), DOCS_JOB] for n in (1, 2)})
    if spent:
        context.review_state["ci_routing"] = {"reruns": {head: {RUN_ID: 1}}}
    objecting = FakeEnsemble([objecting_reviewer(1), *(clean_reviewer(n, "a", "m") for n in (2, 3))])
    review = _Review(context, head, github, _failed_checks(JOB, DOCS), ensemble=objecting).run(monkeypatch)
    assert DOCS in review.ci_summary() and JOB not in review.ci_summary()
    assert any("problem in the handler" in finding.summary for finding in review.handed_over[0])
    assert review.reruns == [] and review.decisions() == []


def test_an_unreadable_earlier_run_beside_a_real_failure_keeps_the_gate_in_the_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context, head = branch_changing(tmp_path, OWN)
    github = TimedRunOnGitHub(jobs={n: [red_job(job_id=n), DOCS_JOB] for n in (1, 2)})
    github.logs["1"] = job_log("cut off")
    context.review_state["ci_routing"] = {"reruns": {head: {RUN_ID: 1}}}
    review = _Review(context, head, github, _failed_checks(JOB, DOCS)).run(monkeypatch)
    assert DOCS in review.ci_summary() and JOB in review.ci_summary()
    [logged] = [line for line in context.logs if "could not be read" in line]
    assert ": the gate output could not be read" in logged


def test_text_from_outside_is_cleaned_and_the_list_of_jobs_is_limited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = "ghp_" + "a1B2" * 9
    hostile = [
        f"Canary guard (\x1b[31m{token})",
        f"Canary guard ({'x' * 500})",
        *(f"Canary guard ({n})" for n in "abc"),
    ]
    jobs = {n: [red_job(name, 10 * n + index) for index, name in enumerate(hostile)] for n in (1, 2)}
    logs = {str(job["databaseId"]): job_log(relative_error(1328)) for red in jobs.values() for job in red}
    checks = _failed_checks(*hostile)
    review = _Review(*branch_changing(tmp_path, OWN), TimedRunOnGitHub(jobs=jobs, logs=logs), checks).run(monkeypatch)
    reason = _stopped_reason(review)
    assert token not in reason and "\x1b" not in reason and "x" * 300 not in reason
    assert "Canary guard (a)" in reason and " and 2 more; all tests passed" in reason
    assert "Canary guard (b)" not in reason and reason.count("gh run rerun") == 1
