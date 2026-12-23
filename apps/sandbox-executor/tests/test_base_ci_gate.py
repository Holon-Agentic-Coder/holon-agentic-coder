from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.base_ci_gate import (
    BASE_CI_PENDING_ENV,
    BASE_CI_POLL_SECONDS,
    BASE_CI_WAIT_SECONDS,
    BaseCiSeams,
    BaseCiVerdict,
    base_branch,
    check_base_ci,
    check_branch_base_ci,
    child_repairs_base,
    guard_stage_runner,
    is_github_origin,
    pending_wait_seconds,
)
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.github import ci_head_checks

GITHUB_ORIGIN = "https://github.com/holon-test/example.git"
HEAD = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
STARTING_HEAD = "11223344556677889900aabbccddeeff11223344"
PLAN_BRANCH = "I-1-parent/P-2-CLA/_"


def _check(name: str, status: str = "completed", conclusion: str = "success") -> dict[str, Any]:
    return {"name": name, "status": status, "conclusion": conclusion, "suite_status": status}


GREEN_CHECKS = [_check("hygiene"), _check("unit")]
FAILED_CHECKS = [_check("hygiene"), _check("unit", conclusion="failure")]
CANCELLED_CHECKS = [_check("unit", conclusion="cancelled")]
PENDING_CHECKS = [_check("hygiene"), _check("unit", status="in_progress", conclusion="")]
FAILED_AND_PENDING_CHECKS = [
    _check("hygiene", conclusion="failure"),
    _check("macos", status="in_progress", conclusion=""),
]
CANCELLED_AND_PENDING_CHECKS = [
    _check("hygiene", conclusion="cancelled"),
    _check("macos", status="in_progress", conclusion=""),
]


@dataclass
class FakeBase:
    answers: list[list[dict[str, Any]] | None]
    origin: str | None = GITHUB_ORIGIN
    fetch_ok: bool = True
    sha: str | None = HEAD
    starting_sha: str | None = None
    answers_by_sha: dict[str, list[list[dict[str, Any]] | None]] = field(default_factory=dict)
    now: float = 0.0
    sleeps: list[float] = field(default_factory=list)
    fetched: list[str] = field(default_factory=list)
    probed: list[str] = field(default_factory=list)

    def probe(self, sha: str) -> list[dict[str, Any]] | None:
        self.probed.append(sha)
        queue = self.answers_by_sha.get(sha, self.answers)
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def fetch(self, _repo_dir: str, branch: str) -> bool:
        self.fetched.append(branch)
        return self.fetch_ok

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def seams(self) -> BaseCiSeams:
        return BaseCiSeams(
            origin_url=lambda _repo_dir: self.origin,
            fetch=self.fetch,
            head_sha=lambda _repo_dir, _branch: self.sha,
            probe=self.probe,
            clock=lambda: self.now,
            sleep=self.sleep,
            starting_base_sha=lambda _repo_dir, _branch: self.starting_sha,
        )


def _gate(tmp_path: Path, base: FakeBase, dry_run: bool = False, **intent: Any) -> tuple[BaseCiVerdict, list[str]]:
    context = FlowContext(target_worktree=str(tmp_path), intent_data=intent, dry_run=dry_run, token_reduce=False)
    return check_base_ci(context, ci_head_checks, base.seams()), context.logs


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("main", "main"),
        ("refs/heads/release", "release"),
        ("refs/remotes/origin/dev", "dev"),
        ("origin/main", "main"),
        (PLAN_BRANCH, PLAN_BRANCH),
        ("", "main"),
        (None, "main"),
    ],
)
def test_base_branch_strips_one_prefix_and_defaults_to_main(target: str | None, expected: str) -> None:
    assert base_branch({"target_branch": target}) == expected


def test_base_branch_without_target_is_main() -> None:
    assert base_branch({}) == "main"


@pytest.mark.parametrize(
    "url",
    [
        GITHUB_ORIGIN,
        "ssh://git@github.com/o/r.git",
        "git@github.com:o/r.git",
        "github.com:o/r",
        "http://GitHub.com/o/r",
    ],
)
def test_github_origins_are_recognised(url: str) -> None:
    assert is_github_origin(url)


