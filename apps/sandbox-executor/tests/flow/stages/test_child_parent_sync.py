from __future__ import annotations

import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.stages import child_parent_sync
from sandbox_executor.flow.stages.child_parent_sync import _only_tested_head, _ParentSyncGate, _sync_and_retest_child

from tests.flow.decomposition_fakes import ChildReviews, decomposed_flow, push_commit
from tests.flow.helpers import _git

PLAN = "I-1-parent/P-2-agent-model/_"
CHILD = "I-1-parent/P-2-agent-model/P-3-agent-model/E-4-agent-model/_"
SECRET = "ghp_" + "x" * 24
REFUSED_TO_SYNC = f"could not be merged into '{PLAN}' (PR #101): "


def _merge_command(head: str) -> list[str]:
    return ["pr", "merge", "101", "--merge", "--match-head-commit", head, "--subject", "feat: child", "--body", "body"]


@dataclass
class _ReadyChild:
    host: Path
    origin: Path
    reviews: ChildReviews
    context: FlowContext
    entry: dict[str, Any]
    child_tip: str
    parent_tip: str

    def gate(self) -> _ParentSyncGate:
        return _sync_and_retest_child(self.context, {"plan_branch": PLAN}, self.entry)

    def tip(self, branch: str) -> str:
        return _git(self.origin, "rev-parse", f"refs/heads/{branch}")

    def tested_heads(self) -> list[str]:
        return self.reviews.synced_tests.heads()

    def merge_attempt(self, gate: _ParentSyncGate) -> subprocess.CompletedProcess[str]:
        return gate.gh(_merge_command(self.tip(CHILD)), str(self.host))


@pytest.fixture
def ready(flow_repos, tmp_path) -> Iterator[_ReadyChild]:
    host, origin = flow_repos
    push_commit(origin, PLAN, {"plans/parent.md": "the parent plan\n"}, base="main")
    child_tip = push_commit(origin, CHILD, {"src/child.py": "CHILD = 1\n"}, base=PLAN)
    parent_tip = push_commit(origin, PLAN, {"src/parent.py": "PARENT = 1\n"})
    with decomposed_flow(origin, tmp_path) as reviews:
        entry = {
            "index": 1,
            "slug": "add-the-parser",
            "status": "review_done",
            "execution_branch": CHILD,
            "pr_number": reviews.gh.open_pr(CHILD, PLAN),
        }
        context = FlowContext(target_worktree=str(host), token_reduce=False, intent_data={"slug": "parent"})
        yield _ReadyChild(host, origin, reviews, context, entry, child_tip, parent_tip)


def test_the_parent_tip_is_merged_into_the_child_branch_and_pushed_as_a_merge_commit(ready):
    gate = ready.gate()

    assert gate.error is None
    synced = ready.tip(CHILD)
    parents = _git(ready.origin, "rev-list", "--parents", "-n", "1", synced).split()
    assert parents == [synced, ready.child_tip, ready.parent_tip]
    assert _git(ready.origin, "log", "-1", "--format=%s", synced) == f"merge: bring {PLAN} in"
    assert ready.tip(PLAN) == ready.parent_tip
    assert ready.entry["parent_sync"] == {"head": synced, "parent_tip": ready.parent_tip, "mode": "full"}
    assert "merge_error" not in ready.entry
    assert ready.merge_attempt(gate).returncode == 0
    assert ready.reviews.gh.merge_calls() == [_merge_command(synced)]


def test_the_synced_head_is_tested_in_a_detached_worktree_that_is_removed_afterwards(ready):
    host_before = (_git(ready.host, "symbolic-ref", "HEAD"), _git(ready.host, "rev-parse", "HEAD"))

    ready.gate()

    (call,) = ready.reviews.synced_tests.calls
    assert call["head"] == ready.tip(CHILD) != ready.child_tip
    assert call["detached"] is True
    assert not call["directory"].exists()
    worktrees = _git(ready.host, "worktree", "list", "--porcelain").splitlines()
    assert len([line for line in worktrees if line.startswith("worktree ")]) == 1
    assert (_git(ready.host, "symbolic-ref", "HEAD"), _git(ready.host, "rev-parse", "HEAD")) == host_before


@pytest.mark.parametrize(
    ("targeted", "request_keywords", "mode"),
    [(True, {"targeted": (["src/child.py"], [])}, "targeted"), (False, {}, "full")],
    ids=["targeted", "full"],
)
def test_the_selection_follows_the_parent_context_and_names_the_paths_that_differ_from_the_parent_tip(
    ready, targeted, request_keywords, mode
):
    ready.context.targeted_review_tests = targeted

    ready.gate()

    assert [call["request"] for call in ready.reviews.synced_tests.calls] == [request_keywords]
    assert ready.entry["parent_sync"]["mode"] == mode


@pytest.mark.parametrize(
    ("outcome", "detail"),
    [
        (
            TestMeasurement(0.5, 1, 1, 0, 1, None, ""),
            "the tests failed on the synced head {head} (exit code 1, pass rate 0.5)",
        ),
        (
            TestMeasurement(1.0, 2, 0, 0, 1, None, ""),
            "the tests failed on the synced head {head} (exit code 1, pass rate 1.0)",
        ),
        (
            TestMeasurement(None, None, None, None, 127, f"no runner for {SECRET}", ""),
            "the tests could not run on the synced head {head}: no runner for *******",
        ),
        (
            RuntimeError(f"the run lost {SECRET}"),
            "the tests could not run on the synced head {head}: RuntimeError: the run lost *******",
        ),
    ],
    ids=["failing", "non-zero-exit", "run-error", "raising"],
)
def test_a_failing_or_unrunnable_run_blocks_the_child_and_records_no_pass(ready, outcome, detail):
    ready.entry["parent_sync"] = {"head": "an-earlier-head", "parent_tip": ready.parent_tip, "mode": "full"}
    ready.reviews.synced_tests.outcomes.append(outcome)

    gate = ready.gate()

    reason = detail.format(head=ready.tip(CHILD)[:12])
    assert gate.error == REFUSED_TO_SYNC + reason
    assert ready.entry["merge_error"] == reason
    assert "parent_sync" not in ready.entry
    assert ready.entry["status"] == "review_done"
    assert ready.tip(PLAN) == ready.parent_tip
    assert ready.merge_attempt(gate).returncode == 1
    assert ready.reviews.gh.merge_calls() == []


