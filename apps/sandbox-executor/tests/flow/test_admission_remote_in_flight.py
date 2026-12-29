from __future__ import annotations

import functools
import json
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus, admission, in_flight_liveness
from sandbox_executor.flow.admission import check_admission
from sandbox_executor.flow.checkpoint import save_checkpoint
from sandbox_executor.flow.in_flight import PullRequestRef, pull_request_of_branch
from sandbox_executor.flow.in_flight_liveness import BlockerProvenance, host_process_commands, names_worktree
from sandbox_executor.flow.run_lock import acquire_flow_run_lock, release_flow_run_lock

from tests.flow.admission_scenarios import OTHER_PULL_REQUEST, OWN_PLAN, own_context
from tests.flow.helpers import (
    OTHER_HEAD,
    OTHER_PLAN,
    _git,
    logged_messages,
    make_plan_branch,
    no_worktrees,
    seed_base_files,
)

REAL_CHECK = check_admission
NO_PROCESSES: list[str] = []
STILL_OPEN_PULL_REQUEST = {**OTHER_PULL_REQUEST, "state": "OPEN"}


class StatefulGh:
    def __init__(self, open_prs: list[dict[str, Any]], all_prs: list[dict[str, Any]], diffs: dict[int, list[str]]):
        self.open_prs, self.all_prs, self.diffs = open_prs, all_prs, diffs
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], cwd: str) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        if args[:2] == ["pr", "list"]:
            rows = self.all_prs if args[args.index("--state") + 1] == "all" else self.open_prs
            return subprocess.CompletedProcess(["gh", *args], 0, json.dumps(rows), "")
        diff = "".join(f"diff --git a/{p} b/{p}\n" for p in self.diffs[int(args[2])])
        return subprocess.CompletedProcess(["gh", *args], 0, diff, "")


@pytest.fixture
def own_plan(flow_repos) -> Path:
    host, _origin = flow_repos
    seed_base_files(host, ["src/app.py"])
    make_plan_branch(host, OWN_PLAN, [{"path": "src/app.py"}])
    _git(host, "push", "-q", "origin", OWN_PLAN)
    return host


@pytest.fixture(autouse=True)
def _release_run_locks():
    yield
    release_flow_run_lock()


def local_flow_at_execute(host: Path, tmp_path: Path, execution_branch: str | None = None) -> Path:
    make_plan_branch(host, OTHER_PLAN, [{"path": "src/"}])
    worktree = tmp_path / "other"
    _git(host, "worktree", "add", "-q", "--detach", str(worktree), "main")
    context = FlowContext(
        target_worktree=str(worktree),
        intent_data={"slug": "other"},
        plan_branch=OTHER_PLAN,
        execution_branch=execution_branch,
    )
    for stage in (FlowStage.INTENT, FlowStage.PLAN):
        context.stage_results[stage.value] = StageResult(stage=stage, status=StageStatus.SUCCESS)
    save_checkpoint(context)
    return worktree


