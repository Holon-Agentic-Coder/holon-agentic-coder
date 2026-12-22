from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor import calibration_follow_up
from sandbox_executor.calibration_follow_up import (
    FollowUpRequest,
    FollowUpResult,
    FollowUpSeams,
    calibrate_follow_up,
    follow_up_branch_name,
    run_standalone_stage5,
)
from sandbox_executor.calibration_follow_up_ledger import GitRepo
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.stage5 import Stage5Outcome, Stage5Steps

from tests.repo_templates import copy_template, shared_template
from tests.shallow_wrapper_helpers import checked_git
from tests.test_calibration_follow_up_ledger import (
    CALIBRATED_BRANCH,
    CANONICAL,
    EXECUTION_BRANCH,
    FOLLOW_UP_BRANCH,
    PENDING,
    PENDING_PLANS,
    REPORT_PATH,
    ROW_C,
    ROW_PENDING_NEW,
    blobs,
    build_calibrated_topology,
    commit_files,
    make_origin_and_clone,
)

MERGE_SHA = "a" * 40
FOLLOW_UP_PR = 701
FOLLOW_UP_URL = f"https://github.com/o/r/pull/{FOLLOW_UP_PR}"
PASSED_CHECK = {"name": "tests", "bucket": "pass", "state": "SUCCESS"}
FAILED_CHECK = {"name": "lint", "bucket": "fail", "state": "FAILURE"}
PENDING_CHECK = {"name": "slow-tests", "bucket": "pending", "state": "IN_PROGRESS"}


def merged_payload(state: str = "MERGED", number: int | None = 598) -> dict[str, Any]:
    return {"number": number, "state": state, "mergeCommit": {"oid": MERGE_SHA}, "baseRefName": "main"}


def gh_target(args: list[str]) -> str:
    return args[args.index("--head") + 1] if "--head" in args else args[2]


