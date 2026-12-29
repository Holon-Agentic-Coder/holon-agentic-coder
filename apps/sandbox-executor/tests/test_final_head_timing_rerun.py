from __future__ import annotations

import dataclasses
import json
import subprocess
from functools import partial
from pathlib import Path
from typing import NamedTuple

import pytest
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.context import FlowStage, StageResult, StageStatus
from sandbox_executor.flow.github import ci_reverify
from sandbox_executor.flow.github.ci_failure_detail import (
    STEP_LOOKUP_TIMEOUT_SECONDS,
    describe_failure,
    failure_detail,
    gh_detail_lookup,
)
from sandbox_executor.flow.github.ci_final_head import FinalHeadSeams, check_final_head_ci
from sandbox_executor.flow.github.ci_reverify import reverify_and_report, reverify_final_head
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy

from tests.flow.github.fake_github import FakeGitHub, ci_checks_payload

BRANCH = "I-1-x/P-2-y/E-3-z/_"
GATE = "CI Timing Gate (compare with main)"
APPROVED = "a" * 40
FINAL = "b" * 40
BOOKKEEPING = ["plans/P-1/plan.md", "executions/E-1.md", "holon-knowledge/notes/noise.md"]
CODE_PATHS = [
    "apps/sandbox-executor/src/sandbox_executor/flow/pipeline.py",
    "apps/sandbox-executor/tests/test_pipeline.py",
    ".github/workflows/test-unit.yml",
    "scripts/ci_timing_gate.py",
]


def _status(checks: list[dict], source: str = "github_cli") -> dict:
    failed = sum(c["bucket"] == "fail" for c in checks)
    pending = sum(c["bucket"] == "pending" for c in checks)
    return {
        "source": source,
        "total": len(checks),
        "failed": failed,
        "pending": pending,
        "all_passed": bool(checks) and not failed and not pending,
        "checks": checks,
    }


def _check(name: str, bucket: str, link: str | None = None) -> dict:
    link = link if link is not None else f"https://github.com/o/r/actions/runs/42/job/{name}"
    return {"name": name, "bucket": bucket, "link": link}


def _detail(name: str, steps: list[str] | None, seconds: float | None = 360.0) -> dict | None:
    if steps is None:
        return None
    gate = failure_detail(name, {"steps": [{"name": s, "conclusion": "failure"} for s in steps]})["timing_gate"]
    return {"name": name, "failed_steps": steps, "duration_seconds": seconds, "timing_gate": gate}


class RerunFakes:
    def __init__(
        self,
        *statuses: dict,
        steps: dict[str, list[str] | None] | None = None,
        paths: list[str] | None = BOOKKEEPING,
        dispatch_ok: bool = True,
        approved: str | None = APPROVED,
        final: str | None = FINAL,
    ) -> None:
        self.statuses = list(statuses)
        self.probes = 0
        self.now = 0.0
        self.sleeps: list[float] = []
        self.steps = steps or {}
        self.paths = paths
        self.dispatch_ok = dispatch_ok
        self.approved = approved
        self.final = final
        self.dispatched: list[str] = []
        self.diff_calls: list[tuple[str, str]] = []

    def probe(self) -> dict:
        self.probes += 1
        return self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def rerun(self, run_id: str) -> bool:
        self.dispatched.append(run_id)
        return self.dispatch_ok

    def changed(self, approved: str, head: str) -> list[str] | None:
        self.diff_calls.append((approved, head))
        return self.paths

    def seams(self, registration_timeout: float = 0.0) -> FinalHeadSeams:
        return FinalHeadSeams(
            policy=CiWaitPolicy(600.0, clock=lambda: self.now, sleep=self.sleep),
            probe=self.probe,
            detail_lookup=lambda check: _detail(check["name"], self.steps.get(check["name"])),
            registration_timeout=registration_timeout,
            pushed_head=lambda: None,
            pr_head=lambda: self.final,
            rerun_dispatcher=self.rerun,
            changed_paths=self.changed,
            approved_head=lambda: self.approved,
        )


def _ctx(tmp_path: Path) -> FlowContext:
    context = FlowContext(repo_dir=str(tmp_path), execution_branch=BRANCH, agent="a", model="m")
    context.stage_results["review"] = StageResult(
        stage=FlowStage.REVIEW,
        status=StageStatus.HALTED_FOR_HUMAN,
        payload={
            "consensus": {"approved": True, "target_commit": APPROVED, "pr_number": 7},
            "posting": {"dual_posted": True},
        },
    )
    return context


