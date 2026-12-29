from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.github import ci_head_checks
from sandbox_executor.flow.github.adapter import CI_CHECK_FIELDS, GitHubAdapter
from sandbox_executor.flow.github.ci import probe_ci_checks
from sandbox_executor.flow.github.ci_failure_detail import gh_detail_lookup
from sandbox_executor.flow.github.ci_head_checks import classify_head_checks, latest_checks_for_head
from sandbox_executor.flow.github.ci_shard_fold import _fold_shard_checks
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.review import fixed_run_failures
from sandbox_executor.flow.review.ci_failure_routing import (
    DEFECT,
    MAIN_BASELINE,
    NOISE_CANCELLED,
    NOISE_INFRA,
    NOISE_TIMING,
    RERUN,
    _last_routing,
)
from sandbox_executor.flow.review.ci_inspection import CiInspection, CiInspectionInputs, inspect_ci
from sandbox_executor.flow.review.ci_noise_rerun import rerun_noise_once
from sandbox_executor.flow.review.main_baseline_guard import BASELINE_STATE_KEY, BaselineSeams
from sandbox_executor.flow.review.resolver import ResolverOutcome
from sandbox_executor.flow.review.streaming_dispatch import _StreamingConfig, _StreamingCoordinator
from sandbox_executor.review_target import ReviewTarget

ROLLUP = "unit (ubuntu-latest)"
SHARDS = tuple(f"unit-shard (ubuntu-latest, shard {index} of 3)" for index in (1, 2, 3))
UNEXPANDED_SHARD = "unit-shard (${{ matrix.os }}, shard ${{ matrix.shard }} of ${{ matrix.shards }})"
HYGIENE = "hygiene"
JOB_IDS = {name: str(index) for index, name in enumerate((*SHARDS, ROLLUP, HYGIENE), start=1)}
HEAD, TARGET = "a" * 40, "c" * 40
HEAD_RUN, TARGET_RUN = "31", "21"
BROKEN = "pkg/tests/test_broken.py"
FAILING_TEST = f"{BROKEN}::test_broken"
SHARD_LOG = f"{SHARDS[1]}\tRun unit tests\t2026-12-15T12:00:00Z FAILED {FAILING_TEST} - assert 1 == 2\n"
OTHER_FAILING_TEST = "pkg/tests/test_other.py::test_other"
OTHER_SHARD_LOG = SHARD_LOG.replace(FAILING_TEST, OTHER_FAILING_TEST).replace(SHARDS[1], SHARDS[0])
SET_UP_LOG = f"{SHARDS[0]}\tCheckout repository\t2026-12-15T12:00:00Z fatal: unable to access the remote\n" * 30
SUMMARY_STEPS = ("Write shard roll-up summary", "Upload shard roll-up summary")
ROLLUP_STEPS = ("Verify shard roll-up", "Run unit tests")
GATE = "CI Timing Gate (compare with main)"
BUCKETS = {
    "SUCCESS": "pass",
    "SKIPPED": "skipping",
    "FAILURE": "fail",
    "TIMED_OUT": "fail",
    "CANCELLED": "cancel",
}

type Row = dict[str, Any]


def _link(name: str, run_id: str = HEAD_RUN) -> str:
    return f"https://github.com/o/r/actions/runs/{run_id}/job/{JOB_IDS[name]}"


def _row(name: str, state: str, run_id: str = HEAD_RUN) -> Row:
    return {
        "bucket": BUCKETS.get(state, "pending"),
        "name": name,
        "state": state,
        "event": "pull_request",
        "workflow": "Test - Unit",
        "link": _link(name, run_id),
    }


def _rows(*shard_states: str, rollup: str | None = None) -> list[Row]:
    rows = [_row(name, state) for name, state in zip(SHARDS, shard_states, strict=True)]
    return [*rows, _row(ROLLUP, rollup)] if rollup else rows


