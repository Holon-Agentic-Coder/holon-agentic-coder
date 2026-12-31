from __future__ import annotations

import json
import re
import shlex
import subprocess
import sys
from functools import partial
from typing import Any

import pytest
from sandbox_executor.cli import main
from sandbox_executor.flow.github import ci_final_head
from sandbox_executor.flow.github.ci_failure_detail import gh_detail_lookup
from sandbox_executor.flow.github.ci_slowest_tests import gh_slowest_lookup
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.github.ci_wait_timing import _gh_timing_lookup
from sandbox_executor.flow.review import merged_head_gate
from sandbox_executor.ledger import read_merged_rows

from tests.cli.test_flow_background_fail_closed_cli import PASSING_CHECK, ReviewResumeRun, flow
from tests.cli.test_flow_resumed_review_cli import ScriptedAgents
from tests.flow.helpers import _git
from tests.flow.review.test_timing_gate_block import (
    JOB,
    OFFENDER,
    ROLLUP,
    RUN_ID,
    TARGET_FILES,
    TOUCHING_PATHS,
    WORKFLOW_PATH,
    TimedRunOnGitHub,
    commit_files,
    job_log,
    red_job,
    relative_error,
)
from tests.flow.sleep_patch import time_with_sleep

__all__ = ["flow"]

DOCS = "docs (ubuntu-latest)"
DOCS_RUN_ID = "78"
UNIT_RUN_ID = "100"
STATES = {"failure": ("fail", "FAILURE"), "success": ("pass", "SUCCESS"), "": ("pending", "IN_PROGRESS")}
ONLY_THE_GATE = "only the timing gate is red, also after the rerun"
TWO_RUNS = f"{ONLY_THE_GATE}: {JOB} (last two runs 1380 s and 1328 s, limit 1200 s)"
ALREADY_PUSHED = "the calibration commits are already pushed"
NOTHING_PUSHED = "nothing was calibrated or pushed"


def job_url(run_id: str) -> str:
    return f"https://github.com/o/r/actions/runs/{run_id}/job/1"


def finished_job(name: str, job_id: int, step: str, *, green: bool) -> dict[str, Any]:
    if green:
        return {"name": name, "databaseId": job_id, "conclusion": "success", "steps": []}
    return red_job(name, job_id, (step,))


