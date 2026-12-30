from __future__ import annotations

import dataclasses
import json
import subprocess
from pathlib import Path

import pytest
from sandbox_executor.flow.github.ci_failure_detail import gh_detail_lookup
from sandbox_executor.flow.github.ci_final_head import check_final_head_ci
from sandbox_executor.flow.github.ci_policy import summarise_ci_checks
from sandbox_executor.flow.github.ci_reverify import reverify_final_head

from tests.test_final_head_timing_rerun import APPROVED, BRANCH, CODE_PATHS, FINAL, GATE, RerunFakes, _ctx

JOB = "self-doc-behavior"
OTHER = "unit (ubuntu-latest)"
CHECK_STEP = "Check self-doc AST behavior preservation"
SECOND_CHECKOUT = "Checkout repository (second attempt)"
TIME_LIMIT = "The job has exceeded the maximum execution time of 5m0s"
CANCELED = "The operation was canceled."
NEWER_RUN = "Canceling since a higher priority waiting request for Test - Self-Doc Behavior-x exists"
STATE_OF_BUCKET = {"pass": "SUCCESS", "fail": "FAILURE", "cancel": "CANCELLED", "pending": "IN_PROGRESS"}
CHECKOUT_CLAUSE = "of a job that GitHub cancelled at its time limit during checkout"
TIMING_CLAUSE = "rerun of the timing gate"


def _reported(name: str, bucket: str, run_id: str = "42") -> dict:
    link = f"https://github.com/o/r/actions/runs/{run_id}/job/9"
    return {"name": name, "bucket": bucket, "state": STATE_OF_BUCKET[bucket], "link": link}


def _job(name: str = JOB, conclusion: str = "cancelled", **steps: str) -> dict:
    named = [{"name": step.replace("_", " "), "conclusion": ended} for step, ended in steps.items()]
    return {"name": name, "databaseId": 9, "conclusion": conclusion, "steps": named}


def _steps(*steps: tuple[str, str]) -> dict[str, str]:
    around = [("Set up job", "success"), ("Complete job", "success")]
    return dict([around[0], *steps, around[1]])


CUT_OFF_JOB = _job(**_steps(("Checkout repository", "cancelled"), (CHECK_STEP, "skipped")))
CUT_OFF = summarise_ci_checks([_reported(JOB, "cancel")])
GREEN = summarise_ci_checks([_reported(JOB, "pass")])


class GhApi:
    def __init__(self, *jobs: dict, messages: tuple[str, ...] = (TIME_LIMIT, CANCELED), annotations: str | None = None):
        self.jobs = list(jobs)
        self.annotations = json.dumps([{"message": m} for m in messages]) if annotations is None else annotations
        self.annotations_error: Exception | None = None
        self.annotations_exit = 0
        self.annotation_paths: list[str] = []

    def __call__(self, argv: list[str], **_kwargs) -> subprocess.CompletedProcess[str]:
        if argv[1] == "run":
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"jobs": self.jobs}), stderr="")
        self.annotation_paths.append(argv[2])
        if self.annotations_error is not None:
            raise self.annotations_error
        return subprocess.CompletedProcess(argv, self.annotations_exit, stdout=self.annotations, stderr="")


def _outcome(tmp_path: Path, gh_api: GhApi, fakes: RerunFakes) -> tuple[dict, str]:
    context = _ctx(tmp_path)
    lines: list[str] = []
    context.log = lines.append
    lookup = gh_detail_lookup(str(tmp_path), {}, run=gh_api)
    seams = dataclasses.replace(fakes.seams(), detail_lookup=lookup)
    return check_final_head_ci(context, str(tmp_path), BRANCH, seams), "\n".join(lines)


def _assert_red_without_rerun(tmp_path: Path, gh_api: GhApi, fakes: RerunFakes, *names: str) -> None:
    record, _ = _outcome(tmp_path, gh_api, fakes)
    assert record["state"] == "failed"
    assert fakes.dispatched == []
    assert "checkout_rerun" not in record
    report = reverify_final_head(record, APPROVED, FINAL)["report"]
    assert all(name in report for name in names or (JOB,))
    assert CHECKOUT_CLAUSE not in report