def _checked_record(
    tmp_path: Path, fakes: RerunFakes, state: str, dispatched: list[str], registration_timeout: float = 0.0
) -> dict:
    record = check_final_head_ci(_ctx(tmp_path), str(tmp_path), BRANCH, fakes.seams(registration_timeout))
    assert record["state"] == state
    assert fakes.dispatched == dispatched
    return record


_timing_failure = partial(RerunFakes, _status([_check("macos-unit", "fail")]), steps={"macos-unit": [GATE]})


def test_passing_rerun_turns_the_record_green_and_keeps_the_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fakes = RerunFakes(
        _status([_check("macos-unit", "fail")]),
        _status([_check("macos-unit", "pass")]),
        steps={"macos-unit": [GATE]},
    )
    record = _checked_record(tmp_path, fakes, "success", ["42"])
    assert record["timing_rerun"] == {
        "attempted": True,
        "run_ids": ["42"],
        "outcome": "success",
        "attempts": 1,
        "outcomes": ["success"],
    }
    assert fakes.diff_calls == [(APPROVED, FINAL)]
    context = _ctx(tmp_path)
    invalidated: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(ci_reverify, "published_head_of", lambda *_a, **_kw: FINAL)
    monkeypatch.setattr(ci_reverify, "invalidate_approval", lambda *a, **kw: invalidated.append((a, kw)))
    reverified = reverify_and_report(context, str(tmp_path), record, pushed=True)
    assert reverified["verdict"] == "green"
    assert "after one automatic rerun of the timing gate" in reverified["report"]
    assert invalidated == []


def test_the_existing_withdrawal_applies_after_the_third_failed_rerun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fakes = _timing_failure()
    record = _checked_record(tmp_path, fakes, "failed", ["42", "42", "42"])
    unretried = _checked_record(tmp_path, _timing_failure(paths=[*BOOKKEEPING, CODE_PATHS[0]]), "failed", [])
    assert record["failed_checks"] == ["macos-unit"]
    for key in ("state", "failed_checks", "failed_details"):
        assert record[key] == unretried[key]
    assert record["timing_rerun"] == {
        "attempted": True,
        "run_ids": ["42"],
        "outcome": "failed",
        "attempts": 3,
        "outcomes": ["failed", "failed", "failed"],
    }
    context = _ctx(tmp_path)
    invalidated: list[tuple[tuple, dict]] = []

    def _invalidate(*args, **kwargs):
        invalidated.append((args, kwargs))
        return {"posted": True}

    monkeypatch.setattr(ci_reverify, "published_head_of", lambda *_a, **_kw: FINAL)
    monkeypatch.setattr(ci_reverify, "invalidate_approval", _invalidate)
    reverified = reverify_and_report(context, str(tmp_path), record, pushed=True)
    assert reverified["verdict"] == "red"
    assert len(invalidated) == 1


@pytest.mark.parametrize("paths", [*([path] for path in CODE_PATHS), [*BOOKKEEPING, CODE_PATHS[0]]])
def test_a_head_with_a_changed_code_test_or_workflow_path_gets_no_rerun(tmp_path: Path, paths: list[str]) -> None:
    fakes = _timing_failure(paths=paths)
    record = _checked_record(tmp_path, fakes, "failed", [])
    assert "timing_rerun" not in record


@pytest.mark.parametrize("paths", [BOOKKEEPING, []])
def test_a_failed_then_passing_rerun_on_unchanged_code_is_green_after_two_attempts(
    tmp_path: Path, paths: list[str]
) -> None:
    failed, passed = _status([_check("macos-unit", "fail")]), _status([_check("macos-unit", "pass")])
    fakes = RerunFakes(failed, failed, failed, passed, steps={"macos-unit": [GATE]}, paths=paths)
    record = _checked_record(tmp_path, fakes, "success", ["42", "42"])
    assert record["timing_rerun"]["attempts"] == 2
    assert record["timing_rerun"]["outcomes"] == ["failed", "success"]
    assert record["timing_rerun"]["outcome"] == "success"
    assert fakes.probes == 5