class SlowJobOnGitHub:
    def __init__(self, flow: ReviewResumeRun) -> None:
        self._others = flow.hosting._answer
        self._origin = flow.repo.origin
        self._timed = TimedRunOnGitHub(jobs={}, logs={})
        self.check_name = JOB
        self.job_name = JOB
        self.passing_shard_name = "unit-shard (ubuntu-latest, shard 2 of 2)"
        self.offender = OFFENDER
        self._rerun_in_progress = False
        self.docs_are_red = False
        self.first_head_is_pending = False
        self.rerun_seconds: int | None = 1328
        self._first_head = ""
        self.commands: list[str] = []
        self.now = 0.0

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        self._rerun_in_progress = False

    def run_again(self, seconds: int | None) -> None:
        attempt = len(self._timed.jobs) + 1
        jobs = [finished_job(self.job_name, attempt, "Timing gate", green=seconds is None)]
        if self.check_name != self.job_name:
            jobs.extend(
                [
                    finished_job(self.passing_shard_name, attempt + 100, "Timing gate", green=True),
                    finished_job(self.check_name, attempt + 200, "Verify shard roll-up", green=seconds is None),
                ]
            )
        self._timed.jobs[attempt] = jobs
        self._timed.logs[str(attempt)] = job_log(relative_error(seconds or 0, self.offender), job=self.job_name)

    def reruns(self) -> list[str]:
        return [command for command in self.commands if command.startswith("run rerun")]

    def conclusions(self) -> dict[str, tuple[str, str]]:
        newest = self._timed.jobs[max(self._timed.jobs)][0]["conclusion"]
        docs = "failure" if self.docs_are_red else "success"
        checks = {
            RUN_ID: (self.check_name, "" if self._rerun_in_progress else newest),
            DOCS_RUN_ID: (DOCS, docs),
        }
        if self.check_name != PASSING_CHECK["name"]:
            checks[UNIT_RUN_ID] = (PASSING_CHECK["name"], "success")
        return checks

    def _listed(self) -> str:
        checks = []
        for run_id, (name, conclusion) in self.conclusions().items():
            bucket, state = STATES[conclusion]
            checks.append({**PASSING_CHECK, "name": name, "bucket": bucket, "state": state, "link": job_url(run_id)})
        return json.dumps(checks)

    def _of_head(self, sha: str, checks: str) -> str:
        if sha == _git(self._origin, "rev-parse", "main"):
            return ""
        self._first_head = self._first_head or sha
        pending = self.first_head_is_pending and sha == self._first_head
        rows = []
        for run_id, (name, settled) in self.conclusions().items():
            conclusion = "" if pending else settled
            status = "completed" if conclusion else "in_progress"
            known = {"id": int(run_id), "name": name, "status": status, "conclusion": conclusion}
            suite = {"head_sha": sha, "details_url": job_url(run_id), "check_suite_id": int(run_id)}
            rows.append(json.dumps({**known, **suite} if checks else {**known, "event": "pull_request"}))
        return "\n".join(rows)

    def _viewed(self, args: list[str]) -> str:
        if args[2] == DOCS_RUN_ID:
            docs = finished_job(DOCS, 9, "Build the docs", green=not self.docs_are_red)
            return json.dumps({"jobs": [docs]}) if "--json" in args else ""
        newest = max(self._timed.jobs)
        if "--attempt" in args:
            return str(self._timed(args))
        return json.dumps({"jobs": self._timed.jobs[newest]}) if "--json" in args else self._timed.logs[str(newest)]

    def _looked_up(self, args: list[str]) -> str:
        of_head = re.search(r"(?:/commits/|head_sha=)(\w+)(/check-suites|/check-runs)?", " ".join(args))
        return str(self._timed(args)) if of_head is None else self._of_head(of_head[1], of_head[2] or "")

    def answer(self, args: list[str]) -> tuple[int, str]:
        self.commands.append(shlex.join(args))
        if args[:3] == ["run", "rerun", RUN_ID]:
            self.run_again(self.rerun_seconds)
            self._rerun_in_progress = True
            return 0, ""
        if args[:2] == ["run", "view"] and args[2] in (RUN_ID, DOCS_RUN_ID):
            return 0, self._viewed(args)
        if args[:2] == ["run", "download"]:
            return 1, ""
        if args[:2] == ["pr", "checks"]:
            return 0, self._listed()
        return (0, self._looked_up(args)) if args[0] == "api" else self._others(args)


