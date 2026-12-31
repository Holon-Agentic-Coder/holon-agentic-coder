from __future__ import annotations

import json
import os
import subprocess
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review import timing_gate_touch
from sandbox_executor.flow.review.approval_gates import DiffGate, mark_pipeline_red, pipeline_gate_of, record_diff_gate
from sandbox_executor.flow.review.ci_failure_routing import (
    BLOCK,
    MAIN_BASELINE,
    NOISE_TIMING,
    FailedRun,
    _last_routing,
    _record_decision,
    _RoutedDecision,
    baseline_block_of,
    record_routing,
    retire_baseline_block,
)
from sandbox_executor.flow.review.consensus_withdrawal import withdraw_consensus
from sandbox_executor.flow.review.timing_gate_touch import (
    _block_of_job,
    _GateOutput,
    _GateReaders,
    _gh_gate_readers,
    _parse_gate_output,
    _timed_jobs,
    _UnreadableError,
)
from sandbox_executor.ledger import read_merged_rows

from scripts import check_ci_runtime_budget, ci_timing_gate
from tests.ci_timing_fixtures import (
    GITHUB_RUN_VARIABLES,
    fake_fetcher,
    fixed_clock,
    gate_args,
    unit_timing_record,
    write_junit,
)
from tests.flow.helpers import _git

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
GROWN_TEST = "pkg/tests/unit/test_slow.py"
OWN = "pkg/src/app.py"
TARGET_FILES = {
    WORKFLOW_PATH: WORKFLOW,
    "scripts/ci_timing_noise.py": "LIMIT = 1\n",
    GUARD_TEST: "from tests.helpers import start\nfrom src.app import run\n",
    HELPERS: "def start(): ...\n",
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
}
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


def timing_run(name: str = JOB) -> FailedRun:
    return FailedRun(name, RUN_ID, "failure")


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
def test_the_branch_touches_the_job_in_five_ways(tmp_path: Path, path: str) -> None:
    context, head = branch_changing(tmp_path, OWN, path)
    [job] = _timed_jobs(context, head, [timing_run()], _GateReaders(TimedRunOnGitHub()))
    assert not job.untouched


def test_a_branch_without_one_of_the_five_ways_leaves_the_job_untouched_and_both_runs_are_read(tmp_path: Path) -> None:
    context, head = branch_changing(tmp_path, OWN, "pkg/tests/test_other.py", "pkg/tests/unit/test_slow_too.py")
    github = TimedRunOnGitHub(path=f"{WORKFLOW_PATH}@refs/pull/5/merge")
    [job] = _timed_jobs(context, head, [timing_run()], _GateReaders(github))
    classes = frozenset({"tests.unit.test_slow.TestSlow"})
    assert (job.job, job.run_id, job.untouched, job.unread_earlier) == (JOB, RUN_ID, True, "")
    assert (job.newest, job.earlier) == (_GateOutput(1328, 1200, classes), _GateOutput(1380, 1200, classes))
    assert github.reads() == {"run": 1, "jobs": 2, "log": 2}


def test_a_test_only_the_earlier_run_names_is_touched_too(tmp_path: Path) -> None:
    context, head = branch_changing(tmp_path, "pkg/tests/test_other.py")
    named = relative_error(1380, "`tests.test_other::test_y` new -> 300.0 s")
    github = TimedRunOnGitHub(logs={"1": job_log(named), "2": job_log(relative_error(1328))})
    [job] = _timed_jobs(context, head, [timing_run()], _GateReaders(github))
    assert not job.untouched


def test_an_earlier_run_that_cannot_be_read_leaves_only_the_newest_time(tmp_path: Path) -> None:
    context, head = branch_changing(tmp_path, OWN)
    github = TimedRunOnGitHub(logs={"1": job_log("cut off"), "2": job_log(relative_error(1328))})
    [job] = _timed_jobs(context, head, [timing_run()], _GateReaders(github))
    assert job.untouched and job.earlier is None and job.unread_earlier == "the gate output"
    assert github.reads()["log"] == 3
    github = TimedRunOnGitHub(jobs={1: [red_job()]})
    [job] = _timed_jobs(context, head, [timing_run()], _GateReaders(github))
    assert job.untouched and job.earlier is None and job.unread_earlier == "a second run of the job"