def test_a_rerun_that_turns_into_a_mixed_failure_is_not_retried_again(tmp_path: Path) -> None:
    timing = _status([_check("macos-unit", "fail")])
    mixed = _status([_check("macos-unit", "fail"), _check("unit", "fail")])
    fakes = RerunFakes(timing, timing, mixed, steps={"macos-unit": [GATE], "unit": ["Run unit tests"]})
    record = _checked_record(tmp_path, fakes, "failed", ["42"])
    assert record["failed_checks"] == ["macos-unit", "unit"]
    assert record["timing_rerun"]["attempts"] == 1
    assert record["timing_rerun"]["outcomes"] == ["failed"]


def test_a_rerun_still_pending_at_the_budget_is_not_retried_again(tmp_path: Path) -> None:
    failed = _status([_check("macos-unit", "fail")])
    fakes = RerunFakes(failed, failed, _status([_check("macos-unit", "pending")]), steps={"macos-unit": [GATE]})
    record = _checked_record(tmp_path, fakes, "unknown", ["42"])
    assert record["timing_rerun"]["outcome"] == "unknown"
    assert record["timing_rerun"]["attempts"] == 1


def test_a_code_push_between_attempts_stops_the_loop(tmp_path: Path) -> None:
    class MovingHead(RerunFakes):
        def changed(self, approved: str, head: str) -> list[str] | None:
            self.diff_calls.append((approved, head))
            return BOOKKEEPING if len(self.diff_calls) == 1 else [CODE_PATHS[0]]

    fakes = MovingHead(_status([_check("macos-unit", "fail")]), steps={"macos-unit": [GATE]})
    record = _checked_record(tmp_path, fakes, "failed", ["42"])
    assert record["timing_rerun"]["attempts"] == 1
    assert len(fakes.diff_calls) == 2


def test_a_failed_second_dispatch_keeps_the_first_attempt_record(tmp_path: Path) -> None:
    class SecondDispatchFails(RerunFakes):
        def rerun(self, run_id: str) -> bool:
            self.dispatched.append(run_id)
            return len(self.dispatched) == 1

    fakes = SecondDispatchFails(_status([_check("macos-unit", "fail")]), steps={"macos-unit": [GATE]})
    record = _checked_record(tmp_path, fakes, "failed", ["42", "42"])
    assert record["timing_rerun"] == {
        "attempted": True,
        "run_ids": ["42"],
        "outcome": "failed",
        "attempts": 1,
        "outcomes": ["failed"],
        "reason": "the rerun could not be dispatched",
    }
    assert fakes.probes == 3


def test_a_workspace_survival_timing_gate_failure_is_rerun(tmp_path: Path) -> None:
    fakes = RerunFakes(
        _status([_check("Workspace survival", "fail")]),
        _status([_check("Workspace survival", "pass")]),
        steps={"Workspace survival": ["Timing gate"]},
    )
    record = _checked_record(tmp_path, fakes, "success", ["42"])
    assert record["timing_rerun"]["outcomes"] == ["success"]


@pytest.mark.parametrize(
    ("steps", "gate"),
    [
        (["Timing gate"], True),
        (["CI Timing Gate (Check <= 5 min)"], True),
        (["Timing gate", "Run stress tests"], False),
        (["Timing gate check"], False),
        ([], False),
    ],
)
def test_failure_detail_recognises_both_timing_gate_step_names(steps: list[str], gate: bool) -> None:
    job = {"steps": [{"name": s, "conclusion": "failure"} for s in steps]}
    assert failure_detail("Workspace survival", job)["timing_gate"] is gate


def test_non_timing_and_mixed_failures_get_no_rerun(tmp_path: Path) -> None:
    for steps in ({"macos-unit": ["Run unit tests"]}, {"macos-unit": [GATE, "Run unit tests"]}, {}):
        fakes = RerunFakes(_status([_check("macos-unit", "fail")]), steps=steps)
        record = _checked_record(tmp_path, fakes, "failed", [])
        assert "timing_rerun" not in record


def test_mixed_timing_and_test_check_failures_get_no_rerun(tmp_path: Path) -> None:
    fakes = RerunFakes(
        _status([_check("macos-unit", "fail"), _check("unit", "fail")]),
        steps={"macos-unit": [GATE], "unit": ["Run unit tests"]},
    )
    record = _checked_record(tmp_path, fakes, "failed", [])
    assert "timing_rerun" not in record