@pytest.mark.parametrize("paths", [[], CODE_PATHS, None], ids=["no-change", "code-changed", "unreadable-diff"])
def test_a_job_cut_off_in_checkout_is_rerun_and_a_green_rerun_is_a_success(
    tmp_path: Path, paths: list[str] | None
) -> None:
    fakes = RerunFakes(CUT_OFF, CUT_OFF, GREEN, paths=paths, approved=None)
    gh_api = GhApi(CUT_OFF_JOB)
    record, log = _outcome(tmp_path, gh_api, fakes)
    assert record["state"] == "success"
    assert fakes.dispatched == ["42"]
    assert gh_api.annotation_paths == ["repos/{owner}/{repo}/check-runs/9/annotations"]
    assert record["checkout_rerun"] == {
        "attempted": True,
        "run_ids": ["42"],
        "outcome": "success",
        "attempts": 1,
        "outcomes": ["success"],
    }
    assert "timing_rerun" not in record
    assert "rerunning a job that GitHub cancelled at its time limit during checkout (attempt 1 of 3): 42" in log
    assert "timing-gate" not in log
    reverified = reverify_final_head(record, APPROVED, FINAL)
    assert reverified["verdict"] == "green"
    assert reverified["checkout_rerun"] == record["checkout_rerun"]
    assert f"after 1 automatic rerun(s) {CHECKOUT_CLAUSE}" in reverified["report"]
    assert TIMING_CLAUSE not in reverified["report"]


def test_a_second_checkout_attempt_cut_off_by_the_job_limit_is_rerun(tmp_path: Path) -> None:
    job = _job(**_steps(("Checkout repository", "success"), (SECOND_CHECKOUT, "cancelled"), (CHECK_STEP, "skipped")))
    fakes = RerunFakes(CUT_OFF, CUT_OFF, GREEN)
    assert _outcome(tmp_path, GhApi(job), fakes)[0]["state"] == "success"
    assert fakes.dispatched == ["42"]


def test_the_head_is_red_and_names_the_job_after_three_reruns(tmp_path: Path) -> None:
    fakes = RerunFakes(CUT_OFF)
    record, _ = _outcome(tmp_path, GhApi(CUT_OFF_JOB), fakes)
    assert record["state"] == "failed"
    assert fakes.dispatched == ["42"] * 3
    assert record["checkout_rerun"]["outcomes"] == ["failed"] * 3
    reverified = reverify_final_head(record, APPROVED, FINAL)
    assert reverified["verdict"] == "red"
    assert f"after 3 automatic rerun(s) {CHECKOUT_CLAUSE}: {JOB}." in reverified["report"]


def test_a_rerun_that_cannot_be_dispatched_leaves_the_head_red_with_the_job_named(tmp_path: Path) -> None:
    fakes = RerunFakes(CUT_OFF, dispatch_ok=False)
    record, _ = _outcome(tmp_path, GhApi(CUT_OFF_JOB), fakes)
    assert (record["state"], record["failed_checks"]) == ("failed", [JOB])
    assert record["checkout_rerun"] == {"attempted": False, "reason": "the rerun could not be dispatched"}
    assert JOB in reverify_final_head(record, APPROVED, FINAL)["report"]