def has_local_branch(host: Path, branch: str) -> bool:
    found = subprocess.run(["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=host, check=False)
    return found.returncode == 0


def publish(host: Path, *branches: str) -> None:
    refspecs = [branch if has_local_branch(host, branch) else f"main:refs/heads/{branch}" for branch in branches]
    _git(host, "push", "-q", "origin", *refspecs)
    _git(host, "fetch", "-q", "origin")


def tracking_ref_exists(host: Path, branch: str) -> bool:
    found = subprocess.run(
        ["git", "show-ref", "--verify", "--quiet", f"refs/remotes/origin/{branch}"], cwd=host, check=False
    )
    return found.returncode == 0


def test_a_merged_flow_whose_remote_branch_was_deleted_does_not_block(own_plan, tmp_path):
    host, origin = own_plan, own_plan.parent / "origin.git"
    worktree = local_flow_at_execute(host, tmp_path, execution_branch=OTHER_HEAD)
    publish(host, OTHER_PLAN, OTHER_HEAD)
    _git(origin, "branch", "-D", OTHER_HEAD)
    assert acquire_flow_run_lock(str(worktree), "other", "live-other") is not None
    merged = StatefulGh([], [{"number": 7, "state": "MERGED", "headRefName": OTHER_HEAD}], {})
    decision = check_admission(
        own_context(target_worktree=str(host)), merged, process_commands=lambda: [f"runner {worktree}"]
    )
    assert decision.admitted and not decision.conflicts
    assert not tracking_ref_exists(host, OTHER_HEAD)


@pytest.mark.parametrize("state", ["MERGED", "CLOSED"])
def test_a_flow_whose_pull_request_is_merged_or_closed_does_not_block(own_plan, tmp_path, state):
    worktree = local_flow_at_execute(own_plan, tmp_path, execution_branch=OTHER_HEAD)
    publish(own_plan, OTHER_PLAN, OTHER_HEAD)
    gh = StatefulGh([], [{"number": 7, "state": state, "headRefName": OTHER_HEAD}], {})
    decision = check_admission(
        own_context(target_worktree=str(own_plan)), gh, process_commands=lambda: [f"runner {worktree}"]
    )
    assert decision.admitted


def test_a_local_branch_and_worktree_without_remote_branch_or_runner_do_not_block(own_plan, tmp_path):
    local_flow_at_execute(own_plan, tmp_path)
    decision = check_admission(
        own_context(target_worktree=str(own_plan)), StatefulGh([], [], {}), process_commands=lambda: NO_PROCESSES
    )
    assert decision.admitted and not decision.conflicts


def test_a_remote_branch_without_a_live_runner_does_not_block(own_plan, tmp_path):
    local_flow_at_execute(own_plan, tmp_path)
    publish(own_plan, OTHER_PLAN)
    decision = check_admission(
        own_context(target_worktree=str(own_plan)), StatefulGh([], [], {}), process_commands=lambda: NO_PROCESSES
    )
    assert decision.admitted


def test_a_runner_process_naming_the_worktree_keeps_a_remote_flow_in_flight(own_plan, tmp_path):
    worktree = local_flow_at_execute(own_plan, tmp_path)
    publish(own_plan, OTHER_PLAN)
    runner = [f"docker run -v {worktree}:/workspace holon-executor"]
    decision = check_admission(
        own_context(target_worktree=str(own_plan)), StatefulGh([], [], {}), process_commands=lambda: runner
    )
    assert not decision.admitted
    assert [c.files for c in decision.conflicts] == [("src/app.py",)]
    assert decision.conflicts[0].provenance == BlockerProvenance(OTHER_PLAN, "remote")


def test_an_open_pull_request_of_a_live_execution_branch_is_named(own_plan, tmp_path):
    worktree = local_flow_at_execute(own_plan, tmp_path, execution_branch=OTHER_HEAD)
    publish(own_plan, OTHER_PLAN, OTHER_HEAD)
    gh = StatefulGh([], [{"number": 9, "headRefName": OTHER_HEAD}], {})
    decision = check_admission(
        own_context(target_worktree=str(own_plan)), gh, process_commands=lambda: [f"runner {worktree}"]
    )
    assert not decision.admitted
    assert decision.conflicts[0].provenance == BlockerProvenance(OTHER_HEAD, "remote", 9, "OPEN")


def test_an_open_pull_request_on_origin_blocks_and_the_refusal_logs_its_provenance(own_plan, monkeypatch):
    publish(own_plan, OTHER_HEAD)
    run = functools.partial(
        REAL_CHECK,
        run_gh=StatefulGh([OTHER_PULL_REQUEST], [STILL_OPEN_PULL_REQUEST], {7: ["src/app.py"]}),
        run_git=no_worktrees,
        process_commands=lambda: NO_PROCESSES,
    )
    monkeypatch.setattr(admission, "check_admission", run)
    context = own_context(target_worktree=str(own_plan))
    result = admission.admission_stage_failure(context, "2026-12-01T00:00:00Z")
    assert result is not None and result.status == StageStatus.FAILED
    assert result.payload["conflicts"] == [
        {"flow": f"pull request #7 (branch {OTHER_HEAD})", "files": ["src/app.py"], "class": "strict"}
    ]
    expected = (
        f"Stage 3 admission: blocker pull request #7 (branch {OTHER_HEAD}): ref {OTHER_HEAD} found on the remote "
        "(origin); pull request #7 OPEN."
    )
    assert expected in logged_messages(context)


def test_an_open_pull_request_whose_branch_is_gone_from_origin_does_not_block(own_plan):
    decision = check_admission(
        own_context(target_worktree=str(own_plan)),
        StatefulGh([OTHER_PULL_REQUEST], [STILL_OPEN_PULL_REQUEST], {7: ["src/app.py"]}),
        no_worktrees,
        lambda: NO_PROCESSES,
    )
    assert decision.admitted


def test_a_local_blocker_provenance_describes_its_ref_as_found_locally():
    provenance = BlockerProvenance(OTHER_PLAN, "local")
    assert provenance.describe() == f"ref {OTHER_PLAN} found locally; no pull request"


def failing_fetch(args: list[str], cwd: str) -> subprocess.CompletedProcess[str]:
    if args[:1] == ["fetch"]:
        return subprocess.CompletedProcess(["git", *args], 128, "", "fatal: unable to access origin")
    return no_worktrees(args, cwd)


def hanging_fetch(args: list[str], cwd: str) -> subprocess.CompletedProcess[str]:
    if args[:1] == ["fetch"]:
        raise TimeoutError("Git command timed out after 60s: git fetch --prune origin")
    return no_worktrees(args, cwd)


@pytest.mark.parametrize(
    ("run_git", "detail"), [(failing_fetch, "unable to access origin"), (hanging_fetch, "timed out after 60s")]
)
def test_a_failing_fetch_refuses_admission_with_its_reason(own_plan, run_git, detail):
    gh = StatefulGh([OTHER_PULL_REQUEST], [STILL_OPEN_PULL_REQUEST], {7: ["src/app.py"]})
    decision = check_admission(own_context(target_worktree=str(own_plan)), gh, run_git, lambda: NO_PROCESSES)
    assert not decision.admitted and not decision.overridden and not decision.blocked_by
    assert str(decision.reason).startswith("the remote could not be fetched: 'git fetch --prune origin' failed")
    assert detail in str(decision.reason)
    assert gh.calls == []


def test_an_unlistable_remote_refuses_admission(own_plan):
    def failing_for_each_ref(args: list[str], cwd: str) -> subprocess.CompletedProcess[str]:
        if args[:1] == ["for-each-ref"]:
            return subprocess.CompletedProcess(["git", *args], 1, "", "fatal: bad ref")
        return no_worktrees(args, cwd)

    decision = check_admission(
        own_context(target_worktree=str(own_plan)),
        StatefulGh([OTHER_PULL_REQUEST], [STILL_OPEN_PULL_REQUEST], {7: ["src/app.py"]}),
        failing_for_each_ref,
        lambda: [],
    )
    assert not decision.admitted and "bad ref" in str(decision.reason)


def test_an_unreadable_process_listing_refuses_admission(own_plan, tmp_path):
    local_flow_at_execute(own_plan, tmp_path)
    publish(own_plan, OTHER_PLAN)
    decision = check_admission(
        own_context(target_worktree=str(own_plan)), StatefulGh([], [], {}), process_commands=lambda: None
    )
    assert not decision.admitted
    assert decision.reason == "the flows in flight could not be discovered: the running processes could not be listed"


def test_a_failing_pull_request_lookup_refuses_admission(own_plan, tmp_path):
    worktree = local_flow_at_execute(own_plan, tmp_path, execution_branch=OTHER_HEAD)
    publish(own_plan, OTHER_PLAN, OTHER_HEAD)

    def failing_state_lookup(args: list[str], cwd: str) -> subprocess.CompletedProcess[str]:
        if "all" in args:
            return subprocess.CompletedProcess(["gh", *args], 1, "", "HTTP 502")
        return subprocess.CompletedProcess(["gh", *args], 0, "[]", "")

    decision = check_admission(
        own_context(target_worktree=str(own_plan)), failing_state_lookup, None, lambda: [f"runner {worktree}"]
    )
    assert not decision.admitted and "HTTP 502" in str(decision.reason)


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        ([], None),
        ([{"number": 3, "headRefName": "other/_", "state": "OPEN"}], None),
        ([{"number": 3, "headRefName": OTHER_HEAD}], PullRequestRef(3, "OPEN")),
        (
            [
                {"number": 3, "headRefName": OTHER_HEAD, "state": "closed"},
                {"number": 5, "headRefName": OTHER_HEAD, "state": "MERGED"},
            ],
            PullRequestRef(5, "MERGED"),
        ),
        (
            [
                {"number": 5, "headRefName": OTHER_HEAD, "state": "MERGED"},
                {"number": 4, "headRefName": OTHER_HEAD, "state": "OPEN"},
            ],
            PullRequestRef(4, "OPEN"),
        ),
    ],
)
def test_pull_request_of_branch_prefers_an_open_row_then_the_newest(tmp_path, rows, expected):
    gh = StatefulGh([], rows, {})
    assert pull_request_of_branch(str(tmp_path), OTHER_HEAD, gh) == expected