def test_undecidable_inputs_are_fail_closed(tmp_path: Path) -> None:
    unknown_head = _timing_failure(approved=None)
    assert "timing_rerun" not in _checked_record(tmp_path, unknown_head, "failed", [])
    assert unknown_head.diff_calls == []

    unresolvable_head = _timing_failure(final=None)
    assert "timing_rerun" not in _checked_record(tmp_path, unresolvable_head, "failed", [])
    assert unresolvable_head.diff_calls == []

    unreadable_diff = _timing_failure(paths=None)
    assert "timing_rerun" not in _checked_record(tmp_path, unreadable_diff, "failed", [])

    no_run_id = RerunFakes(
        _status([_check("macos-unit", "fail", link="https://example.com/not-a-run")]),
        steps={"macos-unit": [GATE]},
    )
    assert "timing_rerun" not in _checked_record(tmp_path, no_run_id, "failed", [])


def test_failed_dispatch_keeps_the_original_record_without_a_reprobe(tmp_path: Path) -> None:
    fakes = _timing_failure(dispatch_ok=False)
    record = _checked_record(tmp_path, fakes, "failed", ["42"])
    assert record["timing_rerun"] == {"attempted": False, "reason": "the rerun could not be dispatched"}
    assert fakes.probes == 1
    assert reverify_final_head(record, APPROVED, FINAL)["verdict"] == "red"


def test_checks_that_never_reregister_stop_after_the_bounded_dispatches(tmp_path: Path) -> None:
    fakes = _timing_failure()
    record = _checked_record(tmp_path, fakes, "failed", ["42", "42", "42"], registration_timeout=60.0)
    assert record["timing_rerun"]["outcome"] == "failed"
    assert fakes.sleeps
    assert fakes.now >= 180.0


def test_an_injected_adapter_reads_the_pr_head_probes_ci_and_dispatches_the_rerun(tmp_path: Path) -> None:
    fakes = RerunFakes(_status([]), steps={"macos-unit": [GATE]})
    github = FakeGitHub(
        checks_sequence=[ci_checks_payload(failed=1, names=["macos-unit"]), ci_checks_payload(passed=1)],
        head_sha=FINAL,
    )
    seams = dataclasses.replace(fakes.seams(), probe=None, pr_head=None, rerun_dispatcher=None, github=github)
    record = check_final_head_ci(_ctx(tmp_path), str(tmp_path), BRANCH, seams)
    assert record["state"] == "success"
    assert record["timing_rerun"] == {
        "attempted": True,
        "run_ids": ["100"],
        "outcome": "success",
        "attempts": 1,
        "outcomes": ["success"],
    }
    assert ("pr_head_sha", (BRANCH, STEP_LOOKUP_TIMEOUT_SECONDS)) in github.calls
    assert ("rerun_run", ("100", STEP_LOOKUP_TIMEOUT_SECONDS, True)) in github.calls
    assert fakes.diff_calls == [(APPROVED, FINAL)]
    assert set(github.methods()) == {"ci_checks", "pr_head_sha", "rerun_run"}


def test_an_adapter_whose_rerun_raises_is_a_failed_dispatch_not_an_unknown_record(tmp_path: Path) -> None:
    class RaisingRerun(FakeGitHub):
        def rerun_run(self, run_id: str, timeout: float | None = None, *, failed_only: bool = False) -> bool:
            self.calls.append(("rerun_run", (run_id, timeout, failed_only)))
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    fakes = _timing_failure()
    github = RaisingRerun(head_sha=FINAL)
    seams = dataclasses.replace(fakes.seams(), rerun_dispatcher=None, github=github)
    record = check_final_head_ci(_ctx(tmp_path), str(tmp_path), BRANCH, seams)
    assert record["state"] == "failed"
    assert record["timing_rerun"] == {"attempted": False, "reason": "the rerun could not be dispatched"}
    assert github.methods() == ["rerun_run"]
    assert fakes.probes == 1


def test_the_default_adapter_is_built_once_over_the_checkout_with_the_seam_proxy_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fakes = RerunFakes(_status([_check("unit", "pass")]))
    seams = dataclasses.replace(fakes.seams(), proxy_env={"HTTPS_PROXY": "p"})
    adapter_calls: list[tuple[tuple, dict]] = []

    def _fake_adapter(*args, **kwargs):
        adapter_calls.append((args, kwargs))
        return FakeGitHub()

    monkeypatch.setattr("sandbox_executor.flow.github.ci_final_head.GitHubAdapter", _fake_adapter)
    record = check_final_head_ci(_ctx(tmp_path), str(tmp_path), BRANCH, seams)
    assert record["state"] == "success"
    assert adapter_calls == [((str(tmp_path), {"HTTPS_PROXY": "p"}), {})]