class SlowJobFlow:
    def __init__(self, flow: ReviewResumeRun) -> None:
        self.flow = flow
        self.ci = SlowJobOnGitHub(flow)
        self.agents = ScriptedAgents()
        self.agents.objecting = False
        self.branch = _git(flow.host, "rev-parse", "--abbrev-ref", "HEAD")
        self._iterations = 0

    def commit_on_target(self, files: dict[str, str]) -> None:
        host = self.flow.host
        _git(host, "checkout", "-q", "main")
        commit_files(host, files, "change the target branch")
        _git(host, "push", "-q", "origin", "main")
        _git(host, "checkout", "-q", self.branch)

    def touch(self, path: str) -> None:
        commit_files(self.flow.host, {path: f"{TARGET_FILES[path]}\n"}, "touch the job")
        _git(self.flow.host, "push", "-q", "origin", "HEAD")

    def commit_on_branch(self, files: dict[str, str]) -> None:
        commit_files(self.flow.host, files, "branch change")
        _git(self.flow.host, "push", "-q", "origin", "HEAD")

    def setup_target_files(self, files: dict[str, str]) -> None:
        self.commit_on_target(files)
        _git(self.flow.host, "merge", "-q", "--no-edit", "main")
        _git(self.flow.host, "push", "-q", "origin", "HEAD")

    def review(self) -> str:
        self._iterations += 3
        self.agents.handed = []
        self.ci.commands.clear()
        return self.flow.run("--max-review-iterations", str(self._iterations), switch=False).review_status

    def calibrate(self) -> int:
        self.agents.handed, self.agents.reviews = [], 0
        self.ci.commands.clear()
        resume = [
            "--checkpoint",
            str(self.flow.repo.checkpoint),
            "--from-stage",
            "calibrate",
            "--max-review-iterations",
            "3",
        ]
        self.flow.monkeypatch.setattr(sys, "argv", ["holon", "flow", *resume])
        with pytest.raises(SystemExit) as stopped:
            main()
        return int(stopped.value.code or 0)

    @property
    def saved(self) -> dict[str, Any]:
        return json.loads(self.flow.repo.checkpoint.read_bytes())["context"]

    @property
    def consensus(self) -> dict[str, Any]:
        return self.saved["stage_results"]["review"]["payload"]["consensus"]

    @property
    def head_judged_in_stage_5(self) -> str:
        return self.saved["stage_results"]["calibrate"]["payload"]["merged_head_ci"]["head_sha"]

    @property
    def on_hold(self) -> bool:
        return self.flow.hosting.comments[-1]["body"].startswith("**On Hold")

    @property
    def errors(self) -> dict[str, str]:
        return {stage: result["error"] or "" for stage, result in self.saved["stage_results"].items()}

    def routing_rows(self) -> list[dict[str, Any]]:
        rows = read_merged_rows(self.flow.ledger)
        return [row["ci_failure_routing"] for row in rows if "ci_failure_routing" in row]

    @property
    def plans(self) -> str:
        return _git(self.flow.repo.origin, "show", f"{self.branch}:holon-knowledge/ledger/plans.jsonl")

    @property
    def published_head(self) -> str:
        return _git(self.flow.repo.origin, "rev-parse", self.branch)

    def commits_waiting_for_a_push(self) -> list[str]:
        waiting = _git(self.flow.host, "rev-list", f"{self.published_head}..{self.branch}")
        return waiting.splitlines()

    def is_published(self, commit: str) -> bool:
        return commit in _git(self.flow.repo.origin, "rev-list", self.branch).splitlines()

    def resume_stage_5_while_still_red(self, seconds: int) -> None:
        self.ci.run_again(seconds)
        head = self.published_head
        assert self.calibrate() == 1
        assert f"and {seconds} s, limit 1200 s)" in self.errors["calibrate"]
        assert self.published_head == head
        assert self.ci.reruns() == [] and self.agents.handed == []

    def calibration_commits(self) -> list[str]:
        subjects = _git(self.flow.repo.origin, "log", "--format=%s", self.branch).splitlines()
        return [subject for subject in subjects if subject.startswith("chore(calibration)")]

    def approved_then_behind_the_target(self) -> None:
        self.ci.run_again(None)
        assert self.review() == "approved"
        self.commit_on_target({"README.md": "moved\n"})
        self.ci.run_again(1380)