def test_each_red_shard_behind_a_rollup_is_judged_alone(tmp_path: Path) -> None:
    context, head = branch_changing(tmp_path, OWN)
    shards = [red_job(f"unit-shard (ubuntu-latest, shard {n} of 2)", n) for n in (1, 2)]
    shards[1] = {**shards[1], "steps": [{"name": "Run unit tests", "conclusion": "failure"}]}
    jobs = [*shards, red_job(ROLLUP, 9, ("Verify shard roll-up",))]
    github = TimedRunOnGitHub(jobs={1: jobs, 2: jobs}, logs={"1": job_log(relative_error(1328))})
    judged = _timed_jobs(context, head, [timing_run(ROLLUP)], _GateReaders(github))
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
    [job] = _timed_jobs(context, head, [timing_run()], _GateReaders(once))
    assert job.untouched and job.earlier is not None
    never = TimedRunOnGitHub(failing={kind: 9})
    with pytest.raises(_UnreadableError, match=f"^{missing}$"):
        _timed_jobs(context, head, [timing_run()], _GateReaders(never))
    assert never.reads()[kind] == 2


def test_unknown_changes_of_the_branch_end_the_reading_before_github_is_asked(tmp_path: Path) -> None:
    context, head = branch_changing(tmp_path, OWN)
    _git(tmp_path, "update-ref", "-d", "refs/remotes/origin/main")
    github, tries = TimedRunOnGitHub(), []
    readers = _GateReaders(github)
    counted = replace(readers, branch_changes=lambda *args: tries.append(args) or readers.branch_changes(*args))
    with pytest.raises(_UnreadableError, match=r"^the changes of the branch$"):
        _timed_jobs(context, head, [timing_run()], counted)
    assert len(tries) == 2 and github.calls == []


@pytest.mark.parametrize("path", ["", "../secret.yml", ".github/workflows/unknown.yml", "dynamic/codeql"])
def test_a_workflow_path_outside_the_tracked_workflows_is_not_read(tmp_path: Path, path: str) -> None:
    context, head = branch_changing(tmp_path, OWN)
    with pytest.raises(_UnreadableError, match="the workflow of the job"):
        _timed_jobs(context, head, [timing_run()], _GateReaders(TimedRunOnGitHub(path=path)))
    with pytest.raises(_UnreadableError, match="the workflow of the job"):
        _timed_jobs(context, head, [replace(timing_run(), run_id=None)], _GateReaders(TimedRunOnGitHub()))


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
    readers = _gh_gate_readers(context.target_worktree, {"HTTPS_PROXY": "http://proxy.invalid:3128"})
    [job] = _timed_jobs(context, head, [timing_run()], readers)
    assert job.untouched and job.earlier is not None
    seen = (stub_dir / "seen").read_text(encoding="utf-8").splitlines()
    assert len(seen) == 5 and all(line.startswith("http://proxy.invalid:3128|false|") for line in seen)


def test_a_missing_gh_is_an_unreadable_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(["gh"], 30)

    context, head = branch_changing(tmp_path, OWN)
    readers = _gh_gate_readers(context.target_worktree, {})
    monkeypatch.setattr(type(timing_gate_touch._run_gh), "__call__", refuse)
    with pytest.raises(_UnreadableError, match="the workflow of the job"):
        _timed_jobs(context, head, [timing_run()], readers)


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
        record_routing(context, HEAD, MAIN_BASELINE, BLOCK, [timing_run()])
    else:
        _record_decision(context, _RoutedDecision(HEAD, NOISE_TIMING, BLOCK, reason), [timing_run()])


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