@pytest.mark.parametrize(
    "url", ["/tmp/origin.git", "file:///tmp/origin.git", "https://gitlab.com/o/r.git", "../origin", "", None]
)
def test_other_origins_are_not_github(url: str | None) -> None:
    assert not is_github_origin(url)


def test_green_main_proceeds_and_logs_branch_sha_and_verdict(tmp_path: Path) -> None:
    verdict, logs = _gate(tmp_path, FakeBase([GREEN_CHECKS]))
    assert (verdict.verdict, verdict.proceed, verdict.head_sha) == ("green", True, HEAD)
    assert len(logs) == 1
    assert "Base CI gate: main a1b2c3d green; proceeding" in logs[0]


def test_failed_main_refuses_naming_the_failing_checks(tmp_path: Path) -> None:
    verdict, logs = _gate(tmp_path, FakeBase([FAILED_CHECKS]))
    assert (verdict.verdict, verdict.proceed, verdict.failing_checks) == ("failed", False, ("unit",))
    assert verdict.message() == "base main a1b2c3d is failed: unit"
    assert "refusing" in logs[0]


def test_failed_main_proceeds_for_the_repair_intent(tmp_path: Path) -> None:
    verdict, logs = _gate(tmp_path, FakeBase([FAILED_CHECKS]), repairs_base=True)
    assert (verdict.proceed, verdict.repairs_base) == (True, True)
    assert "proceeding because repairs_base is true" in logs[0]


@pytest.mark.parametrize("value", ["true", 1, "TRACK-1"])
def test_only_the_boolean_true_exempts(tmp_path: Path, value: Any) -> None:
    verdict, _logs = _gate(tmp_path, FakeBase([FAILED_CHECKS]), repairs_base=value)
    assert (verdict.proceed, verdict.repairs_base) == (False, False)


def test_cancelled_main_refuses(tmp_path: Path) -> None:
    verdict, _logs = _gate(tmp_path, FakeBase([CANCELLED_CHECKS]))
    assert (verdict.verdict, verdict.proceed, verdict.failing_checks) == ("cancelled", False, ("unit",))


def test_pending_that_turns_green_proceeds_after_the_polls(tmp_path: Path) -> None:
    base = FakeBase([PENDING_CHECKS, PENDING_CHECKS, GREEN_CHECKS])
    verdict, _logs = _gate(tmp_path, base)
    assert (verdict.verdict, verdict.proceed) == ("green", True)
    assert base.sleeps == [BASE_CI_POLL_SECONDS, BASE_CI_POLL_SECONDS]


def test_pending_past_the_deadline_refuses_naming_the_pending_checks(tmp_path: Path) -> None:
    base = FakeBase([PENDING_CHECKS])
    verdict, logs = _gate(tmp_path, base)
    assert BASE_CI_WAIT_SECONDS >= 1200
    assert (verdict.verdict, verdict.proceed, verdict.pending_checks) == ("pending", False, ("unit",))
    assert sum(base.sleeps) == BASE_CI_WAIT_SECONDS
    assert f"base main a1b2c3d is pending after {BASE_CI_WAIT_SECONDS} s: unit" in logs[0]


def test_pending_past_the_deadline_proceeds_for_the_repair_intent(tmp_path: Path) -> None:
    base = FakeBase([PENDING_CHECKS])
    verdict, _logs = _gate(tmp_path, base, repairs_base=True)
    assert (verdict.verdict, verdict.proceed) == ("pending", True)
    assert sum(base.sleeps) == BASE_CI_WAIT_SECONDS


def test_no_checks_on_main_count_as_pending(tmp_path: Path) -> None:
    base = FakeBase([[]])
    verdict, _logs = _gate(tmp_path, base)
    assert (verdict.verdict, verdict.proceed) == ("pending", False)
    assert sum(base.sleeps) == BASE_CI_WAIT_SECONDS


@pytest.mark.parametrize(
    "base",
    [FakeBase([GREEN_CHECKS], fetch_ok=False), FakeBase([GREEN_CHECKS], sha=None), FakeBase([None])],
    ids=["fetch-fails", "no-head-sha", "probe-none"],
)
@pytest.mark.parametrize("repairs", [False, True])
def test_unreadable_base_refuses_even_the_repair_intent(tmp_path: Path, base: FakeBase, repairs: bool) -> None:
    verdict, _logs = _gate(tmp_path, base, repairs_base=repairs)
    assert (verdict.verdict, verdict.proceed) == ("unreadable", False)