def test_the_registration_wait_polls_the_injected_adapter(tmp_path: Path) -> None:
    fakes = RerunFakes(_status([]))
    github = FakeGitHub(checks_sequence=[None, ci_checks_payload(passed=1)], head_sha=FINAL)
    seams = dataclasses.replace(fakes.seams(registration_timeout=60.0), probe=None, pr_head=None, github=github)
    record = check_final_head_ci(_ctx(tmp_path), str(tmp_path), BRANCH, seams)
    assert record["state"] == "success"
    assert github.methods() == ["ci_checks"] * 3
    assert fakes.sleeps == []


def _fake_gh_run(jobs: list[dict]):
    payload = json.dumps({"jobs": jobs})
    return lambda *_args, **_kwargs: subprocess.CompletedProcess(args=["gh"], returncode=0, stdout=payload, stderr="")


def _shard_job(label: str, conclusion: str, *failed_steps: str, prefix: str = "unit-shard (ubuntu-latest, ") -> dict:
    steps = [{"name": step, "conclusion": "failure"} for step in failed_steps]
    return {"name": f"{prefix}shard {label})", "conclusion": conclusion, "steps": steps}


SLOW_SECOND_SHARD = _shard_job("2 of 3", "failure", GATE)
GREEN_THIRD_SHARD = _shard_job("3 of 3", "success")


def _failed_rollup_outcome(
    tmp_path: Path, failed_step: str, shard_jobs: list[dict], rollup_name: str = "unit (ubuntu-latest)"
) -> tuple[dict | None, dict, list[str]]:
    rollup_steps = [{"name": failed_step, "conclusion": "failure"}]
    jobs = [{"name": rollup_name, "conclusion": "failure", "steps": rollup_steps}, *shard_jobs]
    lookup = gh_detail_lookup(str(tmp_path), {}, run=_fake_gh_run(jobs))
    fakes = RerunFakes(_status([_check(rollup_name, "fail")]), _status([_check(rollup_name, "pass")]))
    seams = dataclasses.replace(fakes.seams(), detail_lookup=lookup)
    record = check_final_head_ci(_ctx(tmp_path), str(tmp_path), BRANCH, seams)
    return lookup(_check(rollup_name, "fail")), record, fakes.dispatched


ROLLUP_STEP_NAMES = pytest.mark.parametrize("rollup_step", ["Verify shard roll-up", "Run unit tests"])


class ShardedRollup(NamedTuple):
    name: str
    shard_prefix: str
    gate_step: str


SHARDED_ROLLUPS = pytest.mark.parametrize(
    "rollup",
    [
        ShardedRollup("unit (ubuntu-latest)", "unit-shard (ubuntu-latest, ", GATE),
        ShardedRollup("Workspace survival (ubuntu-latest)", "Workspace survival shard (ubuntu-latest, ", "Timing gate"),
    ],
    ids=["unit", "survival"],
)


@ROLLUP_STEP_NAMES
@SHARDED_ROLLUPS
@pytest.mark.parametrize("red_shards", [{2}, {1, 3}], ids=["one-slow-shard", "two-slow-shards"])
def test_rollup_timing_only_shard_failure_is_classified_and_rerun(
    tmp_path: Path, rollup: ShardedRollup, rollup_step: str, red_shards: set[int]
) -> None:
    shard_jobs = [
        _shard_job(f"{shard} of 3", "failure", rollup.gate_step, prefix=rollup.shard_prefix)
        if shard in red_shards
        else _shard_job(f"{shard} of 3", "success", prefix=rollup.shard_prefix)
        for shard in (1, 2, 3)
    ]
    detail, record, dispatched = _failed_rollup_outcome(tmp_path, rollup_step, shard_jobs, rollup.name)
    assert detail is not None
    assert detail["timing_gate"] is True
    assert record["state"] == "success"
    assert dispatched == ["42"]