class FakeGh:
    def __init__(
        self,
        execution_view: tuple[int, str],
        checks: list[list[dict[str, Any]]] | None = None,
        mergeable: str = "MERGEABLE",
    ) -> None:
        self.execution_view = execution_view
        self.checks = checks or [[PASSED_CHECK]]
        self.mergeable = mergeable
        self.created = False
        self.follow_up_state = "OPEN"
        self.calls: list[list[str]] = []

    def _answer(self, args: list[str]) -> tuple[int, str]:
        command, target = args[:2], gh_target(args)
        if command == ["pr", "view"] and target == EXECUTION_BRANCH:
            return self.execution_view
        assert target == FOLLOW_UP_BRANCH, f"unexpected gh target: {args}"
        if command == ["pr", "checks"]:
            return 0, json.dumps(self.checks.pop(0) if len(self.checks) > 1 else self.checks[0])
        if command == ["pr", "view"] and "mergeable" in args[-1]:
            return 0, json.dumps({"number": FOLLOW_UP_PR, "mergeable": self.mergeable, "mergeStateStatus": "CLEAN"})
        if command == ["pr", "view"]:
            fields = {"number": FOLLOW_UP_PR, "state": self.follow_up_state, "title": "t"}
            return (0, json.dumps(fields)) if self.created else (1, "")
        if command in (["pr", "create"], ["pr", "edit"]):
            self.created = True
            return 0, f"{FOLLOW_UP_URL}\n"
        raise AssertionError(f"unexpected gh call: {args}")

    def __call__(self, argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        assert argv[0] == "gh"
        self.calls.append(argv[1:])
        returncode, stdout = self._answer(argv[1:])
        stderr = "no pull requests found" if returncode else ""
        return subprocess.CompletedProcess(argv, returncode, stdout, stderr)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(seconds, 1.0)


def stage5_creating_nothing(calls: list[str]) -> Callable[[str, str, str], Stage5Outcome]:
    def run(execution_branch: str, target_worktree: str, merged_head: str) -> Stage5Outcome:
        calls.append(f"{execution_branch}@{merged_head}")
        report = {"calibrated_branch": CALIBRATED_BRANCH, "plan_branch": "I-1/P-2/_", "merged_head": merged_head}
        return Stage5Outcome(report_dict=report)

    return run


def seams_for(repo: Path, gh: FakeGh, stage5_calls: list[str], clock: FakeClock | None = None) -> FollowUpSeams:
    fake_clock = clock or FakeClock()
    return FollowUpSeams(
        adapter=GitHubAdapter(str(repo), run=gh, which=lambda _: "/usr/bin/gh"),
        git=GitRepo(str(repo)),
        run_stage5=stage5_creating_nothing(stage5_calls),
        clock=fake_clock,
        sleep=fake_clock.sleep,
        ci_wait_seconds=60.0,
        log=lambda _: None,
    )


def ref_snapshot(repo: Path) -> tuple[str, str]:
    return checked_git(repo, "for-each-ref"), checked_git(repo.parent / "origin.git", "for-each-ref")


def run_follow_up(repo: Path, gh: FakeGh, *, dry_run: bool = False, clock: FakeClock | None = None) -> FollowUpResult:
    request = FollowUpRequest(EXECUTION_BRANCH, str(repo), "main", dry_run)
    return calibrate_follow_up(request, seams_for(repo, gh, [], clock))


@pytest.fixture
def repo(tmp_path_factory: pytest.TempPathFactory, hermetic_git_config: str, tmp_path: Path) -> Path:
    root, _ = shared_template(tmp_path_factory, "calibration-follow-up-topology", build_calibrated_topology)
    return copy_template(root, tmp_path) / "work"


@pytest.mark.parametrize(
    ("execution_view", "reason"),
    [
        ((0, json.dumps(merged_payload("OPEN"))), "OPEN, not MERGED"),
        ((0, json.dumps(merged_payload("CLOSED"))), "CLOSED, not MERGED"),
        ((1, ""), "could not read the pull request"),
        ((0, "{not json"), "invalid JSON"),
        ((0, json.dumps(merged_payload(number=None))), "no pull request found"),
    ],
)
def test_refuses_unless_the_pr_is_merged_and_changes_nothing(
    repo: Path, execution_view: tuple[int, str], reason: str
) -> None:
    gh, stage5_calls = FakeGh(execution_view), []
    before = ref_snapshot(repo)

    result = calibrate_follow_up(FollowUpRequest(EXECUTION_BRANCH, str(repo)), seams_for(repo, gh, stage5_calls))

    assert result.exit_code == 1
    assert reason in str(result.refusal)
    assert stage5_calls == []
    assert ref_snapshot(repo) == before
    assert gh.calls == [["pr", "view", EXECUTION_BRANCH, "--json", "number,state,mergeCommit,baseRefName"]]


def test_merged_pr_lands_report_and_missing_rows_through_a_gated_follow_up_pr(repo: Path) -> None:
    gh, logged, stage5_calls = FakeGh((0, json.dumps(merged_payload()))), [], []
    seams = seams_for(repo, gh, stage5_calls)
    seams.log = logged.append

    result = calibrate_follow_up(FollowUpRequest(EXECUTION_BRANCH, str(repo)), seams)

    assert (result.exit_code, result.refusal) == (0, None)
    assert stage5_calls == [f"{EXECUTION_BRANCH}@{MERGE_SHA}"]
    assert logged[0] == (
        f"PR #598 was merged before calibration at {MERGE_SHA}; landing the calibration through a follow-up PR."
    )
    remote_tip = checked_git(repo.parent / "origin.git", "rev-parse", FOLLOW_UP_BRANCH)
    assert remote_tip == result.follow_up_sha
    assert checked_git(repo, "rev-parse", f"{remote_tip}^") == checked_git(repo, "rev-parse", "origin/main")
    assert (
        checked_git(repo, "log", "-1", "--format=%s", remote_tip)
        == "chore(calibration): land calibration for merged PR #598"
    )
    landed = blobs(repo, remote_tip, CANONICAL, PENDING)
    for path, base_content in blobs(repo, "origin/main", CANONICAL, PENDING).items():
        assert landed[path].startswith(base_content)
    assert landed[CANONICAL].endswith(f"{ROW_C}\n".encode())
    assert landed[PENDING].endswith(f"{ROW_PENDING_NEW}\n".encode())
    assert result.rows_appended == {CANONICAL: 1, PENDING: 1, PENDING_PLANS: 1}
    assert (result.report_path, result.calibrated_branch, result.merged_head) == (
        REPORT_PATH,
        CALIBRATED_BRANCH,
        MERGE_SHA,
    )
    assert (result.pr_number, result.pr_url) == (FOLLOW_UP_PR, FOLLOW_UP_URL)
    create = next(call for call in gh.calls if call[:2] == ["pr", "create"])
    assert create[create.index("--base") + 1] == "main"
    assert create[create.index("--title") + 1] == "chore(calibration): calibration for merged PR #598"
    body = create[create.index("--body") + 1]
    assert all(part in body for part in ("#598", MERGE_SHA, EXECUTION_BRANCH, CALIBRATED_BRANCH, REPORT_PATH))


def test_gh_calls_after_the_initial_view_name_only_the_follow_up_branch_and_never_merge(repo: Path) -> None:
    gh = FakeGh((0, json.dumps(merged_payload())))

    run_follow_up(repo, gh)

    assert gh.calls[0][:3] == ["pr", "view", EXECUTION_BRANCH]
    assert all(gh_target(call) == FOLLOW_UP_BRANCH for call in gh.calls[1:])
    assert all(call[:2] != ["pr", "merge"] for call in gh.calls)
    assert any(call[:2] == ["pr", "checks"] for call in gh.calls)


def test_rerun_appends_nothing_creates_no_commit_and_edits_the_pr(repo: Path) -> None:
    first = run_follow_up(repo, FakeGh((0, json.dumps(merged_payload()))))
    rerun_gh = FakeGh((0, json.dumps(merged_payload())))
    rerun_gh.created = True

    rerun = run_follow_up(repo, rerun_gh)

    assert rerun.exit_code == 0
    assert rerun.rows_appended == {}
    assert rerun.follow_up_sha == first.follow_up_sha
    assert checked_git(repo.parent / "origin.git", "rev-parse", FOLLOW_UP_BRANCH) == first.follow_up_sha
    assert any(call[:2] == ["pr", "edit"] for call in rerun_gh.calls)
    assert not any(call[:2] == ["pr", "create"] for call in rerun_gh.calls)


def test_rerun_after_stage5_regenerates_the_report_stacks_no_commit(repo: Path) -> None:
    first = run_follow_up(repo, FakeGh((0, json.dumps(merged_payload()))))
    checked_git(repo, "checkout", "-q", CALIBRATED_BRANCH)
    commit_files(repo, {REPORT_PATH: b"# Calibration\nGenerated: later\n"}, "regenerated report")
    checked_git(repo, "checkout", "-q", "main")
    rerun_gh = FakeGh((0, json.dumps(merged_payload())))
    rerun_gh.created = True

    rerun = run_follow_up(repo, rerun_gh)

    assert (rerun.exit_code, rerun.follow_up_sha) == (0, first.follow_up_sha)
    assert checked_git(repo.parent / "origin.git", "rev-parse", FOLLOW_UP_BRANCH) == first.follow_up_sha


def test_a_closed_follow_up_pr_is_replaced_by_a_new_pr_instead_of_edited(repo: Path) -> None:
    gh = FakeGh((0, json.dumps(merged_payload())))
    gh.created, gh.follow_up_state = True, "CLOSED"

    result = run_follow_up(repo, gh)

    assert (result.exit_code, result.pr_number, result.pr_url) == (0, FOLLOW_UP_PR, FOLLOW_UP_URL)
    assert any(call[:2] == ["pr", "create"] for call in gh.calls)
    assert not any(call[:2] == ["pr", "edit"] for call in gh.calls)


def test_dry_run_builds_the_branch_locally_pushes_nothing_and_opens_no_pr(repo: Path) -> None:
    gh = FakeGh((0, json.dumps(merged_payload())))
    origin_refs = ref_snapshot(repo)[1]

    result = run_follow_up(repo, gh, dry_run=True)

    assert result.exit_code == 0
    assert result.dry_run
    assert checked_git(repo, "rev-parse", f"refs/heads/{FOLLOW_UP_BRANCH}") == result.follow_up_sha
    assert ref_snapshot(repo)[1] == origin_refs
    assert len(gh.calls) == 1


@pytest.mark.parametrize(
    ("checks", "mergeable", "named"),
    [
        ([[FAILED_CHECK, PASSED_CHECK]], "MERGEABLE", "failed checks: lint"),
        ([[PENDING_CHECK]], "MERGEABLE", "pending checks: slow-tests"),
        ([[PASSED_CHECK]], "CONFLICTING", "mergeable: CONFLICTING"),
        ([[], [PENDING_CHECK]], "UNKNOWN", "pending checks: slow-tests"),
    ],
)
def test_ci_gate_on_the_follow_up_pr_exits_1_naming_what_is_not_ready(
    repo: Path, checks: list[list[dict[str, Any]]], mergeable: str, named: str
) -> None:
    gh = FakeGh((0, json.dumps(merged_payload())), checks=checks, mergeable=mergeable)
    clock = FakeClock()

    result = run_follow_up(repo, gh, clock=clock)

    assert result.exit_code == 1
    assert f"follow-up PR #{FOLLOW_UP_PR} is not ready" in str(result.refusal)
    assert named in str(result.refusal)
    assert clock.now <= 61.0


def test_ci_gate_waits_for_pending_checks_that_then_pass(repo: Path) -> None:
    gh = FakeGh((0, json.dumps(merged_payload())), checks=[[PENDING_CHECK], [PASSED_CHECK]])

    result = run_follow_up(repo, gh)

    assert result.exit_code == 0
    assert result.gate is not None and result.gate.passed
    assert sum(call[:2] == ["pr", "checks"] for call in gh.calls) == 2


def test_refuses_an_existing_follow_up_with_foreign_commits_without_running_stage5(repo: Path) -> None:
    checked_git(repo, "checkout", "-q", "-b", FOLLOW_UP_BRANCH, "origin/main")
    commit_files(repo, {"src/foreign.py": b"X = 1\n"}, "foreign change")
    checked_git(repo, "push", "-q", "origin", FOLLOW_UP_BRANCH)
    checked_git(repo, "checkout", "-q", "main")
    stage5_calls: list[str] = []
    before = ref_snapshot(repo)

    result = calibrate_follow_up(
        FollowUpRequest(EXECUTION_BRANCH, str(repo)),
        seams_for(repo, FakeGh((0, json.dumps(merged_payload()))), stage5_calls),
    )

    assert result.exit_code == 1
    assert "did not make" in str(result.refusal)
    assert stage5_calls == []
    assert ref_snapshot(repo)[1] == before[1]


def test_refuses_with_a_fetch_hint_when_the_execution_branch_is_gone(repo: Path) -> None:
    checked_git(repo, "push", "-q", "origin", "--delete", EXECUTION_BRANCH)
    checked_git(repo, "branch", "-q", "-D", EXECUTION_BRANCH)
    checked_git(repo, "fetch", "-q", "--prune", "origin")

    result = run_follow_up(repo, FakeGh((0, json.dumps(merged_payload()))))

    assert result.exit_code == 1
    assert f"git fetch origin pull/598/head:{EXECUTION_BRANCH}" in str(result.refusal)


def test_nothing_to_land_when_the_base_already_has_the_calibration(repo: Path) -> None:
    landed = run_follow_up(repo, FakeGh((0, json.dumps(merged_payload()))), dry_run=True)
    checked_git(repo, "push", "-q", "origin", f"{landed.follow_up_sha}:refs/heads/main")
    checked_git(repo, "fetch", "-q", "origin")
    gh = FakeGh((0, json.dumps(merged_payload())))

    result = run_follow_up(repo, gh)

    assert (result.exit_code, result.nothing_to_land) == (0, True)
    assert len(gh.calls) == 1


@pytest.mark.parametrize("branch", [EXECUTION_BRANCH, f"origin/{EXECUTION_BRANCH}", f"refs/heads/{EXECUTION_BRANCH}"])
def test_follow_up_branch_name_replaces_the_trailing_underscore(branch: str) -> None:
    assert follow_up_branch_name(branch) == FOLLOW_UP_BRANCH


def squash_merged_execution_with_plan(tmp_path: Path, touch_set_entry: str) -> Path:
    repo = make_origin_and_clone(tmp_path)
    commit_files(repo, {"README.md": b"base\n"}, "base")
    checked_git(repo, "checkout", "-q", "-b", "I-1/P-2/_")
    plan_row = {"plan_id": "P-2", "intent_branch": "I-1", "touch_set": [{"path": touch_set_entry}]}
    plan = {"holon-knowledge/ledger/plans.jsonl": f"{json.dumps(plan_row)}\n".encode()}
    commit_files(repo, plan, "plan")
    checked_git(repo, "checkout", "-q", "-b", EXECUTION_BRANCH)
    commit_files(repo, {"src/feature.py": b"VALUE = 1\n"}, "feature")
    checked_git(repo, "checkout", "-q", "main")
    commit_files(repo, {**plan, "src/feature.py": b"VALUE = 1\n"}, "squash merge (#598)")
    commit_files(repo, {"src/other.py": b"OTHER = 2\n"}, "main moves on")
    checked_git(repo, "push", "-q", "origin", "main", "I-1/P-2/_", EXECUTION_BRANCH)
    return repo


def fake_stage5_steps(calibrated: list[str]) -> Stage5Steps:
    def calibrate(**kwargs: Any) -> Any:
        calibrated.append(kwargs["execution_branch"])
        return SimpleNamespace(calibrated_branch=CALIBRATED_BRANCH, to_dict=lambda: {"plan_branch": "I-1/P-2/_"})

    return Stage5Steps(
        calibrate=calibrate,
        reconcile=lambda *a, **k: {},
        promote=lambda *a, **k: [],
        commit_reconciliation=lambda *a: None,
        commit_promoted=lambda *a: None,
        warn_ledger_failure=lambda *a: None,
    )


def test_real_stage5_readiness_sees_only_the_executions_files_after_a_squash_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = squash_merged_execution_with_plan(tmp_path, "src/feature.py")
    calibrated: list[str] = []
    monkeypatch.setattr(calibration_follow_up, "stage5_steps", lambda: fake_stage5_steps(calibrated))

    outcome = run_standalone_stage5(EXECUTION_BRANCH, str(repo), MERGE_SHA)

    assert outcome.readiness["ready"] is True
    assert outcome.report_dict["merged_head"] == MERGE_SHA
    assert calibrated == [EXECUTION_BRANCH]


def test_real_stage5_readiness_still_refuses_files_outside_the_touch_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = squash_merged_execution_with_plan(tmp_path, "src/unrelated.py")
    calibrated: list[str] = []
    monkeypatch.setattr(calibration_follow_up, "stage5_steps", lambda: fake_stage5_steps(calibrated))

    with pytest.raises(RuntimeError, match=r"src/feature\.py"):
        run_standalone_stage5(EXECUTION_BRANCH, str(repo), MERGE_SHA)
    assert calibrated == []


def test_stage5_failure_refuses_and_leaves_the_follow_up_untouched(repo: Path) -> None:
    def failing_stage5(execution_branch: str, target_worktree: str, merged_head: str) -> Stage5Outcome:
        raise RuntimeError("Stage 5 readiness check failed")

    seams = seams_for(repo, FakeGh((0, json.dumps(merged_payload()))), [])
    seams.run_stage5 = failing_stage5
    before = ref_snapshot(repo)

    result = calibrate_follow_up(FollowUpRequest(EXECUTION_BRANCH, str(repo)), seams)

    assert result.exit_code == 1
    assert "Stage 5 failed" in str(result.refusal)
    assert ref_snapshot(repo) == before