def test_probe_lost_during_the_wait_is_unreadable(tmp_path: Path) -> None:
    verdict, _logs = _gate(tmp_path, FakeBase([PENDING_CHECKS, None]), repairs_base=True)
    assert (verdict.verdict, verdict.proceed, verdict.pending_checks) == ("unreadable", False, ())


@pytest.mark.parametrize(
    ("answers", "expected_verdict", "expected_wait"),
    [
        ([GREEN_CHECKS], "green", 0.0),
        ([PENDING_CHECKS, PENDING_CHECKS, GREEN_CHECKS], "green", 60.0),
        ([PENDING_CHECKS, FAILED_CHECKS], "failed", 30.0),
        ([PENDING_CHECKS, None], "unreadable", 30.0),
        ([PENDING_CHECKS], "pending", 75.0),
    ],
    ids=["green-at-once", "pending-then-green", "pending-then-failed", "pending-then-unreadable", "past-the-deadline"],
)
def test_verdict_reports_the_seconds_waited(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    answers: list[list[dict[str, Any]] | None],
    expected_verdict: str,
    expected_wait: float,
) -> None:
    monkeypatch.setenv(BASE_CI_PENDING_ENV, "75")
    verdict, _logs = _gate(tmp_path, FakeBase(answers))
    assert (verdict.verdict, verdict.waited_seconds) == (expected_verdict, expected_wait)


def test_child_base_without_checks_proceeds_with_no_ci_recorded(tmp_path: Path) -> None:
    base = FakeBase([[]])
    verdict, logs = _gate(tmp_path, base, target_branch=PLAN_BRANCH)
    assert (verdict.branch, verdict.verdict, verdict.proceed) == (PLAN_BRANCH, "no_ci_recorded", True)
    assert base.fetched == [PLAN_BRANCH]
    assert base.sleeps == []
    assert "no CI recorded on base head; proceeding" in logs[0]


@pytest.mark.parametrize(
    ("checks", "expected"), [(FAILED_CHECKS, "failed"), (PENDING_CHECKS, "pending"), (None, "unreadable")]
)
def test_child_base_with_red_pending_or_unreadable_checks_refuses(
    tmp_path: Path, checks: list[dict[str, Any]] | None, expected: str
) -> None:
    verdict, _logs = _gate(tmp_path, FakeBase([checks]), target_branch=PLAN_BRANCH)
    assert (verdict.branch, verdict.verdict, verdict.proceed) == (PLAN_BRANCH, expected, False)


def test_non_github_origin_proceeds_without_fetch_or_probe(tmp_path: Path) -> None:
    base = FakeBase([FAILED_CHECKS], origin="/srv/origin.git")
    verdict, logs = _gate(tmp_path, base)
    assert (verdict.verdict, verdict.proceed) == ("not_github", True)
    assert (base.fetched, base.probed) == ([], [])
    assert "not a GitHub origin; no CI service to read; proceeding" in logs[0]