@pytest.mark.parametrize(
    "job",
    [
        _job(**_steps(("Checkout repository", "failure"), (CHECK_STEP, "skipped"))),
        _job(**_steps(("Checkout repository", "cancelled"), (CHECK_STEP, "failure"))),
        _job(**_steps(("Checkout repository", "success"), (CHECK_STEP, "cancelled"))),
        _job(**_steps(("Checkout repository", "cancelled"), (SECOND_CHECKOUT, "success"), (CHECK_STEP, "cancelled"))),
        _job(**_steps(("Checkout repository", "success"), (SECOND_CHECKOUT, "skipped"), (CHECK_STEP, "cancelled"))),
        _job(**_steps((CHECK_STEP, "cancelled"))),
        _job(),
        _job(conclusion="failure", **_steps(("Checkout repository", "cancelled"))),
        _job(name="another job", **_steps(("Checkout repository", "cancelled"))),
    ],
    ids=[
        "checkout-failed",
        "later-step-failed",
        "limit-in-the-check",
        "limit-after-the-second-checkout",
        "limit-in-the-check-without-a-second-checkout",
        "no-checkout-step",
        "no-steps",
        "job-failed",
        "job-not-found",
    ],
)
def test_any_other_end_of_the_job_gets_no_rerun(tmp_path: Path, job: dict) -> None:
    fakes = RerunFakes(CUT_OFF)
    _assert_red_without_rerun(tmp_path, GhApi(job), fakes)


@pytest.mark.parametrize("messages", [(NEWER_RUN,), (CANCELED,), (), (f"print: {TIME_LIMIT}",)])
def test_a_job_cancelled_for_another_reason_gets_no_rerun(tmp_path: Path, messages: tuple[str, ...]) -> None:
    fakes = RerunFakes(CUT_OFF)
    _assert_red_without_rerun(tmp_path, GhApi(CUT_OFF_JOB, messages=messages), fakes)


@pytest.mark.parametrize("annotations", ["", "not json", "null", "{}", '{"message": "Not Found"}', "[null]", "7"])
def test_unreadable_annotations_get_no_rerun(tmp_path: Path, annotations: str) -> None:
    fakes = RerunFakes(CUT_OFF)
    _assert_red_without_rerun(tmp_path, GhApi(CUT_OFF_JOB, annotations=annotations), fakes)


def test_an_annotation_lookup_that_fails_or_hangs_gets_no_rerun(tmp_path: Path) -> None:
    refused = GhApi(CUT_OFF_JOB)
    refused.annotations_exit = 1
    _assert_red_without_rerun(tmp_path, refused, RerunFakes(CUT_OFF))
    hanging = GhApi(CUT_OFF_JOB)
    hanging.annotations_error = subprocess.TimeoutExpired("gh", 30)
    _assert_red_without_rerun(tmp_path, hanging, RerunFakes(CUT_OFF))


def test_unreadable_steps_get_no_rerun(tmp_path: Path) -> None:
    fakes = RerunFakes(CUT_OFF)
    record = check_final_head_ci(_ctx(tmp_path), str(tmp_path), BRANCH, fakes.seams())
    assert (record["state"], record["failed_checks"], fakes.dispatched) == ("failed", [JOB], [])


@pytest.mark.parametrize("failed_step", ["Run unit tests", GATE])
def test_another_failed_check_of_the_same_head_gets_no_rerun(tmp_path: Path, failed_step: str) -> None:
    failed_job = _job(OTHER, "failure", **{failed_step: "failure"})
    both = summarise_ci_checks([_reported(JOB, "cancel"), _reported(OTHER, "fail", "43")])
    _assert_red_without_rerun(tmp_path, GhApi(CUT_OFF_JOB, failed_job), RerunFakes(both), JOB, OTHER)


@pytest.mark.parametrize(
    ("shard_conclusion", "shard_step"),
    [("failure", "Run unit tests"), ("failure", GATE), ("cancelled", "Run unit tests")],
)
def test_a_roll_up_cut_off_in_checkout_beside_a_red_shard_gets_no_rerun(
    tmp_path: Path, shard_conclusion: str, shard_step: str
) -> None:
    roll_up = _job(OTHER, **_steps(("Checkout repository", "cancelled")))
    shard = _job("unit-shard (ubuntu-latest, shard 1 of 1)", shard_conclusion, **{shard_step: shard_conclusion})
    fakes = RerunFakes(summarise_ci_checks([_reported(OTHER, "cancel")]), paths=CODE_PATHS)
    _assert_red_without_rerun(tmp_path, GhApi(roll_up, shard), fakes, OTHER)