@pytest.fixture
def slow(flow: ReviewResumeRun, monkeypatch: pytest.MonkeyPatch) -> SlowJobFlow:
    slow = SlowJobFlow(flow)
    slow.commit_on_target(TARGET_FILES)
    _git(flow.host, "merge", "-q", "--no-edit", "main")
    _git(flow.host, "push", "-q", "origin", "HEAD")
    flow.arrange()
    monkeypatch.setattr(slow.flow.hosting, "_answer", slow.ci.answer)
    monkeypatch.setattr("sandbox_executor.launcher.role_dispatch.dispatch_role_agent", slow.agents)
    # why: these lookups bound the real subprocess.run as a default at import, so they would miss the stand-in.
    for lookup in (gh_detail_lookup, gh_slowest_lookup, _gh_timing_lookup):
        monkeypatch.setattr(lookup, "__defaults__", (subprocess.run,))
    monkeypatch.setattr("sandbox_executor.calibration.run.format_calibration_report", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("sandbox_executor.flow.review.loop.time", time_with_sleep(slow.ci.sleep))
    policy = partial(CiWaitPolicy, clock=lambda: slow.ci.now, sleep=slow.ci.sleep)
    monkeypatch.setattr(merged_head_gate, "CiWaitPolicy", policy)
    monkeypatch.setattr(ci_final_head, "CiWaitPolicy", policy)
    return slow


def command_in(reason: str) -> list[str]:
    named = re.search(r"`gh (run rerun [^`]+)`", reason)
    assert named is not None
    return shlex.split(named[1])


def test_an_untouched_timing_gate_stops_the_review_without_a_resolver_or_an_approval(slow: SlowJobFlow) -> None:
    plans, touched = slow.plans, slow.saved["intent_data"]
    slow.ci.run_again(1380)

    assert slow.review() == "failed"

    assert slow.agents.handed == []
    assert (slow.plans, slow.saved["intent_data"]) == (plans, touched)
    assert slow.ci.reruns() == [f"run rerun {RUN_ID} --failed"]
    rerun, stop = slow.routing_rows()
    assert (rerun["decision"], stop["decision"]) == ("rerun", "block")
    assert stop["reason"].startswith(TWO_RUNS)
    assert stop["reason"] in slow.errors["review"]
    assert stop["reason"] in json.dumps(slow.saved["review_state"]["ci_routing"], ensure_ascii=False)

    assert slow.consensus["approved"] is False
    assert not [command for command in slow.ci.commands if "--approve" in command]
    assert slow.on_hold and slow.flow.hosting.ready_calls == []
    assert "calibrate" not in slow.saved["stage_results"]
    assert slow.ci.conclusions()[RUN_ID] == (JOB, "failure")


def test_reviewer_findings_and_a_real_failure_reach_the_resolver_without_the_untouched_gate(slow: SlowJobFlow) -> None:
    slow.ci.run_again(1380)
    slow.ci.docs_are_red = slow.agents.objecting = True

    assert slow.review() == "failed"

    handed = slow.agents.handed[0]
    assert any("problem in the handler" in summary for summary in handed)
    assert any(DOCS in summary for summary in handed) and not any(JOB in summary for summary in handed)
    assert slow.ci.reruns() == [] and ONLY_THE_GATE not in slow.errors["review"]


def test_a_touched_timing_gate_reaches_the_resolver_after_the_same_two_runs(slow: SlowJobFlow) -> None:
    slow.touch(TOUCHING_PATHS["imported-module"])
    slow.ci.run_again(1380)

    assert slow.review() == "failed"

    assert JOB in slow.agents.handed[0][0]
    assert ONLY_THE_GATE not in slow.errors["review"]


def test_the_named_command_and_a_green_run_let_the_resumed_review_approve(slow: SlowJobFlow) -> None:
    slow.ci.run_again(1380)
    assert slow.review() == "failed"
    judged = slow.consensus["target_commit"]

    assert command_in(slow.errors["review"]) == ["run", "rerun", RUN_ID, "--failed"]
    slow.ci.run_again(None)

    assert slow.review() == "approved"
    assert slow.consensus["target_commit"] == judged
    assert slow.agents.handed == [] and slow.ci.reruns() == []
    assert ONLY_THE_GATE not in json.dumps(
        [slow.saved["stage_results"]["review"], slow.saved["review_state"]["ci_routing"]]
    )


def test_a_resumed_review_that_is_still_red_stops_again_with_the_new_time(slow: SlowJobFlow) -> None:
    slow.ci.run_again(1380)
    assert slow.review() == "failed"
    slow.ci.run_again(1295)

    assert slow.review() == "failed"

    assert f"{ONLY_THE_GATE}: {JOB} (last two runs 1328 s and 1295 s, limit 1200 s)" in slow.errors["review"]
    assert slow.agents.handed == [] and slow.ci.reruns() == []
    assert any(command.startswith(f"run view {RUN_ID} --attempt 3 --log") for command in slow.ci.commands)


def test_stage_5_refuses_an_untouched_timing_gate_with_nothing_calibrated_or_pushed(slow: SlowJobFlow) -> None:
    slow.approved_then_behind_the_target()

    assert slow.calibrate() == 1

    assert TWO_RUNS in slow.errors["calibrate"]
    assert NOTHING_PUSHED in slow.errors["calibrate"]
    assert slow.published_head == slow.head_judged_in_stage_5
    assert slow.calibration_commits() == []
    assert (slow.agents.reviews, slow.agents.handed) == (0, [])
    assert slow.on_hold and slow.flow.hosting.ready_calls == []
    assert len(slow.ci.reruns()) == 1


def test_a_resumed_stage_5_that_is_still_red_pushes_nothing_until_a_green_run_lets_it_go_on(slow: SlowJobFlow) -> None:
    slow.approved_then_behind_the_target()
    assert slow.calibrate() == 1

    slow.resume_stage_5_while_still_red(1295)
    assert f"{ONLY_THE_GATE}: {JOB} (last two runs 1328 s and 1295 s, limit 1200 s)" in slow.errors["calibrate"]
    assert NOTHING_PUSHED in slow.errors["calibrate"] and slow.calibration_commits() == []
    waiting = slow.commits_waiting_for_a_push()
    assert waiting != []

    slow.resume_stage_5_while_still_red(1290)
    assert set(waiting) < set(slow.commits_waiting_for_a_push())
    waiting = slow.commits_waiting_for_a_push()

    slow.ci.run_again(None)
    assert slow.calibrate() == 0
    assert all(map(slow.is_published, waiting)) and slow.calibration_commits() != []
    assert slow.commits_waiting_for_a_push() == []


def test_a_resumed_stage_5_that_is_still_red_after_the_calibration_push_pushes_nothing_more(slow: SlowJobFlow) -> None:
    slow.approved_then_behind_the_target()
    slow.ci.first_head_is_pending = True
    assert slow.calibrate() == 1
    assert ALREADY_PUSHED in slow.errors["calibrate"]
    calibrated = slow.calibration_commits()

    slow.resume_stage_5_while_still_red(1295)

    assert ALREADY_PUSHED in slow.errors["calibrate"]
    assert NOTHING_PUSHED not in slow.errors["calibrate"]
    assert slow.saved["stage_results"]["calibrate"]["payload"]["calibration_pushed"] is True
    assert slow.calibration_commits() == calibrated != []
    assert slow.commits_waiting_for_a_push() != []


def test_stage_5_stops_after_the_push_when_the_checks_of_the_merged_head_were_still_running(slow: SlowJobFlow) -> None:
    slow.approved_then_behind_the_target()
    slow.ci.first_head_is_pending = True

    assert slow.calibrate() == 1

    assert TWO_RUNS in slow.errors["calibrate"]
    assert ALREADY_PUSHED in slow.errors["calibrate"] and NOTHING_PUSHED not in slow.errors["calibrate"]
    assert slow.published_head == slow.head_judged_in_stage_5
    assert slow.calibration_commits() != []
    assert (slow.agents.reviews, slow.agents.handed) == (0, [])
    assert slow.on_hold and slow.flow.hosting.ready_calls == []
    assert len(slow.ci.reruns()) == 1


def test_stage_5_calibrates_after_a_green_rerun_and_waits_for_the_checks_of_the_new_head(slow: SlowJobFlow) -> None:
    slow.approved_then_behind_the_target()
    slow.ci.rerun_seconds = None

    assert slow.calibrate() == 0

    assert len(slow.ci.reruns()) == 1 and slow.agents.handed == []
    assert slow.calibration_commits() != []
    assert slow.published_head == slow.head_judged_in_stage_5
    assert not slow.on_hold


def test_a_resumed_stage_5_makes_a_new_head_and_goes_on_with_the_checks_of_that_head(slow: SlowJobFlow) -> None:
    slow.approved_then_behind_the_target()
    assert slow.calibrate() == 1
    stopped_at = slow.published_head
    slow.ci.run_again(None)

    assert slow.calibrate() == 0

    judged = slow.head_judged_in_stage_5
    assert judged != stopped_at
    assert any(f"/commits/{judged}/check-runs" in command for command in slow.ci.commands)
    assert ONLY_THE_GATE not in json.dumps([slow.saved["stage_results"], slow.saved["review_state"]])
    assert not slow.on_hold


def test_stage_5_restarts_the_review_for_a_touched_timing_gate(slow: SlowJobFlow) -> None:
    slow.touch(TOUCHING_PATHS["imported-module"])
    slow.approved_then_behind_the_target()

    assert slow.calibrate() == 1

    assert JOB in slow.agents.handed[0][0]
    assert ONLY_THE_GATE not in slow.errors["review"]


def test_stage_5_hands_only_the_real_failure_beside_an_untouched_timing_gate_to_the_resolver(slow: SlowJobFlow) -> None:
    slow.approved_then_behind_the_target()
    slow.ci.docs_are_red = True

    assert slow.calibrate() == 1

    handed = [summary for finding in slow.agents.handed for summary in finding]
    assert handed and all(DOCS in summary and JOB not in summary for summary in handed)


SHARD_JOB_NAME = "unit-shard (ubuntu-latest, shard 1 of 2)"
SHARD_WORKFLOW = """name: Bench
on: pull_request
jobs:
  guard:
    name: Canary guard
    strategy:
      matrix:
        os: [ubuntu-latest]
    steps:
      - name: Run guard
        run: uv run pytest pkg/tests/test_guard.py -q
      - name: Timing gate
        run: python3 scripts/ci_timing_gate.py record
  unit-shard:
    name: unit-shard (${{ matrix.os }}, shard ${{ matrix.shard }} of 2)
    steps:
      - name: Run shard
        run: |
          python3 scripts/unit_test_shard.py --timings scripts/unit_test_timings.json
          uv run pytest
      - name: Timing gate
        run: python3 scripts/ci_timing_gate.py record
  unit:
    name: unit (ubuntu-latest)
    needs: unit-shard
"""
MAKE_WORKFLOW = """name: Bench
on: pull_request
jobs:
  guard:
    name: Canary guard
    strategy:
      matrix:
        os: [ubuntu-latest]
    steps:
      - name: Run guard
        run: uv run pytest pkg/tests/test_guard.py -q
      - name: Timing gate
        run: python3 scripts/ci_timing_gate.py record
  unit-shard:
    name: unit-shard (${{ matrix.os }}, shard ${{ matrix.shard }} of 2)
    steps:
      - run: make unit
      - name: Timing gate
        run: python3 scripts/ci_timing_gate.py record
  unit:
    name: unit (ubuntu-latest)
    needs: unit-shard
"""
SHARD_EXTRA_FILES = {
    WORKFLOW_PATH: SHARD_WORKFLOW,
    "Makefile": "unit:\n\tuv run pytest\n",
    "scripts/unit_test_timings.json": '{"tests.unit.test_slow::test_x": 1.0}\n',
    "scripts/unit_test_shard.py": "SHARDS = 2\n",
    "pkg/tests/unit/test_slow.py": "from tests.unit.direct_helper import build\n",
    "pkg/tests/unit/direct_helper.py": "from tests.unit.transitive_helper import leaf\ndef build(): ...\n",
    "pkg/tests/unit/transitive_helper.py": "def leaf(): ...\n",
    "pkg/tests/unit/unrelated_helper.py": "def unused(): ...\n",
}


def _configure_shard(slow: SlowJobFlow, workflow: str = SHARD_WORKFLOW) -> None:
    slow.setup_target_files({**SHARD_EXTRA_FILES, WORKFLOW_PATH: workflow})
    slow.ci.check_name = ROLLUP
    slow.ci.job_name = SHARD_JOB_NAME


@pytest.mark.parametrize(
    ("changed_path", "touched"),
    [
        ("pkg/tests/unit/direct_helper.py", True),
        ("pkg/tests/unit/transitive_helper.py", True),
        ("pkg/tests/unit/unrelated_helper.py", False),
    ],
    ids=["direct-helper", "transitive-helper", "unrelated-helper"],
)
def test_unit_shard_grown_test_helpers_route_to_resolver_or_stop(
    slow: SlowJobFlow, changed_path: str, touched: bool
) -> None:
    _configure_shard(slow)
    slow.commit_on_branch({changed_path: f"{SHARD_EXTRA_FILES[changed_path]}# changed\n"})
    slow.ci.run_again(1380)

    assert slow.review() == "failed"

    if touched:
        assert slow.ci.reruns()
        assert ROLLUP in slow.agents.handed[0][0]
        assert ONLY_THE_GATE not in slow.errors["review"]
    else:
        assert len(slow.ci.reruns()) == 1
        assert slow.agents.handed == []
        assert ONLY_THE_GATE in slow.errors["review"]


@pytest.mark.parametrize("using_job", [True, False], ids=["using-shard-job", "non-using-guard-job"])
def test_unit_test_timings_json_touches_only_using_job(slow: SlowJobFlow, using_job: bool) -> None:
    if using_job:
        _configure_shard(slow)
    else:
        slow.setup_target_files(SHARD_EXTRA_FILES)
    slow.commit_on_branch({"scripts/unit_test_timings.json": '{"tests.unit.test_slow::test_x": 2.0}\n'})
    slow.ci.run_again(1380)

    assert slow.review() == "failed"

    if using_job:
        assert slow.ci.reruns()
        assert ROLLUP in slow.agents.handed[0][0]
        assert ONLY_THE_GATE not in slow.errors["review"]
    else:
        assert len(slow.ci.reruns()) == 1
        assert slow.agents.handed == []
        assert ONLY_THE_GATE in slow.errors["review"]


@pytest.mark.parametrize("using_job", [True, False], ids=["using-shard-job", "non-using-guard-job"])
def test_unit_test_shard_py_touches_only_using_job(slow: SlowJobFlow, using_job: bool) -> None:
    if using_job:
        _configure_shard(slow)
    else:
        slow.setup_target_files(SHARD_EXTRA_FILES)
    slow.commit_on_branch({"scripts/unit_test_shard.py": "SHARDS = 4\n"})
    slow.ci.run_again(1380)

    assert slow.review() == "failed"

    if using_job:
        assert slow.ci.reruns()
        assert ROLLUP in slow.agents.handed[0][0]
        assert ONLY_THE_GATE not in slow.errors["review"]
    else:
        assert len(slow.ci.reruns()) == 1
        assert slow.agents.handed == []
        assert ONLY_THE_GATE in slow.errors["review"]


@pytest.mark.parametrize("using_job", [True, False], ids=["using-make-job", "non-using-guard-job"])
def test_makefile_touches_only_job_using_make(slow: SlowJobFlow, using_job: bool) -> None:
    if using_job:
        _configure_shard(slow, workflow=MAKE_WORKFLOW)
    else:
        slow.setup_target_files({**SHARD_EXTRA_FILES, WORKFLOW_PATH: MAKE_WORKFLOW})
    slow.commit_on_branch({"Makefile": "unit:\n\tuv run pytest -q\n"})
    slow.ci.run_again(1380)

    assert slow.review() == "failed"

    if using_job:
        assert slow.ci.reruns()
        assert ROLLUP in slow.agents.handed[0][0]
        assert ONLY_THE_GATE not in slow.errors["review"]
    else:
        assert len(slow.ci.reruns()) == 1
        assert slow.agents.handed == []
        assert ONLY_THE_GATE in slow.errors["review"]


def test_pytest_plugins_module_touches_timing_gate(slow: SlowJobFlow) -> None:
    slow.setup_target_files(
        {
            "pkg/tests/test_guard.py": 'pytest_plugins = ("tests.plugin_mod",)\n',
            "pkg/tests/plugin_mod.py": "VALUE = 1\n",
        }
    )
    slow.commit_on_branch({"pkg/tests/plugin_mod.py": "VALUE = 2\n"})
    slow.ci.run_again(1380)

    assert slow.review() == "failed"
    assert slow.ci.reruns()

    assert JOB in slow.agents.handed[0][0]
    assert ONLY_THE_GATE not in slow.errors["review"]


def test_literal_import_module_touches_timing_gate(slow: SlowJobFlow) -> None:
    slow.setup_target_files(
        {
            "pkg/tests/test_guard.py": 'import importlib\nimportlib.import_module("tests.dyn_mod")\n',
            "pkg/tests/dyn_mod.py": "VALUE = 1\n",
        }
    )
    slow.commit_on_branch({"pkg/tests/dyn_mod.py": "VALUE = 2\n"})
    slow.ci.run_again(1380)

    assert slow.review() == "failed"
    assert slow.ci.reruns()

    assert JOB in slow.agents.handed[0][0]
    assert ONLY_THE_GATE not in slow.errors["review"]