def test_worktree_without_origin_remote_proceeds_without_fetch_or_probe(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    base = FakeBase([FAILED_CHECKS])
    seams = BaseCiSeams(fetch=base.fetch, probe=base.probe, clock=lambda: base.now, sleep=base.sleep)
    verdict = check_base_ci(FlowContext(target_worktree=str(tmp_path), token_reduce=False), ci_head_checks, seams)
    assert (verdict.verdict, verdict.proceed) == ("not_github", True)
    assert (base.fetched, base.probed) == ([], [])


def test_dry_run_logs_a_failed_base_and_proceeds(tmp_path: Path) -> None:
    verdict, logs = _gate(tmp_path, FakeBase([FAILED_CHECKS]), dry_run=True)
    assert (verdict.verdict, verdict.proceed) == ("failed", True)
    assert "base main a1b2c3d is failed: unit; dry run; not refusing" in logs[0]


def test_dry_run_on_pending_checks_logs_the_first_reading_without_waiting(tmp_path: Path) -> None:
    base = FakeBase([PENDING_CHECKS, GREEN_CHECKS])
    verdict, logs = _gate(tmp_path, base, dry_run=True)
    assert (verdict.verdict, verdict.proceed, verdict.pending_checks) == ("pending", True, ("unit",))
    assert base.sleeps == []
    assert base.probed == [HEAD]
    assert verdict.waited_seconds == 0.0
    assert "base main a1b2c3d is pending: unit; dry run; not refusing" in logs[0]


def test_record_has_exactly_the_six_keys() -> None:
    verdict = BaseCiVerdict(
        branch="main", head_sha=HEAD, verdict="pending", pending_checks=("unit",), repairs_base=True, proceed=True
    )
    assert verdict.as_record() == {
        "branch": "main",
        "head_sha": HEAD,
        "verdict": "pending",
        "failing_checks": [],
        "pending_checks": ["unit"],
        "repairs_base": True,
    }


@dataclass
class GuardProbe:
    verdict: BaseCiVerdict
    gated: list[str] = field(default_factory=list)
    ran: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.guarded = guard_stage_runner(
            self.runner, self.gate, lambda context, verdict: f"refused {context}: {verdict.verdict}"
        )

    def gate(self, context: str) -> BaseCiVerdict:
        self.gated.append(context)
        return self.verdict

    def runner(self, context: str, **options: Any) -> str:
        self.ran.append((context, options))
        return "ran"


def test_guard_returns_the_refusal_without_running_the_stage() -> None:
    guard = GuardProbe(BaseCiVerdict(branch="main", head_sha=HEAD, verdict="failed", proceed=False))
    assert guard.guarded("ctx") == "refused ctx: failed"
    assert guard.ran == []
    assert guard.gated == ["ctx"]


def test_guard_forwards_options_and_result_when_the_base_allows() -> None:
    guard = GuardProbe(BaseCiVerdict(branch="main", head_sha=HEAD, verdict="green"))
    assert guard.guarded("ctx", resume_partial=True) == "ran"
    assert guard.guarded("ctx") == "ran"
    assert guard.ran == [("ctx", {"resume_partial": True}), ("ctx", {})]
    assert guard.gated == ["ctx", "ctx"]


@pytest.mark.parametrize(("proceed", "expected_outcome"), [(True, "ran"), (False, "refused ctx: failed")])
def test_guard_records_the_outcome_with_its_verdict(proceed: bool, expected_outcome: str) -> None:
    verdict = BaseCiVerdict(branch="main", head_sha=HEAD, verdict="failed", proceed=proceed, waited_seconds=30.0)
    probe = GuardProbe(verdict)
    recorded: list[tuple[str, BaseCiVerdict]] = []

    def record(outcome: str, gate_verdict: BaseCiVerdict) -> str:
        recorded.append((outcome, gate_verdict))
        return f"recorded {outcome}"

    guarded = guard_stage_runner(probe.runner, probe.gate, lambda _context, _verdict: "refused ctx: failed", record)
    assert guarded("ctx") == f"recorded {expected_outcome}"
    assert recorded == [(expected_outcome, verdict)]


@pytest.mark.parametrize(
    ("parent", "item", "expected"),
    [
        ({"repairs_base": True}, None, True),
        ({"repairs_base": True}, {"repairs_base": False}, True),
        ({}, {"repairs_base": True}, True),
        ({"repairs_base": False}, {"repairs_base": True}, True),
        ({}, {}, False),
        ({"repairs_base": "true"}, {"repairs_base": 1}, False),
        ({"repairs_base": "TRACK-1"}, {"repairs_base": "true"}, False),
    ],
)
def test_child_repairs_base_requires_boolean_true_on_parent_or_item(
    parent: dict[str, Any], item: dict[str, Any] | None, expected: bool
) -> None:
    assert child_repairs_base(parent, item) is expected


@pytest.mark.parametrize(
    ("checks", "repair", "expected_verdict", "expected_proceed"),
    [
        (FAILED_CHECKS, False, "failed", False),
        (PENDING_CHECKS, False, "pending", False),
        (None, False, "unreadable", False),
        (FAILED_CHECKS, True, "failed", True),
        (PENDING_CHECKS, True, "pending", True),
        (None, True, "unreadable", False),
    ],
)
def test_check_branch_base_ci_gates_explicit_branch_without_mutating_context(
    tmp_path: Path,
    checks: list[dict[str, Any]] | None,
    repair: bool,
    expected_verdict: str,
    expected_proceed: bool,
) -> None:
    original_intent = {"slug": "parent", "target_branch": "main"}
    context = FlowContext(target_worktree=str(tmp_path), intent_data=dict(original_intent), token_reduce=False)
    base = FakeBase([checks])
    verdict = check_branch_base_ci(context, PLAN_BRANCH, repair=repair, head_checks=ci_head_checks, seams=base.seams())
    assert (verdict.branch, verdict.verdict, verdict.proceed, verdict.repairs_base) == (
        PLAN_BRANCH,
        expected_verdict,
        expected_proceed,
        repair,
    )
    assert base.fetched == [PLAN_BRANCH]
    assert context.intent_data == original_intent


def test_default_pending_budget_waits_past_600_seconds_until_green(tmp_path: Path) -> None:
    polls_to_900s = 900 // BASE_CI_POLL_SECONDS
    base = FakeBase([PENDING_CHECKS] * polls_to_900s + [GREEN_CHECKS])
    verdict, _logs = _gate(tmp_path, base)
    assert (verdict.verdict, verdict.proceed) == ("green", True)
    assert sum(base.sleeps) == 900


@pytest.mark.parametrize("configured", [180, 1500])
def test_pending_budget_env_overrides_wait_ceiling_and_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, configured: int
) -> None:
    monkeypatch.setenv(BASE_CI_PENDING_ENV, str(configured))
    base = FakeBase([PENDING_CHECKS])
    verdict, logs = _gate(tmp_path, base)
    assert (verdict.verdict, verdict.proceed, verdict.wait_seconds) == ("pending", False, configured)
    assert sum(base.sleeps) == configured
    assert f"base main a1b2c3d is pending after {configured} s: unit" in logs[0]