def test_a_failed_check_hidden_behind_the_same_name_gets_no_rerun(tmp_path: Path) -> None:
    same_name = summarise_ci_checks([_reported(JOB, "cancel"), _reported(JOB, "fail", "43")])
    _assert_red_without_rerun(tmp_path, GhApi(CUT_OFF_JOB), RerunFakes(same_name))


def test_checks_pending_in_other_runs_do_not_hold_the_rerun_back(tmp_path: Path) -> None:
    waiting = summarise_ci_checks([_reported(JOB, "cancel"), _reported(OTHER, "pending", "43")])
    done = summarise_ci_checks([_reported(JOB, "pass"), _reported(OTHER, "pass", "43")])
    fakes = RerunFakes(waiting, waiting, done)
    record, _ = _outcome(tmp_path, GhApi(CUT_OFF_JOB), fakes)
    assert (record["state"], fakes.dispatched, fakes.sleeps) == ("success", ["42"], [])


def test_a_job_still_running_in_the_same_run_is_awaited_before_the_rerun(tmp_path: Path) -> None:
    waiting = summarise_ci_checks([_reported(JOB, "cancel"), _reported(OTHER, "pending")])
    ended = summarise_ci_checks([_reported(JOB, "cancel"), _reported(OTHER, "pass")])
    done = summarise_ci_checks([_reported(JOB, "pass"), _reported(OTHER, "pass")])
    fakes = RerunFakes(waiting, waiting, ended, done)
    record, _ = _outcome(tmp_path, GhApi(CUT_OFF_JOB), fakes)
    assert (record["state"], fakes.dispatched, len(fakes.sleeps)) == ("success", ["42"], 1)


def test_a_job_that_fails_while_the_run_is_awaited_stops_the_rerun(tmp_path: Path) -> None:
    waiting = summarise_ci_checks([_reported(JOB, "cancel"), _reported(OTHER, "pending")])
    broken = summarise_ci_checks([_reported(JOB, "cancel"), _reported(OTHER, "fail")])
    fakes = RerunFakes(waiting, waiting, broken)
    record, log = _outcome(tmp_path, GhApi(CUT_OFF_JOB), fakes)
    assert (record["state"], fakes.dispatched) == ("failed", [])
    assert f"no rerun, because another check failed: {OTHER}" in log


def test_a_run_that_never_ends_is_not_awaited_beyond_the_budget(tmp_path: Path) -> None:
    fakes = RerunFakes(summarise_ci_checks([_reported(JOB, "cancel"), _reported(OTHER, "pending")]))
    record, _ = _outcome(tmp_path, GhApi(CUT_OFF_JOB), fakes)
    assert (record["state"], fakes.dispatched, fakes.now) == ("failed", [], 600.0)


def test_a_timing_gate_failure_after_a_checkout_rerun_keeps_its_own_conditions_and_name(tmp_path: Path) -> None:
    slow_job = _job(conclusion="failure", **_steps(("Checkout repository", "success"), (GATE, "failure")))
    slow = summarise_ci_checks([_reported(JOB, "fail")])

    class SlowAfterRerun(RerunFakes):
        def rerun(self, run_id: str) -> bool:
            gh_api.jobs = [slow_job]
            return super().rerun(run_id)

    for paths, dispatched in (([], ["42", "42"]), (CODE_PATHS, ["42"])):
        gh_api = GhApi(CUT_OFF_JOB)
        fakes = SlowAfterRerun(CUT_OFF, CUT_OFF, slow, *([slow, GREEN] if not paths else []), paths=paths)
        record, _ = _outcome(tmp_path, gh_api, fakes)
        report = reverify_final_head(record, APPROVED, FINAL)["report"]
        assert fakes.dispatched == dispatched
        assert CHECKOUT_CLAUSE in report
        assert (TIMING_CLAUSE in report) is ("timing_rerun" in record) is (not paths)