def test_without_a_replaced_seam_the_review_measurement_is_resolved_when_the_gate_runs(ready, monkeypatch):
    monkeypatch.setattr(child_parent_sync, "run_synced_head_tests", None)

    gate = ready.gate()

    assert gate.error == REFUSED_TO_SYNC + (
        f"the tests could not run on the synced head {ready.tip(CHILD)[:12]}: test task not run in this test"
    )
    assert ready.tested_heads() == []


def test_a_pass_recorded_for_exactly_the_synced_head_is_not_run_again(ready):
    ready.gate()
    recorded = dict(ready.entry["parent_sync"])

    gate = ready.gate()

    assert gate.error is None
    assert ready.tested_heads() == [recorded["head"]]
    assert ready.entry["parent_sync"] == recorded
    assert ready.merge_attempt(gate).returncode == 0


@pytest.mark.parametrize(
    "stale",
    [{"head": "0" * 40}, {"mode": "targeted"}, {"mode": None}, "not a record"],
    ids=["another-head", "weaker-mode", "no-mode", "another-shape"],
)
def test_a_record_for_another_head_or_a_weaker_mode_does_not_spare_the_run(ready, stale):
    ready.gate()
    recorded = dict(ready.entry["parent_sync"])
    ready.entry["parent_sync"] = {**recorded, **stale} if isinstance(stale, dict) else stale

    assert ready.gate().error is None

    assert ready.tested_heads() == [recorded["head"], recorded["head"]]
    assert ready.entry["parent_sync"] == recorded


def test_a_conflicting_parent_change_outside_the_ledger_blocks_the_child_before_any_test(ready):
    parent_tip = push_commit(ready.origin, PLAN, {"src/child.py": "CHILD = 2\n"})

    gate = ready.gate()

    assert gate.error is not None and gate.error.startswith(
        f"{REFUSED_TO_SYNC}bringing '{PLAN}' into the child failed: "
    )
    assert "conflicts in src/child.py" in gate.error
    assert ready.entry["merge_error"] in gate.error
    assert "parent_sync" not in ready.entry
    assert ready.tested_heads() == []
    assert (ready.tip(CHILD), ready.tip(PLAN)) == (ready.child_tip, parent_tip)
    assert ready.merge_attempt(gate).returncode == 1


@pytest.mark.parametrize(
    "pull_request",
    [{"state": "MERGED"}, {"state": "CLOSED"}, {"base": "main"}, {"base": "another-plan"}, {"head": "another-child"}],
    ids=["merged", "closed", "base-is-main", "another-base", "another-head"],
)
def test_a_pull_request_the_guarded_merge_would_not_sync_is_neither_synced_nor_tested(ready, pull_request):
    ready.reviews.gh.prs[101].update({"head": CHILD, **pull_request})
    if pull_request.get("head"):
        push_commit(ready.origin, pull_request["head"], {"src/other.py": "OTHER = 1\n"}, base=PLAN)

    gate = ready.gate()

    assert gate.error is None
    assert ready.tested_heads() == []
    assert (ready.tip(CHILD), ready.tip(PLAN)) == (ready.child_tip, ready.parent_tip)
    assert "parent_sync" not in ready.entry and "merge_error" not in ready.entry
    refused = gate.gh(_merge_command(ready.child_tip), str(ready.host))
    assert refused.returncode == 1
    assert "passed on no head of this pull request" in refused.stderr
    assert ready.reviews.gh.merge_calls() == []


def test_a_child_without_a_readable_pull_request_is_neither_synced_nor_tested(ready):
    ready.entry["pr_number"] = 999

    gate = ready.gate()

    assert gate.error is None
    assert ready.tested_heads() == []
    assert ready.tip(CHILD) == ready.child_tip


def test_the_runner_forwards_every_command_but_a_merge_of_a_head_that_was_not_tested():
    forwarded: list[list[str]] = []

    def gh(args: list[str], _cwd: str) -> subprocess.CompletedProcess[str]:
        forwarded.append(args)
        return subprocess.CompletedProcess(["gh", *args], 0, "done", "")

    runner = _only_tested_head(gh, "tested-head")
    view = ["pr", "view", "7", "--json", "state"]
    merge = ["pr", "merge", "7", "--merge", "--match-head-commit", "tested-head", "--subject", "s"]
    unnamed, dangling = ["pr", "merge", "7", "--merge"], ["pr", "merge", "7", "--match-head-commit"]
    another = ["pr", "merge", "7", "--match-head-commit", "another-head"]

    assert [runner(args, ".").returncode for args in (view, merge, another, unnamed, dangling)] == [0, 0, 1, 1, 1]
    assert forwarded == [view, merge]
    assert runner(another, ".").stderr == (
        "refusing to merge head 'another-head': the re-test after the parent sync passed on 'tested-head'"
    )