@pytest.mark.parametrize("raw", ["", "0", "-30", "abc"])
def test_invalid_pending_budget_env_falls_back_to_default(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv(BASE_CI_PENDING_ENV, raw)
    assert pending_wait_seconds() == BASE_CI_WAIT_SECONDS


def test_failed_check_alongside_pending_refuses_immediately_without_sleeping(tmp_path: Path) -> None:
    base = FakeBase([FAILED_AND_PENDING_CHECKS])
    verdict, _logs = _gate(tmp_path, base)
    assert (verdict.verdict, verdict.proceed, verdict.failing_checks) == ("failed", False, ("hygiene",))
    assert base.sleeps == []


def test_cancelled_check_alongside_pending_refuses_immediately_without_sleeping(tmp_path: Path) -> None:
    base = FakeBase([CANCELLED_AND_PENDING_CHECKS])
    verdict, _logs = _gate(tmp_path, base)
    assert (verdict.verdict, verdict.proceed, verdict.failing_checks) == ("cancelled", False, ("hygiene",))
    assert base.sleeps == []


@pytest.mark.parametrize(
    ("next_checks", "expected_verdict"),
    [(FAILED_AND_PENDING_CHECKS, "failed"), (CANCELLED_AND_PENDING_CHECKS, "cancelled")],
)
def test_pending_transitioning_to_failed_or_cancelled_stops_polling_immediately(
    tmp_path: Path,
    next_checks: list[dict[str, Any]],
    expected_verdict: str,
) -> None:
    base = FakeBase([PENDING_CHECKS, next_checks])
    verdict, _logs = _gate(tmp_path, base)
    assert (verdict.verdict, verdict.proceed) == (expected_verdict, False)
    assert base.sleeps == [BASE_CI_POLL_SECONDS]


def _planned_context(tmp_path: Path, *, via: str) -> FlowContext:
    context = FlowContext(target_worktree=str(tmp_path), token_reduce=False)
    if via == "plan_branch":
        context.plan_branch = PLAN_BRANCH
    else:
        context.stage_results["plan"] = StageResult(stage=FlowStage.PLAN, status=StageStatus.SUCCESS)
    return context


@pytest.mark.parametrize("via", ["plan_branch", "stage_results"])
def test_already_planned_flow_proceeds_when_starting_base_is_green_and_newer_main_is_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, via: str
) -> None:
    monkeypatch.setenv(BASE_CI_PENDING_ENV, "60")
    context = _planned_context(tmp_path, via=via)
    base = FakeBase(
        [PENDING_CHECKS],
        starting_sha=STARTING_HEAD,
        answers_by_sha={HEAD: [PENDING_CHECKS], STARTING_HEAD: [GREEN_CHECKS]},
    )
    verdict = check_base_ci(context, ci_head_checks, base.seams())
    assert (verdict.verdict, verdict.proceed, verdict.starting_base_sha) == ("pending", True, STARTING_HEAD)
    assert sum(base.sleeps) == 60
    assert "proceeding because starting base 1122334 is green" in context.logs[0]