@SHARDED_ROLLUPS
@pytest.mark.parametrize(
    "other_shards",
    [
        [("1 of 3", "success")],
        [("1 of 3", "success"), ("3 of 3", "")],
        [("1 of 3", "success"), ("1 of 3", "success")],
        [("1 of 3", "success"), ("2 of 3", "success"), ("3 of 3", "success")],
        [("1 of 3", "success"), ("3 of 4", "success")],
        [("1 of 3", "success"), ("4 of 3", "success")],
        [("1 of 3", "success"), ("${{ matrix.shard }} of ${{ matrix.shards }}", "success")],
    ],
    ids=[
        "third-not-reported",
        "third-still-runs",
        "duplicate-green-label",
        "duplicate-red-label",
        "two-totals",
        "label-out-of-range",
        "unfilled-label",
    ],
)
def test_timing_only_failure_beside_an_incomplete_matrix_gets_no_rerun(
    tmp_path: Path, rollup: ShardedRollup, other_shards: list[tuple[str, str]]
) -> None:
    shard_jobs = [
        _shard_job("2 of 3", "failure", rollup.gate_step, prefix=rollup.shard_prefix),
        *(_shard_job(label, conclusion, prefix=rollup.shard_prefix) for label, conclusion in other_shards),
    ]
    detail, record, dispatched = _failed_rollup_outcome(tmp_path, "Verify shard roll-up", shard_jobs, rollup.name)
    assert detail is not None
    assert (detail["failed_steps"], detail["timing_gate"]) == ([rollup.gate_step], False)
    assert record["state"] == "failed"
    assert dispatched == []


@pytest.mark.parametrize(
    ("shard_runs", "seconds", "described"),
    [
        ([("failure", "00:12:00"), ("failure", "00:19:06"), ("success", "00:25:00")], 1146.0, ", 19.1 min"),
        ([("failure", None), ("success", "00:25:00"), ("success", "00:25:00")], None, ""),
    ],
)
def test_rollup_timing_only_failure_reports_the_slowest_failed_shard(
    tmp_path: Path, shard_runs: list[tuple[str, str | None]], seconds: float | None, described: str
) -> None:
    rollup_name = "unit (ubuntu-latest)"
    started = "2026-01-01T00:00:00Z"
    rollup = {
        "name": rollup_name,
        "conclusion": "failure",
        "startedAt": started,
        "completedAt": "2026-01-01T00:00:06Z",
        "steps": [{"name": "Run unit tests", "conclusion": "failure"}],
    }
    shards = [
        {
            "name": f"unit-shard (ubuntu-latest, shard {index} of 3)",
            "conclusion": conclusion,
            "startedAt": started,
            "completedAt": completed and f"2026-01-01T{completed}Z",
            "steps": [{"name": GATE, "conclusion": conclusion}],
        }
        for index, (conclusion, completed) in enumerate(shard_runs, start=1)
    ]
    detail = gh_detail_lookup(str(tmp_path), {}, run=_fake_gh_run([rollup, *shards]))(_check(rollup_name, "fail"))
    assert detail is not None
    assert detail["duration_seconds"] == seconds
    assert describe_failure(detail) == f"{rollup_name} (CI Timing Gate{described})"


@ROLLUP_STEP_NAMES
@pytest.mark.parametrize(
    "shard_jobs",
    [
        [_shard_job("1 of 3", "failure", "Run unit tests"), SLOW_SECOND_SHARD, GREEN_THIRD_SHARD],
        [_shard_job("1 of 3", "cancelled"), SLOW_SECOND_SHARD, GREEN_THIRD_SHARD],
        [_shard_job("1 of 3", "timed_out"), SLOW_SECOND_SHARD, GREEN_THIRD_SHARD],
        [_shard_job("1 of 3", "skipped"), SLOW_SECOND_SHARD, GREEN_THIRD_SHARD],
        [],
    ],
)
def test_rollup_non_timing_and_incomplete_shard_failures_fail_closed(
    tmp_path: Path, shard_jobs: list[dict], rollup_step: str
) -> None:
    detail, record, dispatched = _failed_rollup_outcome(tmp_path, rollup_step, shard_jobs)
    assert detail is not None
    assert detail["timing_gate"] is False
    assert record["state"] == "failed"
    assert dispatched == []
    assert "timing_rerun" not in record


def test_rollup_failure_in_another_step_gets_no_rerun(tmp_path: Path) -> None:
    shard_jobs = [_shard_job("1 of 3", "success"), SLOW_SECOND_SHARD, GREEN_THIRD_SHARD]
    detail, record, dispatched = _failed_rollup_outcome(tmp_path, "Checkout", shard_jobs)
    assert detail is not None
    assert detail["timing_gate"] is False
    assert record["state"] == "failed"
    assert dispatched == []
    assert "timing_rerun" not in record