def _head_check(name: str, conclusion: str, status: str = "completed", check_run_id: int | None = None) -> Row:
    return {
        "check_run_id": check_run_id or int(JOB_IDS[name]),
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "head_sha": TARGET,
        "check_suite_id": 7,
        "run_id": TARGET_RUN,
    }


def _job(name: str, conclusion: str, *failed_steps: str) -> Row:
    steps = [{"name": "Record job start time", "conclusion": "success"}]
    return {
        "name": name,
        "conclusion": conclusion,
        "steps": [*steps, *({"name": step, "conclusion": "failure"} for step in failed_steps)],
    }


def _jobs_with_red_second_shard(conclusion: str, *failed_steps: str) -> list[Row]:
    return [
        _job(SHARDS[0], "success"),
        _job(SHARDS[1], conclusion, *failed_steps),
        _job(SHARDS[2], "success"),
        _job(ROLLUP, "failure", *ROLLUP_STEPS),
    ]


@dataclass
class _GitHubCli:
    polls: list[list[Row]]
    jobs: list[Row] = field(default_factory=list)
    after_rerun: list[list[Row]] = field(default_factory=list)
    reruns: list[list[str]] = field(default_factory=list)
    adapter: GitHubAdapter = field(init=False)

    def __post_init__(self) -> None:
        self.adapter = GitHubAdapter("/repo", {}, run=self, which=lambda _name: "/usr/bin/gh")

    def __call__(self, argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        answer = ""
        match argv[1:]:
            case ["pr", "checks", *_]:
                answer = json.dumps(self.polls.pop(0) if len(self.polls) > 1 else self.polls[0])
            case ["run", "rerun", *rerun]:
                self.reruns.append(rerun)
                self.polls = list(self.after_rerun)
            case ["run", "view", str(), "--json", "jobs"]:
                answer = json.dumps({"jobs": self.jobs})
            case unexpected:
                raise AssertionError(f"unexpected gh call: {unexpected}")
        return subprocess.CompletedProcess(argv, 0, answer, "")


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _context(tmp_path: Path) -> FlowContext:
    (tmp_path / "holon-knowledge" / "ledger").mkdir(parents=True)
    return FlowContext(repo_dir=str(tmp_path), execution_branch="I-1-x/P-1-A/E-1-A/_", agent="a", model="m")


def _inputs(cli: _GitHubCli, **overrides: Any) -> CiInspectionInputs:
    clock, github = _Clock(), cli.adapter
    defaults: dict[str, Any] = {
        "repo_dir": "/repo",
        "review_target": "feature",
        "proxy_env": {},
        "github": github,
        "test_gate": SimpleNamespace(evidence=lambda *_a, **_kw: (1.0, False), needs_ci_registration=lambda: False),
        "ci_policy": CiWaitPolicy(60.0, 1.0, clock=clock, sleep=clock.sleep),
        "probe_ci": lambda: probe_ci_checks("/repo", "7", github=github),
        "wait_registration": lambda *_a, **_kw: None,
        "pr_allowed": True,
        "ci_registration_timeout": 30.0,
        "ci_poll_interval": 1.0,
        "clock": clock,
        "sleep": clock.sleep,
        "detail_lookup": gh_detail_lookup("/repo", {}, run=cli),
        "log_lookup": lambda _check: None,
    }
    return CiInspectionInputs(**{**defaults, **overrides})


def _baseline(*target_checks: Row, failing_path: str = BROKEN) -> BaselineSeams:
    return BaselineSeams(
        target_head=lambda: TARGET,
        probe=lambda sha: latest_checks_for_head(list(target_checks), sha),
        failing_paths=lambda _run_id: (failing_path,),
        changed_paths=lambda _target, _head: ("pkg/own_change.py",),
    )


GREEN_TARGET = [_head_check(name, "success") for name in (*SHARDS, ROLLUP)]
RED_TARGET = [
    _head_check(SHARDS[0], "success"),
    _head_check(SHARDS[1], "failure"),
    _head_check(SHARDS[2], "success"),
    _head_check(ROLLUP, "failure"),
]
RED_HEAD = _rows("SUCCESS", "FAILURE", "SUCCESS", rollup="FAILURE")
RERUNNING = _rows("SUCCESS", "IN_PROGRESS", "SUCCESS", rollup="FAILURE")
GREEN_HEAD = _rows("SUCCESS", "SUCCESS", "SUCCESS", rollup="SUCCESS")


def _routed(tmp_path: Path, cli: _GitHubCli, baseline: BaselineSeams) -> tuple[FlowContext, CiInspection]:
    context, inputs = _context(tmp_path), _inputs(cli)
    return context, rerun_noise_once(context, inputs, inspect_ci(inputs, context), HEAD, baseline=baseline)


def _last_class(context: FlowContext) -> str:
    last = _last_routing(context)
    assert last is not None
    return str(last["classification"])


def test_a_shard_failure_the_target_head_already_has_is_inherited(tmp_path: Path) -> None:
    cli = _GitHubCli([RED_HEAD], _jobs_with_red_second_shard("failure", "Run unit tests"))
    context, ci = _routed(tmp_path, cli, _baseline(*RED_TARGET))
    assert _last_class(context) == MAIN_BASELINE
    assert context.review_state[BASELINE_STATE_KEY]["failing_checks"] == [ROLLUP]
    assert ci.ci_finding is False
    assert cli.reruns == []


def test_a_lone_failing_test_outside_the_slice_in_one_shard_is_an_off_slice_flake(tmp_path: Path) -> None:
    jobs = _jobs_with_red_second_shard("failure", "Run unit tests")
    cli = _GitHubCli([RED_HEAD], jobs, after_rerun=[RERUNNING, GREEN_HEAD])
    context, ci = _routed(tmp_path, cli, _baseline(*GREEN_TARGET))
    assert _last_class(context) == "noise_off_slice"
    assert cli.reruns == [[HEAD_RUN, "--failed"]]
    assert ci.ci_green is True


@pytest.mark.parametrize("failed_step", ["Set up job", "Checkout repository", "Install uv"])
def test_a_shard_that_fails_in_a_runner_or_set_up_step_is_runner_noise_and_rerun(
    tmp_path: Path, failed_step: str
) -> None:
    jobs = _jobs_with_red_second_shard("failure", failed_step, *SUMMARY_STEPS)
    cli = _GitHubCli([RED_HEAD], jobs, after_rerun=[RERUNNING, GREEN_HEAD])
    context, ci = _routed(tmp_path, cli, _baseline(*GREEN_TARGET))
    assert _last_class(context) == NOISE_INFRA
    assert cli.reruns == [[HEAD_RUN, "--failed"]]
    assert ci.ci_green is True


@pytest.mark.parametrize("rollup", ["FAILURE", "IN_PROGRESS", None])
def test_a_real_test_failure_in_one_shard_is_one_defect_naming_the_roll_up_and_the_test(
    monkeypatch: pytest.MonkeyPatch, rollup: str | None
) -> None:
    log_reads: list[list[str]] = []

    def job_log(argv: list[str], *_args: Any) -> subprocess.CompletedProcess[str]:
        log_reads.append(argv)
        return subprocess.CompletedProcess(argv, 0, SHARD_LOG, "")

    monkeypatch.setattr(fixed_run_failures, "_run_gh", job_log)
    jobs = _jobs_with_red_second_shard("failure", "Run unit tests")
    cli = _GitHubCli([_rows("SUCCESS", "FAILURE", "SUCCESS", rollup=rollup)], jobs if rollup else jobs[:-1])
    inputs = _inputs(cli, log_lookup=None)

    (entry,) = fixed_run_failures._check_entries(inputs.probe_ci(), inputs)

    assert (entry["name"], entry["classification"], entry["conclusion"]) == (ROLLUP, DEFECT, "failure")
    assert entry["failed_steps"] == ["Run unit tests"]
    assert entry["failing_test_ids"] == [FAILING_TEST]
    assert log_reads == [["gh", "run", "view", HEAD_RUN, "--job", JOB_IDS[SHARDS[1]], "--log-failed"]]


@pytest.mark.parametrize(
    ("first_step", "first_log", "second_log", "failing_tests"),
    [
        ("Run unit tests", OTHER_SHARD_LOG, SHARD_LOG, [FAILING_TEST, OTHER_FAILING_TEST]),
        ("Checkout repository", SET_UP_LOG, SHARD_LOG, [FAILING_TEST]),
        ("Run unit tests", SHARD_LOG, SET_UP_LOG, [FAILING_TEST]),
        ("Run unit tests", None, SHARD_LOG, [FAILING_TEST]),
    ],
    ids=["different-tests", "set-up-failure-first", "set-up-failure-last", "first-log-unreadable"],
)
def test_the_one_defect_names_the_failing_tests_of_every_red_shard(
    monkeypatch: pytest.MonkeyPatch, first_step: str, first_log: str | None, second_log: str, failing_tests: list[str]
) -> None:
    logs = {JOB_IDS[SHARDS[0]]: first_log, JOB_IDS[SHARDS[1]]: second_log}

    def job_log(argv: list[str], *_args: Any) -> subprocess.CompletedProcess[str]:
        log = logs[argv[argv.index("--job") + 1]]
        if log is None:
            raise subprocess.TimeoutExpired(argv, 30.0)
        return subprocess.CompletedProcess(argv, 0, log, "")

    monkeypatch.setattr(fixed_run_failures, "_run_gh", job_log)
    jobs = [
        _job(SHARDS[0], "failure", first_step),
        _job(SHARDS[1], "failure", "Run unit tests"),
        _job(ROLLUP, "failure", *ROLLUP_STEPS),
    ]
    cli = _GitHubCli([_rows("FAILURE", "FAILURE", "SUCCESS", rollup="FAILURE")], jobs)
    inputs = _inputs(cli, log_lookup=None)

    (entry,) = fixed_run_failures._check_entries(inputs.probe_ci(), inputs)

    assert (entry["name"], entry["classification"]) == (ROLLUP, DEFECT)
    assert entry["failing_test_ids"] == failing_tests
    assert FAILING_TEST in entry["log_tail"]


@pytest.mark.parametrize(
    "polls",
    [
        [_rows("IN_PROGRESS", "IN_PROGRESS", "QUEUED"), RED_HEAD],
        [
            _rows("IN_PROGRESS", "IN_PROGRESS", "QUEUED"),
            _rows("SUCCESS", "FAILURE", "IN_PROGRESS"),
            _rows("SUCCESS", "FAILURE", "SUCCESS", rollup="IN_PROGRESS"),
            RED_HEAD,
        ],
        [_rows("SUCCESS", "FAILURE", "IN_PROGRESS"), RED_HEAD],
    ],
    ids=["shard-and-roll-up-together", "shard-before-roll-up", "shard-already-red-at-the-first-poll"],
)
def test_the_resolver_receives_one_finding_for_a_failed_shard_and_its_roll_up(
    tmp_path: Path, polls: list[list[Row]]
) -> None:
    handed: list[str] = []

    def resolver(*, findings: list[Any], **_kwargs: Any) -> ResolverOutcome:
        handed.extend(finding.summary for finding in findings)
        return ResolverOutcome(head_sha="b" * 40, pushed=False, tests_passed=True, test_summary="ok")

    cli = _GitHubCli(list(polls), _jobs_with_red_second_shard("failure", "Run unit tests"))
    inputs = _inputs(cli, log_lookup=lambda check: SHARD_LOG if check["link"] == _link(SHARDS[1]) else None)
    config = _StreamingConfig(
        context=_context(tmp_path),
        target=ReviewTarget(raw="feature", head_branch="feature", head_sha=HEAD, base_branch="main"),
        iteration=1,
        ci_inputs=inputs,
        run_resolver_fn=resolver,
        push_fn=lambda *_args: (True, None),
    )
    _outcome, settled, _reruns, resolved, unseen = _StreamingCoordinator(config).run(inputs.probe_ci())

    assert len(handed) == 1
    assert ROLLUP in handed[0]
    assert FAILING_TEST in handed[0]
    assert (resolved, unseen) == ((ROLLUP,), ())
    assert (settled["failed"], settled["pending"]) == (1, 0)


@pytest.mark.parametrize(
    ("state", "cls", "rerun"),
    [
        ("CANCELLED", NOISE_CANCELLED, [HEAD_RUN]),
        ("TIMED_OUT", NOISE_INFRA, [HEAD_RUN, "--failed"]),
        ("STARTUP_FAILURE", NOISE_INFRA, [HEAD_RUN, "--failed"]),
    ],
)
def test_a_shard_that_is_cancelled_times_out_or_never_starts_is_rerun_as_an_unsplit_job_would_be(
    tmp_path: Path, state: str, cls: str, rerun: list[str]
) -> None:
    cli = _GitHubCli(
        [_rows("SUCCESS", state, "SUCCESS", rollup="FAILURE")],
        _jobs_with_red_second_shard(state.lower(), *SUMMARY_STEPS),
        after_rerun=[RERUNNING, GREEN_HEAD],
    )
    context, ci = _routed(tmp_path, cli, BaselineSeams(target_head=lambda: None))
    last = _last_routing(context)
    assert last is not None
    assert (last["classification"], last["decision"]) == (cls, RERUN)
    assert cli.reruns == [rerun]
    assert ci.ci_green is True


@pytest.mark.parametrize("state", ["QUEUED", "IN_PROGRESS", "WAITING"])
def test_a_shard_that_runs_again_beside_the_old_red_roll_up_makes_the_pull_request_check_pending(state: str) -> None:
    status = _inputs(_GitHubCli([_rows("SUCCESS", state, "SUCCESS", rollup="FAILURE")])).probe_ci()
    assert (status["failed"], status["pending"], status["passed"]) == (0, 1, 2)
    assert [check["name"] for check in status["checks"]] == [SHARDS[0], ROLLUP, SHARDS[2]]


def test_a_shard_that_runs_again_beside_the_old_red_roll_up_makes_the_head_check_pending() -> None:
    rerun = _head_check(SHARDS[1], "", status="in_progress", check_run_id=50)
    checks = latest_checks_for_head([*RED_TARGET, rerun], TARGET)
    assert [check["name"] for check in checks] == [ROLLUP, SHARDS[0], SHARDS[2]]
    assert classify_head_checks(checks) == ci_head_checks.PENDING


def test_a_red_sibling_waits_with_the_shard_that_runs_again() -> None:
    rows = _rows("FAILURE", "IN_PROGRESS", "SUCCESS", rollup="FAILURE")
    assert _fold_shard_checks(rows) == [{**rows[1], "name": ROLLUP}, rows[2]]


def test_a_red_shard_is_shown_at_once_while_a_sibling_runs_for_the_first_time() -> None:
    rows = _rows("IN_PROGRESS", "FAILURE", "QUEUED")
    assert _fold_shard_checks(rows) == [rows[0], {**rows[1], "name": ROLLUP}, rows[2]]


@pytest.mark.parametrize(
    ("shard_states", "by_severity"),
    [
        (("CANCELLED", "TIMED_OUT", "FAILURE"), (2, 1, 0)),
        (("CANCELLED", "TIMED_OUT", "CANCELLED"), (1, 0, 2)),
        (("CANCELLED", "SUCCESS", "CANCELLED"), (0, 2)),
        (("FAILURE", "FAILURE", "SUCCESS"), (0, 1)),
    ],
)
def test_the_one_check_carries_the_most_telling_red_shard_and_the_links_of_all(
    shard_states: tuple[str, ...], by_severity: tuple[int, ...]
) -> None:
    rows = _rows(*shard_states, rollup="FAILURE")
    folded = [check for check in _fold_shard_checks(rows) if check["name"] == ROLLUP]
    links = [rows[at]["link"] for at in by_severity]
    assert folded == [{**rows[by_severity[0]], "name": ROLLUP, "red_shard_links": links}]


def test_the_head_check_carries_the_conclusion_and_the_job_of_the_red_shard() -> None:
    checks = [
        _head_check(SHARDS[0], "cancelled"),
        _head_check(SHARDS[1], "failure"),
        _head_check(SHARDS[2], "timed_out"),
        _head_check(ROLLUP, "failure"),
    ]
    assert latest_checks_for_head(checks, TARGET) == [{**checks[1], "name": ROLLUP}]


@pytest.mark.parametrize("shard_state", ["SUCCESS", "SKIPPED"])
def test_a_red_roll_up_without_a_red_shard_stays_a_failure(shard_state: str) -> None:
    rows = _rows("SUCCESS", shard_state, "SUCCESS", rollup="FAILURE")
    answer = _GitHubCli([rows]).adapter.gh_result(["pr", "checks", "7", "--json", CI_CHECK_FIELDS])
    assert json.loads(answer.stdout) == rows
    detail = gh_detail_lookup("/repo", {}, run=_GitHubCli([], [_job(ROLLUP, "failure", ROLLUP_STEPS[0])]))(rows[-1])
    assert detail is not None
    assert (detail["failed_steps"], detail["timing_gate"]) == ([ROLLUP_STEPS[0]], False)


def test_green_and_unrelated_checks_are_left_alone() -> None:
    rows = [_row(HYGIENE, "FAILURE"), *GREEN_HEAD]
    assert _fold_shard_checks(rows) == rows


def test_a_red_shard_never_folds_with_the_roll_up_of_another_run() -> None:
    shard, other_rollup = _row(SHARDS[0], "FAILURE"), _row(ROLLUP, "SUCCESS", run_id="99")
    assert _fold_shard_checks([shard, other_rollup]) == [{**shard, "name": ROLLUP}, other_rollup]


def test_a_matrix_cancelled_while_it_waits_for_the_gate_job_folds_as_a_cancelled_shard() -> None:
    waiting = {**_row(SHARDS[0], "CANCELLED"), "name": UNEXPANDED_SHARD}
    rollup = _row(ROLLUP, "FAILURE")
    assert _fold_shard_checks([waiting, rollup]) == [{**waiting, "name": ROLLUP}]


def test_a_matrix_cancelled_while_it_waits_for_the_gate_job_is_rerun_as_cancelled(tmp_path: Path) -> None:
    waiting = {**_row(SHARDS[0], "CANCELLED"), "name": UNEXPANDED_SHARD}
    cli = _GitHubCli(
        [[waiting, _row(ROLLUP, "FAILURE")]],
        [{"name": UNEXPANDED_SHARD, "conclusion": "cancelled", "steps": []}, _job(ROLLUP, "failure", *ROLLUP_STEPS)],
        after_rerun=[GREEN_HEAD],
    )
    detail = gh_detail_lookup("/repo", {}, run=cli)({"name": ROLLUP, "link": waiting["link"]})
    assert detail is not None
    assert (detail["failed_steps"], detail["timing_gate"]) == ([], False)
    context, ci = _routed(tmp_path, cli, BaselineSeams(target_head=lambda: None))
    assert _last_class(context) == NOISE_CANCELLED
    assert cli.reruns == [[HEAD_RUN]]
    assert ci.ci_green is True


def test_a_survival_shard_folds_under_its_own_roll_up() -> None:
    shard = {**_row(SHARDS[0], "FAILURE"), "name": "Workspace survival shard (ubuntu-latest, shard 1 of 2)"}
    rollup = {**_row(ROLLUP, "FAILURE"), "name": "Workspace survival (ubuntu-latest)"}
    unit_shard = _row(SHARDS[1], "FAILURE")
    folded = [{**shard, "name": rollup["name"]}, {**unit_shard, "name": ROLLUP}]
    assert _fold_shard_checks([shard, unit_shard, rollup]) == folded


def test_a_reader_that_asks_for_no_link_sees_one_check_too() -> None:
    rows = [{key: row[key] for key in ("bucket", "name", "state")} for row in RED_HEAD]
    answer = _GitHubCli([rows]).adapter.gh(["pr", "checks", "7", "--json", "bucket,name,state"], "/elsewhere")
    assert json.loads(answer.stdout) == [rows[0], {**rows[1], "name": ROLLUP}, rows[2]]


@pytest.mark.parametrize(
    ("siblings", "steps", "timing_gate"),
    [
        ([_job(SHARDS[0], "success")], [GATE], True),
        ([_job(SHARDS[0], "")], [GATE], False),
        ([], [GATE], False),
        ([_job(SHARDS[0], "failure", "Checkout repository", *SUMMARY_STEPS)], ["Checkout repository", GATE], False),
        ([_job(SHARDS[0], "cancelled", *SUMMARY_STEPS)], [GATE], False),
    ],
    ids=[
        "sibling-passed",
        "sibling-still-runs",
        "sibling-not-reported",
        "sibling-failed-in-checkout",
        "sibling-cancelled",
    ],
)
def test_the_failure_detail_lists_the_steps_of_every_failed_shard(
    siblings: list[Row], steps: list[str], timing_gate: bool
) -> None:
    jobs = [*siblings, _job(SHARDS[1], "failure", *SUMMARY_STEPS, GATE), _job(SHARDS[2], "success")]
    detail = gh_detail_lookup("/repo", {}, run=_GitHubCli([], jobs))({"name": ROLLUP, "link": _link(SHARDS[1])})
    assert detail is not None
    assert (detail["name"], detail["failed_steps"], detail["timing_gate"]) == (ROLLUP, steps, timing_gate)


def test_a_timing_failure_of_one_shard_is_rerun_as_timing_noise(tmp_path: Path) -> None:
    cli = _GitHubCli([RED_HEAD], _jobs_with_red_second_shard("failure", GATE), after_rerun=[RERUNNING, GREEN_HEAD])
    context, _ci = _routed(tmp_path, cli, BaselineSeams(target_head=lambda: None))
    assert _last_class(context) == NOISE_TIMING
    assert cli.reruns == [[HEAD_RUN, "--failed"]]


@pytest.mark.parametrize("shard_name", [SHARDS[0], UNEXPANDED_SHARD])
@pytest.mark.parametrize(("shard_steps", "no_step_ran"), [([], True), ([{"conclusion": "failure"}], False)])
def test_a_capacity_cancel_is_judged_by_the_red_shard_and_not_by_the_roll_up(
    monkeypatch: pytest.MonkeyPatch, shard_name: str, shard_steps: list[Row], no_step_ran: bool
) -> None:
    jobs = [{"name": shard_name, "conclusion": "cancelled", "steps": shard_steps}, _job(ROLLUP, "failure", "Verify")]
    answer = subprocess.CompletedProcess(["gh"], 0, json.dumps({"jobs": jobs}), "")
    monkeypatch.setattr(subprocess, "run", lambda *_args, **_kwargs: answer)
    shard = {**_head_check(SHARDS[0], "cancelled"), "name": shard_name}
    (check,) = latest_checks_for_head([shard, _head_check(ROLLUP, "failure")], TARGET)
    assert classify_head_checks([check]) == ci_head_checks.CANCELLED
    assert ci_head_checks.capacity_rerun("/repo").no_step_ran(check) is no_step_ran