@pytest.mark.parametrize(
    ("head_checks", "starting_sha", "starting_checks"),
    [
        (FAILED_AND_PENDING_CHECKS, STARTING_HEAD, GREEN_CHECKS),
        (CANCELLED_AND_PENDING_CHECKS, STARTING_HEAD, GREEN_CHECKS),
        (PENDING_CHECKS, HEAD, GREEN_CHECKS),
        (PENDING_CHECKS, STARTING_HEAD, FAILED_CHECKS),
        (PENDING_CHECKS, STARTING_HEAD, CANCELLED_CHECKS),
        (PENDING_CHECKS, STARTING_HEAD, PENDING_CHECKS),
        (PENDING_CHECKS, STARTING_HEAD, []),
        (PENDING_CHECKS, STARTING_HEAD, None),
        (PENDING_CHECKS, None, GREEN_CHECKS),
    ],
    ids=[
        "head-failed",
        "head-cancelled",
        "same-sha",
        "starting-failed",
        "starting-cancelled",
        "starting-pending",
        "starting-empty",
        "starting-none-probe",
        "starting-sha-none",
    ],
)
def test_already_planned_flow_refuses_fail_closed_when_grace_invariants_do_not_hold(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    head_checks: list[dict[str, Any]],
    starting_sha: str | None,
    starting_checks: list[dict[str, Any]] | None,
) -> None:
    monkeypatch.setenv(BASE_CI_PENDING_ENV, "60")
    context = _planned_context(tmp_path, via="plan_branch")
    answers_by_sha: dict[str, list[list[dict[str, Any]] | None]] = {HEAD: [head_checks]}
    if starting_sha and starting_sha != HEAD:
        answers_by_sha[starting_sha] = [starting_checks]
    base = FakeBase([head_checks], starting_sha=starting_sha, answers_by_sha=answers_by_sha)
    verdict = check_base_ci(context, ci_head_checks, base.seams())
    assert verdict.proceed is False
    assert verdict.starting_base_sha is None