@pytest.mark.parametrize(
    ("command", "named"),
    [
        ("docker run -v /w/flow-a:/workspace image", True),
        ("python -m holon --target-worktree=/w/flow-a", True),
        ("editor /w/flow-a/src/app.py", True),
        ("runner /w/flow-a", True),
        ("runner /w/flow-ab", False),
        ("runner /x/w/flow-a", False),
        ("runner /w/flow-a.bak", False),
        ("runner /w/flow", False),
    ],
)
def test_names_worktree_matches_whole_paths_only(command, named):
    assert names_worktree(command, "/w/flow-a") is named


def test_the_process_listing_reads_every_numeric_proc_entry(tmp_path):
    for name, cmdline in (("12", b"python\0-m\0holon\0"), ("34", b""), ("self", b"ignored\0")):
        (tmp_path / name).mkdir()
        (tmp_path / name / "cmdline").write_bytes(cmdline)
    (tmp_path / "56").mkdir()
    assert host_process_commands(str(tmp_path)) == ["python -m holon"]


@pytest.mark.skipif(shutil.which("ps") is None, reason="ps is not installed")
def test_the_process_listing_falls_back_to_ps_without_proc(tmp_path):
    marker = f"holon-marker-{uuid.uuid4().hex}"
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", marker])
    try:
        commands = host_process_commands(str(tmp_path / "missing"))
    finally:
        sleeper.kill()
        sleeper.wait()
    assert commands is not None and any(marker in command for command in commands)


def test_the_process_listing_is_none_when_ps_cannot_run(tmp_path, monkeypatch):
    def no_ps(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise OSError("ps: not found")

    monkeypatch.setattr(in_flight_liveness.subprocess, "run", no_ps)
    assert host_process_commands(str(tmp_path / "missing")) is None