def test_unplanned_flow_refuses_pending_main_even_when_starting_base_is_green(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(BASE_CI_PENDING_ENV, "60")
    base = FakeBase(
        [PENDING_CHECKS],
        starting_sha=STARTING_HEAD,
        answers_by_sha={HEAD: [PENDING_CHECKS], STARTING_HEAD: [GREEN_CHECKS]},
    )
    verdict, logs = _gate(tmp_path, base)
    assert (verdict.verdict, verdict.proceed, verdict.starting_base_sha) == ("pending", False, None)
    assert "refusing" in logs[0]


def test_record_keeps_strictly_six_keys_with_wait_seconds_and_starting_base_sha() -> None:
    verdict = BaseCiVerdict(
        branch="main",
        head_sha=HEAD,
        verdict="pending",
        pending_checks=("unit",),
        repairs_base=False,
        proceed=True,
        wait_seconds=1500,
        starting_base_sha=STARTING_HEAD,
        waited_seconds=1500.0,
    )
    assert verdict.as_record() == {
        "branch": "main",
        "head_sha": HEAD,
        "verdict": "pending",
        "failing_checks": [],
        "pending_checks": ["unit"],
        "repairs_base": False,
    }


def _install_main_schedule_probe_stub(
    monkeypatch: pytest.MonkeyPatch,
    *,
    workflow_runs_response: subprocess.CompletedProcess[str],
) -> None:
    records_by_endpoint = {
        "check-runs": [
            {
                "id": 101,
                "name": "unit",
                "status": "completed",
                "conclusion": "success",
                "head_sha": HEAD,
                "details_url": "https://github.com/holon-test/example/actions/runs/1001/job/1",
                "check_suite_id": 10,
            },
            {
                "id": 201,
                "name": "nightly-pending",
                "status": "in_progress",
                "conclusion": None,
                "head_sha": HEAD,
                "details_url": "https://github.com/holon-test/example/actions/runs/2001/job/1",
                "check_suite_id": 20,
            },
            {
                "id": 202,
                "name": "nightly-cancelled",
                "status": "completed",
                "conclusion": "cancelled",
                "head_sha": HEAD,
                "details_url": "https://github.com/holon-test/example/actions/runs/2002/job/1",
                "check_suite_id": 21,
            },
        ],
        "check-suites": [
            {"id": 10, "status": "completed"},
            {"id": 20, "status": "in_progress"},
            {"id": 21, "status": "completed"},
        ],
    }

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        endpoint = next((arg for arg in argv if arg.startswith("repos/")), "")
        records = records_by_endpoint.get(endpoint.rpartition("/")[2])
        if records is not None:
            stdout = "\n".join(json.dumps(record) for record in records)
            return subprocess.CompletedProcess(args=argv, returncode=0, stdout=stdout, stderr="")
        if f"actions/runs?head_sha={HEAD}" in endpoint:
            return workflow_runs_response
        return subprocess.CompletedProcess(args=argv, returncode=1, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)


def test_base_ci_gate_proceeds_when_push_is_green_and_schedule_suites_are_pending_or_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workflow_runs = [
        {"id": 1001, "event": "push"},
        {"id": 2001, "event": "schedule"},
        {"id": 2002, "event": "schedule"},
    ]
    _install_main_schedule_probe_stub(
        monkeypatch,
        workflow_runs_response=subprocess.CompletedProcess(
            args=["gh"], returncode=0, stdout="\n".join(json.dumps(run) for run in workflow_runs), stderr=""
        ),
    )
    sleeps: list[float] = []
    seams = BaseCiSeams(
        origin_url=lambda _repo_dir: GITHUB_ORIGIN,
        fetch=lambda _repo_dir, _branch: True,
        head_sha=lambda _repo_dir, _branch: HEAD,
        probe=ci_head_checks.gh_head_checks_probe(str(tmp_path)),
        clock=lambda: 0.0,
        sleep=sleeps.append,
    )

    verdict = check_base_ci(FlowContext(target_worktree=str(tmp_path), token_reduce=False), ci_head_checks, seams)

    assert (verdict.verdict, verdict.proceed) == ("green", True)
    assert sleeps == []


@pytest.mark.parametrize(
    "workflow_runs_response",
    [
        subprocess.CompletedProcess(args=["gh"], returncode=1, stdout="", stderr="boom"),
        subprocess.CompletedProcess(args=["gh"], returncode=0, stdout="{malformed", stderr=""),
    ],
    ids=["nonzero-exit", "malformed-json"],
)
def test_base_ci_gate_refuses_fail_closed_when_actions_runs_metadata_is_unreadable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    workflow_runs_response: subprocess.CompletedProcess[str],
) -> None:
    _install_main_schedule_probe_stub(monkeypatch, workflow_runs_response=workflow_runs_response)
    sleeps: list[float] = []
    seams = BaseCiSeams(
        origin_url=lambda _repo_dir: GITHUB_ORIGIN,
        fetch=lambda _repo_dir, _branch: True,
        head_sha=lambda _repo_dir, _branch: HEAD,
        probe=ci_head_checks.gh_head_checks_probe(str(tmp_path)),
        clock=lambda: 0.0,
        sleep=sleeps.append,
    )

    verdict = check_base_ci(FlowContext(target_worktree=str(tmp_path), token_reduce=False), ci_head_checks, seams)

    assert verdict.proceed is False
    assert verdict.verdict == "cancelled"
    assert sleeps == []
