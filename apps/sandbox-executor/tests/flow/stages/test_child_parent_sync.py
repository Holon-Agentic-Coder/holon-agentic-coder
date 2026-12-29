from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint.targeted_test_mode import NO_TARGETED_TESTS_REASON, NOT_MEASURED
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow import FlowContext, PipelineEngine, StageResult, StageStatus
from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.flow.child_progress import next_child_action
from sandbox_executor.flow.review.decomposed_parent_scope import classify_parent_review_scope
from sandbox_executor.flow.stages import child_parent_sync
from sandbox_executor.flow.stages.child_parent_sync import _only_tested_head, _sync_and_retest_child
from sandbox_executor.last_test_run import SuiteRun, record_suite_run
from sandbox_executor.ledger import read_merged_rows_at_ref

from tests.flow.decomposition_fakes import ChildReviews, decomposed_flow, push_commit
from tests.flow.helpers import _git
from tests.flow.stages.test_children import _decomposed_context, _is_ancestor, _resume_execute_stage

PLAN = "I-1-parent/P-2-agent-model/_"
CHILD = "I-1-parent/P-2-agent-model/P-3-agent-model/E-4-agent-model/_"
SECRET = "ghp_" + "x" * 24
PAYLOAD = {"plan_branch": PLAN}
REFUSED_TO_SYNC = f"could not be merged into '{PLAN}' (PR #101): "


def _merge_command(head: str, number: int = 101) -> list[str]:
    message = ["--subject", "feat: add the child", "--body", "The child's change."]
    return ["pr", "merge", str(number), "--merge", "--match-head-commit", head, *message]


@dataclass
class _ReadyChild:
    host: Path
    origin: Path
    reviews: ChildReviews
    context: FlowContext
    entry: dict[str, Any]
    child_tip: str
    parent_tip: str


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
            "pr_number": reviews.gh.open_pr(CHILD, PLAN, draft=False),
        }
        context = FlowContext(target_worktree=str(host), token_reduce=False, intent_data={"slug": "parent"})
        yield _ReadyChild(host, origin, reviews, context, entry, child_tip, parent_tip)


def test_the_parent_tip_is_merged_into_the_child_branch_and_pushed_as_a_merge_commit(ready):
    gate = _sync_and_retest_child(ready.context, PAYLOAD, ready.entry)

    assert gate.error is None
    synced = ready.reviews.gh.tips()[CHILD]
    parents = _git(ready.origin, "rev-list", "--parents", "-n", "1", synced).split()
    assert parents == [synced, ready.child_tip, ready.parent_tip]
    assert _git(ready.origin, "log", "-1", "--format=%s", synced) == f"merge: bring {PLAN} in"
    assert ready.reviews.gh.tips()[PLAN] == ready.parent_tip
    assert ready.entry["parent_sync"] == {"head": synced, "parent_tip": ready.parent_tip, "mode": "full"}
    assert "merge_error" not in ready.entry
    assert gate.gh(_merge_command(ready.reviews.gh.tips()[CHILD]), str(ready.host)).returncode == 0
    assert ready.reviews.gh.merge_calls() == [_merge_command(synced)]


def test_the_synced_head_is_tested_in_a_detached_worktree_that_is_removed_afterwards(ready):
    host_before = (_git(ready.host, "symbolic-ref", "HEAD"), _git(ready.host, "rev-parse", "HEAD"))

    _sync_and_retest_child(ready.context, PAYLOAD, ready.entry)

    (call,) = ready.reviews.synced_tests.calls
    assert call["head"] == ready.reviews.gh.tips()[CHILD] != ready.child_tip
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

    _sync_and_retest_child(ready.context, PAYLOAD, ready.entry)

    assert [call["request"] for call in ready.reviews.synced_tests.calls] == [request_keywords]
    assert ready.entry["parent_sync"]["mode"] == mode


def _change_the_child(ready: _ReadyChild, files: dict[str, str], deleted: tuple[str, ...] = ()) -> None:
    work = ready.origin.parent / "pushed-commits"
    _git(work, "fetch", "-q", "origin")
    _git(work, "checkout", "-q", "-B", CHILD, f"origin/{PLAN}")
    for path, text in files.items():
        (work / path).parent.mkdir(parents=True, exist_ok=True)
        (work / path).write_text(text, encoding="utf-8")
    for path in deleted:
        (work / path).unlink()
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "change the child")
    _git(work, "push", "-q", "--force", "origin", f"HEAD:refs/heads/{CHILD}")


def _retest_that_selects_no_test(ready: _ReadyChild) -> child_parent_sync._ParentSyncGate:
    ready.context.targeted_review_tests = True
    ready.reviews.synced_tests.outcomes.append(NOT_MEASURED)
    return _sync_and_retest_child(ready.context, PAYLOAD, ready.entry)


def _assert_halted_as_not_measured(ready: _ReadyChild, gate: child_parent_sync._ParentSyncGate, reason: str) -> None:
    synced = ready.reviews.gh.tips()[CHILD]
    note = f"not measured on the synced head {synced[:12]}: {reason}"
    assert gate.error == f"{REFUSED_TO_SYNC}the tests were {note}"
    assert ready.entry["merge_error"] == f"the tests were {note}"
    assert ready.entry["parent_sync_not_measured"] == note
    assert "parent_sync" not in ready.entry and "failed_tests" not in ready.entry
    assert any(line.endswith(f"Stage 3: sub-intent 'add-the-parser' {note}.") for line in ready.context.logs)
    assert gate.gh(_merge_command(synced), str(ready.host)).returncode == 1
    assert ready.reviews.gh.merge_calls() == []


@pytest.mark.parametrize(
    "path",
    [
        "src/without_a_test.py",
        "tests/data/cases.json",
        "README.md",
        "docs/guide.md",
        "tests/conftest.py",
        "pyproject.toml",
        "plans/I-1-parent/P-3-agent-model.md",
    ],
    ids=["source", "test-data", "readme", "docs-page", "conftest", "pyproject", "plan-of-another-plan"],
)
def test_a_selection_without_a_test_halts_the_child_and_names_the_changed_file(ready, path):
    _change_the_child(ready, {path: "changed\n", "NOTES.md": "notes\n"})

    gate = _retest_that_selects_no_test(ready)

    assert [call["request"] for call in ready.reviews.synced_tests.calls] == [{"targeted": (["NOTES.md", path], [])}]
    _assert_halted_as_not_measured(ready, gate, f"no test was selected for the changed files {path}")


NO_SUMMARY = "no pytest summary line found in the test output"


@pytest.mark.parametrize(
    ("measurement", "reason"),
    [
        (replace(NOT_MEASURED, seconds=1.5), "none of them ran"),
        (TestMeasurement(None, None, None, None, 0, NO_SUMMARY, "", seconds=1.5), NO_SUMMARY),
    ],
    ids=["every-test-skipped", "no-summary"],
)
def test_a_selection_that_ran_without_a_result_halts_and_does_not_say_that_no_test_was_selected(
    ready, measurement, reason
):
    ready.context.targeted_review_tests = True
    ready.reviews.synced_tests.outcomes.append(measurement)

    gate = _sync_and_retest_child(ready.context, PAYLOAD, ready.entry)

    assert len(ready.reviews.synced_tests.calls) == 1
    _assert_halted_as_not_measured(ready, gate, f"the selected tests gave no result: {reason}")


def test_a_child_that_only_deletes_a_test_file_halts_and_names_it(ready):
    deleted = "tests/test_old.py"
    push_commit(ready.origin, PLAN, {deleted: "def test_old(): ...\n"})
    _change_the_child(ready, {}, (deleted,))

    gate = _retest_that_selects_no_test(ready)

    assert len(ready.reviews.synced_tests.calls) == 1
    _assert_halted_as_not_measured(ready, gate, f"no test was selected for the changed files {deleted}")


def test_the_named_files_without_a_test_are_bounded_and_redacted(ready):
    files = {f"src/{SECRET}_{number:02}.py": "x = 1\n" for number in range(12)}
    _change_the_child(ready, files)

    gate = _retest_that_selects_no_test(ready)

    assert gate.error is not None and gate.error.endswith("(+2 more)")
    assert SECRET not in f"{gate.error}{ready.entry}" + "".join(ready.context.logs)


def test_a_diff_that_cannot_be_read_halts_as_not_measured_without_starting_a_test(ready, monkeypatch):
    ready.context.targeted_review_tests = True
    unreadable = subprocess.CompletedProcess(["git"], 128, "", "bad object")
    monkeypatch.setattr(child_parent_sync, "run_git", lambda *_args, **_kwargs: unreadable)

    gate = _sync_and_retest_child(ready.context, PAYLOAD, ready.entry)

    assert ready.reviews.synced_tests.calls == []
    _assert_halted_as_not_measured(ready, gate, "no changed file between the parent tip and this head could be read")
    (line,) = _retest_lines(ready)
    assert line.startswith(
        "source parent_sync_targeted, test_mode=targeted, test_seconds=0.000, error tests not measured"
    )


def test_a_child_that_changes_no_file_halts_as_not_measured_and_says_so(ready):
    push_commit(ready.origin, PLAN, {"src/child.py": "CHILD = 1\n"})

    gate = _retest_that_selects_no_test(ready)

    assert [call["request"] for call in ready.reviews.synced_tests.calls] == [{"targeted": ([], [])}]
    _assert_halted_as_not_measured(ready, gate, "no file changed between the parent tip and this head")


RECORD_FILES = {"NOTES.md": "notes\n", "executions/E-4.md": "# run\n", "holon-knowledge/ledger/plans.jsonl": "{}\n"}


def test_a_child_of_documentation_and_records_goes_on_unmeasured_and_merges_only_the_classified_head(ready):
    _change_the_child(ready, RECORD_FILES)
    ready.entry["merge_error"], ready.entry["failed_tests"] = "stale", {"names": ["tests/test_a.py::test_a"]}

    gate = _retest_that_selects_no_test(ready)

    synced = ready.reviews.gh.tips()[CHILD]
    note = f"not measured on the synced head {synced[:12]}: only documentation or record files changed"
    assert gate.error is None
    assert ready.entry["parent_sync_not_measured"] == note
    assert not {"parent_sync", "failed_tests", "merge_error"} & ready.entry.keys()
    assert any(line.endswith(f"Stage 3: sub-intent 'add-the-parser' {note}.") for line in ready.context.logs)
    assert _retest_lines(ready) == [
        f"source parent_sync_targeted, test_mode=targeted, test_seconds=0.000, error {NO_TARGETED_TESTS_REASON}."
    ]
    later = push_commit(ready.origin, CHILD, {"src/late.py": "LATE = 1\n"})
    refused = gate.gh(_merge_command(later), str(ready.host))
    assert (refused.returncode, ready.reviews.gh.merge_calls()) == (1, [])
    assert refused.stderr.endswith(f"the re-test after the parent sync found nothing to measure on '{synced}'")
    gate.gh(_merge_command(synced), str(ready.host))
    assert ready.reviews.gh.merge_calls() == [_merge_command(synced)]


def test_an_unmeasured_child_is_measured_again_and_a_pass_replaces_the_note(ready):
    _change_the_child(ready, RECORD_FILES)
    _retest_that_selects_no_test(ready)

    gate = _sync_and_retest_child(ready.context, PAYLOAD, ready.entry)

    synced = ready.reviews.gh.tips()[CHILD]
    assert gate.error is None
    assert ready.reviews.synced_tests.heads() == [synced, synced]
    assert ready.entry["parent_sync"] == {"head": synced, "parent_tip": ready.parent_tip, "mode": "targeted"}
    assert "parent_sync_not_measured" not in ready.entry


def test_a_later_child_that_fails_records_only_its_own_failed_tests(ready):
    earlier = ready.entry
    _retest_that_selects_no_test(ready)
    later = {**ready.entry, "index": 2, "slug": "later"}

    def record_a_failing_run() -> None:
        run = SuiteRun("parent sync", "head", "head", False, ("tests/test_b.py::test_b",))
        record_suite_run(run)

    ready.reviews.synced_tests.while_running = record_a_failing_run
    ready.reviews.synced_tests.outcomes.append(TestMeasurement(0.5, 1, 1, 0, 1, None, ""))
    _sync_and_retest_child(ready.context, PAYLOAD, later)

    assert later["failed_tests"] == {"names": ["tests/test_b.py::test_b"], "omitted": 0}
    assert "parent_sync_not_measured" not in later
    assert "failed_tests" not in earlier and "parent_sync_not_measured" in earlier


@pytest.mark.parametrize(
    ("targeted", "outcome", "run_error"),
    [
        (True, TestMeasurement(None, None, None, None, 127, "no runner", ""), "no runner"),
        (False, NOT_MEASURED, NOT_MEASURED.run_error),
    ],
    ids=["targeted-run-that-could-not-start", "full-run-that-measured-nothing"],
)
def test_a_run_that_is_not_a_targeted_selection_naming_no_test_is_not_followed_by_a_second_run(
    ready, targeted, outcome, run_error
):
    ready.context.targeted_review_tests = targeted
    ready.reviews.synced_tests.outcomes.append(outcome)

    gate = _sync_and_retest_child(ready.context, PAYLOAD, ready.entry)

    synced = ready.reviews.gh.tips()[CHILD]
    assert gate.error == REFUSED_TO_SYNC + f"the tests could not run on the synced head {synced[:12]}: {run_error}"
    assert ready.reviews.synced_tests.heads() == [synced]
    assert "parent_sync" not in ready.entry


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
            TestMeasurement(0.5, 1, 1, 0, 0, None, ""),
            "the tests failed on the synced head {head} (exit code 0, pass rate 0.5)",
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
    ids=["failing", "non-zero-exit", "zero-exit-below-full-rate", "run-error", "raising"],
)
def test_a_failing_or_unrunnable_run_blocks_the_child_and_records_no_pass(ready, outcome, detail):
    ready.entry["parent_sync"] = {"head": "an-earlier-head", "parent_tip": ready.parent_tip, "mode": "full"}
    ready.reviews.synced_tests.outcomes.append(outcome)

    gate = _sync_and_retest_child(ready.context, PAYLOAD, ready.entry)

    reason = detail.format(head=ready.reviews.gh.tips()[CHILD][:12])
    assert gate.error == REFUSED_TO_SYNC + reason
    assert ready.entry["merge_error"] == reason
    assert "parent_sync" not in ready.entry
    assert ("failed_tests" in ready.entry) is isinstance(outcome, TestMeasurement)
    assert ready.entry["status"] == "review_done"
    assert ready.reviews.gh.tips()[PLAN] == ready.parent_tip
    assert gate.gh(_merge_command(ready.reviews.gh.tips()[CHILD]), str(ready.host)).returncode == 1
    assert ready.reviews.gh.merge_calls() == []


def test_without_a_replaced_seam_the_review_measurement_is_resolved_when_the_gate_runs(ready, monkeypatch):
    monkeypatch.setattr(child_parent_sync, "run_synced_head_tests", None)

    gate = _sync_and_retest_child(ready.context, PAYLOAD, ready.entry)

    head = ready.reviews.gh.tips()[CHILD][:12]
    assert gate.error == REFUSED_TO_SYNC + (
        f"the tests could not run on the synced head {head}: test task not run in this test"
    )
    assert ready.reviews.synced_tests.heads() == []


def test_a_pass_recorded_for_exactly_the_synced_head_is_not_run_again(ready):
    _sync_and_retest_child(ready.context, PAYLOAD, ready.entry)
    recorded = dict(ready.entry["parent_sync"])

    gate = _sync_and_retest_child(ready.context, PAYLOAD, ready.entry)

    assert gate.error is None
    assert ready.reviews.synced_tests.heads() == [recorded["head"]]
    assert ready.entry["parent_sync"] == recorded
    assert gate.gh(_merge_command(ready.reviews.gh.tips()[CHILD]), str(ready.host)).returncode == 0


@pytest.mark.parametrize(
    "stale",
    [{"head": "0" * 40}, {"mode": "targeted"}, {"mode": None}, "not a record"],
    ids=["another-head", "weaker-mode", "no-mode", "another-shape"],
)
def test_a_record_for_another_head_or_a_weaker_mode_does_not_spare_the_run(ready, stale):
    _sync_and_retest_child(ready.context, PAYLOAD, ready.entry)
    recorded = dict(ready.entry["parent_sync"])
    ready.entry["parent_sync"] = {**recorded, **stale} if isinstance(stale, dict) else stale

    assert _sync_and_retest_child(ready.context, PAYLOAD, ready.entry).error is None

    assert ready.reviews.synced_tests.heads() == [recorded["head"], recorded["head"]]
    assert ready.entry["parent_sync"] == recorded


def test_a_conflicting_parent_change_outside_the_ledger_blocks_the_child_before_any_test(ready):
    parent_tip = push_commit(ready.origin, PLAN, {"src/child.py": "CHILD = 2\n"})

    gate = _sync_and_retest_child(ready.context, PAYLOAD, ready.entry)

    assert gate.error is not None and gate.error.startswith(
        f"{REFUSED_TO_SYNC}bringing '{PLAN}' into the child failed: "
    )
    assert "conflicts in src/child.py" in gate.error
    assert ready.entry["merge_error"] in gate.error
    assert "parent_sync" not in ready.entry
    assert ready.reviews.synced_tests.heads() == []
    assert (ready.reviews.gh.tips()[CHILD], ready.reviews.gh.tips()[PLAN]) == (ready.child_tip, parent_tip)
    assert gate.gh(_merge_command(ready.reviews.gh.tips()[CHILD]), str(ready.host)).returncode == 1


@pytest.mark.parametrize(
    "pull_request",
    [{"state": "MERGED"}, {"state": "CLOSED"}, {"base": "main"}, {"base": "another-plan"}, {"head": "another-child"}],
    ids=["merged", "closed", "base-is-main", "another-base", "another-head"],
)
def test_a_pull_request_the_guarded_merge_would_not_sync_is_neither_synced_nor_tested(ready, pull_request):
    ready.reviews.gh.prs[101].update({"head": CHILD, **pull_request})
    if pull_request.get("head"):
        push_commit(ready.origin, pull_request["head"], {"src/other.py": "OTHER = 1\n"}, base=PLAN)

    gate = _sync_and_retest_child(ready.context, PAYLOAD, ready.entry)

    assert gate.error is None
    assert ready.reviews.synced_tests.heads() == []
    assert (ready.reviews.gh.tips()[CHILD], ready.reviews.gh.tips()[PLAN]) == (ready.child_tip, ready.parent_tip)
    assert "parent_sync" not in ready.entry and "merge_error" not in ready.entry
    refused = gate.gh(_merge_command(ready.child_tip), str(ready.host))
    assert refused.returncode == 1
    assert "passed on no head of this pull request" in refused.stderr
    assert ready.reviews.gh.merge_calls() == []


def test_a_child_without_a_readable_pull_request_is_neither_synced_nor_tested(ready):
    ready.entry["pr_number"] = 999

    gate = _sync_and_retest_child(ready.context, PAYLOAD, ready.entry)

    assert gate.error is None
    assert ready.reviews.synced_tests.heads() == []
    assert ready.reviews.gh.tips()[CHILD] == ready.child_tip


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


SECOND = "add-the-cli-flag"
FAILING = TestMeasurement(0.5, 1, 1, 0, 1, None, "")
SAME_SCOPE = ("scoped_one_reviewer", 1, (), "parent diff matches approved child diffs plus bookkeeping only")


def _merged_heads(reviews: ChildReviews) -> list[str]:
    return [call[call.index("--match-head-commit") + 1] for call in reviews.gh.merge_calls()]


def _during_the_second_review(reviews: ChildReviews, change: Callable[[FlowContext, int], object]) -> None:
    def while_reviewing(ctx: FlowContext, number: int) -> None:
        if ctx.intent_data.get("slug") == SECOND:
            change(ctx, number)

    reviews.while_reviewing = while_reviewing


def _combined_review_scope(origin: Path, ctx: FlowContext, execute: StageResult) -> tuple[Any, ...]:
    approved = [{**entry, "approval_fingerprint": "approved"} for entry in execute.payload["children_progress"]]
    head = f"refs/heads/{ctx.execution_branch}"
    decision = classify_parent_review_scope(str(origin), "refs/heads/main", head, approved)
    return decision.mode, decision.reviewer_count, decision.unapproved_paths, decision.reason


def test_a_child_behind_the_parent_takes_its_tip_and_merges_only_the_head_that_was_tested(flow_repos, tmp_path):
    host, origin = flow_repos
    ctx, _agents = _decomposed_context(host, origin, tmp_path)
    moved: list[str] = []

    with decomposed_flow(origin, tmp_path) as reviews:
        _during_the_second_review(
            reviews,
            lambda _ctx, _number: moved.append(push_commit(origin, ctx.plan_branch, {"plans/late.md": "late\n"})),
        )
        execute = PipelineEngine(ctx).run()["execute"]

    assert execute.status == StageStatus.SUCCESS, execute.error
    first, second = execute.payload["children_progress"]
    assert (first["status"], second["status"]) == ("merged", "merged")
    (parent_tip,) = moved
    synced = reviews.gh.tips()[second["execution_branch"]]
    before_the_sync, brought_in = _git(origin, "show", "-s", "--format=%P", synced).split()
    assert brought_in == parent_tip
    assert not _is_ancestor(origin, parent_tip, before_the_sync)
    first_run, second_run = reviews.synced_tests.calls
    assert (first_run["merge_calls_before"], second_run["merge_calls_before"]) == (0, 1)
    assert (second_run["head"], second_run["detached"], second_run["request"]) == (synced, True, {})
    assert _merged_heads(reviews) == [first_run["head"], synced]
    assert _git(origin, "show", "-s", "--format=%P", second["merge_commit"]).split() == [parent_tip, synced]
    assert _is_ancestor(origin, first["merge_commit"], second["merge_commit"])
    assert second["parent_sync"] == {"head": synced, "parent_tip": parent_tip, "mode": "full"}
    assert _combined_review_scope(origin, ctx, execute) == SAME_SCOPE


@pytest.mark.parametrize(("targeted", "mode"), [(False, "full"), (True, "targeted")], ids=["full", "targeted"])
def test_a_child_that_already_holds_the_parent_tip_is_tested_as_it_is_with_the_selection_of_the_parent(
    flow_repos, tmp_path, targeted, mode
):
    host, origin = flow_repos
    ctx, _agents = _decomposed_context(host, origin, tmp_path)
    ctx.targeted_review_tests = targeted

    with decomposed_flow(origin, tmp_path) as reviews:
        execute = PipelineEngine(ctx).run()["execute"]

    assert execute.status == StageStatus.SUCCESS, execute.error
    progress = execute.payload["children_progress"]
    assert reviews.synced_tests.heads() == [reviews.gh.tips()[entry["execution_branch"]] for entry in progress]
    assert _merged_heads(reviews) == reviews.synced_tests.heads()
    for entry, run in zip(progress, reviews.synced_tests.calls, strict=True):
        recorded = entry["parent_sync"]
        assert (recorded["head"], recorded["mode"]) == (run["head"], mode)
        assert _git(origin, "show", "-s", "--format=%P", entry["merge_commit"]).split() == [
            recorded["parent_tip"],
            run["head"],
        ]
        differing = _git(origin, "diff", "--name-only", "--no-renames", recorded["parent_tip"], run["head"])
        assert run["request"] == ({"targeted": (sorted(differing.splitlines()), [])} if targeted else {})
    assert _combined_review_scope(origin, ctx, execute) == SAME_SCOPE


def test_a_failing_re_test_stops_stage_3_with_the_child_ready_and_a_resume_tests_again_and_merges(flow_repos, tmp_path):
    host, origin = flow_repos
    ctx, agents = _decomposed_context(host, origin, tmp_path)

    with decomposed_flow(origin, tmp_path) as reviews:
        reviews.synced_tests.outcomes += [reviews.synced_tests.PASSED, FAILING]
        halted = PipelineEngine(ctx).run()["execute"]
        first, ready = (dict(entry) for entry in halted.payload["children_progress"])
        plan_tip_when_halted, merges_when_halted = reviews.gh.tips()[ctx.plan_branch], len(reviews.gh.merge_calls())
        dispatched_before, reviewed_before = list(agents.calls), list(reviews.reviewed)
        resumed = _resume_execute_stage(host, agents)

    head = reviews.gh.tips()[ready["execution_branch"]]
    reason = f"the tests failed on the synced head {head[:12]} (exit code 1, pass rate 0.5)"
    assert halted.status == StageStatus.FAILED
    assert halted.error == (
        f"Execute stage failed: sub-intent 2/2 '{SECOND}' could not be merged into '{ctx.plan_branch}' "
        f"(PR #{ready['pr_number']}): {reason}"
    )
    assert (ready["status"], ready["merge_error"], "parent_sync" in ready) == ("review_done", reason, False)
    assert next_child_action(ready) == "merge"
    assert (plan_tip_when_halted, merges_when_halted) == (first["merge_commit"], 1)
    assert resumed.status == StageStatus.SUCCESS, resumed.error
    assert agents.calls == dispatched_before
    assert [review["slug"] for review in reviews.reviewed[len(reviewed_before) :]] == ["budget-test"]
    assert reviews.synced_tests.heads()[1:] == [head, head]
    merged = resumed.payload["children_progress"][1]
    assert (merged["status"], merged["parent_sync"]["head"], "merge_error" in merged) == ("merged", head, False)
    assert _merged_heads(reviews)[1:] == [head]


def _forget_the_recorded_passes(host: Path) -> None:
    checkpoint = Path(get_default_checkpoint_path(str(host), "budget-test"))
    saved = json.loads(checkpoint.read_text(encoding="utf-8"))
    for entry in saved["context"]["stage_results"]["execute"]["payload"]["children_progress"]:
        del entry["parent_sync"]
    checkpoint.write_text(json.dumps(saved), encoding="utf-8")


@pytest.mark.parametrize("pass_is_recorded", [True, False], ids=["recorded-pass", "no-record"])
def test_a_resume_after_a_refused_merge_tests_the_head_again_only_when_no_pass_is_recorded_for_it(
    flow_repos, tmp_path, pass_is_recorded
):
    host, origin = flow_repos
    ctx, agents = _decomposed_context(host, origin, tmp_path)

    with decomposed_flow(origin, tmp_path) as reviews:
        _during_the_second_review(reviews, lambda _ctx, _number: setattr(reviews.gh, "checks_bucket", "fail"))
        halted = PipelineEngine(ctx).run()["execute"]
        tested_before = reviews.synced_tests.heads()
        refused = dict(halted.payload["children_progress"][1])
        reviews.gh.checks_bucket = "pass"
        if not pass_is_recorded:
            _forget_the_recorded_passes(host)
        resumed = _resume_execute_stage(host, agents)

    assert halted.status == StageStatus.FAILED
    assert "CI is not green on the PR head (checks red)" in halted.error
    assert (refused["status"], refused["parent_sync"]["head"]) == ("review_done", tested_before[-1])
    assert reviews.gh.tips()[refused["execution_branch"]] == tested_before[-1]
    assert resumed.status == StageStatus.SUCCESS, resumed.error
    assert reviews.synced_tests.heads() == tested_before + ([] if pass_is_recorded else [tested_before[-1]])
    assert reviews.synced_tests.calls[-1]["merge_calls_before"] == 1
    assert _merged_heads(reviews) == tested_before
    assert resumed.payload["children_progress"][1]["parent_sync"]["head"] == tested_before[-1]


def test_a_parent_change_that_conflicts_with_the_child_stops_stage_3_before_any_test(flow_repos, tmp_path):
    host, origin = flow_repos
    ctx, _agents = _decomposed_context(host, origin, tmp_path)
    tips: dict[str, str] = {}

    def conflict(child: FlowContext, _number: int) -> None:
        ahead = f"refs/heads/{ctx.plan_branch}...refs/heads/{child.execution_branch}"
        tips["file"] = _git(origin, "diff", "--name-only", ahead, "--", "src").splitlines()[0]
        tips["parent"] = push_commit(origin, ctx.plan_branch, {tips["file"]: "PLAN = 'the parent wrote this'\n"})
        tips["child"] = reviews.gh.tips()[child.execution_branch]

    with decomposed_flow(origin, tmp_path) as reviews:
        _during_the_second_review(reviews, conflict)
        execute = PipelineEngine(ctx).run()["execute"]

    second = execute.payload["children_progress"][1]
    assert execute.status == StageStatus.FAILED
    assert execute.error.startswith(
        f"Execute stage failed: sub-intent 2/2 '{SECOND}' could not be merged into '{ctx.plan_branch}' "
        f"(PR #{second['pr_number']}): bringing '{ctx.plan_branch}' into the child failed: "
    )
    assert f"conflicts in {tips['file']}" in execute.error
    assert (second["status"], "parent_sync" in second) == ("review_done", False)
    assert len(reviews.synced_tests.calls) == len(reviews.gh.merge_calls()) == 1
    assert (reviews.gh.tips()[ctx.plan_branch], reviews.gh.tips()[second["execution_branch"]]) == (
        tips["parent"],
        tips["child"],
    )


def test_a_pull_request_that_is_already_merged_is_recorded_without_a_sync_or_a_test(flow_repos, tmp_path):
    host, origin = flow_repos
    ctx, _agents = _decomposed_context(host, origin, tmp_path)
    merged_by_hand: list[str] = []

    def merge_by_hand(child: FlowContext, number: int) -> None:
        merged_by_hand.append(reviews.gh.tips()[child.execution_branch])
        assert reviews.gh(["pr", "ready", str(number)], str(host)).returncode == 0
        done = reviews.gh(_merge_command(merged_by_hand[0], number), str(host))
        assert done.returncode == 0, done.stderr

    with decomposed_flow(origin, tmp_path) as reviews:
        _during_the_second_review(reviews, merge_by_hand)
        execute = PipelineEngine(ctx).run()["execute"]

    assert execute.status == StageStatus.SUCCESS, execute.error
    first, second = execute.payload["children_progress"]
    assert reviews.synced_tests.heads() == [reviews.gh.tips()[first["execution_branch"]]]
    assert reviews.gh.tips()[second["execution_branch"]] == merged_by_hand[0]
    assert (second["status"], "parent_sync" in second) == ("merged", False)
    assert second["merge_commit"] == reviews.gh.prs[second["pr_number"]]["oid"]
    assert _merged_heads(reviews) == [reviews.synced_tests.heads()[0], merged_by_hand[0]]


def test_a_parent_that_moves_during_the_re_test_is_not_merged_into_until_the_new_head_is_tested(flow_repos, tmp_path):
    host, origin = flow_repos
    ctx, agents = _decomposed_context(host, origin, tmp_path)
    moved: list[str] = []

    def move_the_parent_once() -> None:
        if len(reviews.synced_tests.calls) == 2:
            moved.append(push_commit(origin, ctx.plan_branch, {"plans/late.md": "late\n"}))

    with decomposed_flow(origin, tmp_path) as reviews:
        reviews.synced_tests.while_running = move_the_parent_once
        halted = PipelineEngine(ctx).run()["execute"]
        refused = dict(halted.payload["children_progress"][1])
        plan_tip_when_halted, merges_when_halted = reviews.gh.tips()[ctx.plan_branch], len(reviews.gh.merge_calls())
        resumed = _resume_execute_stage(host, agents)

    tested_first, untested = reviews.synced_tests.heads()[1:3]
    assert halted.status == StageStatus.FAILED
    assert f"sub-intent 2/2 '{SECOND}' could not be merged into '{ctx.plan_branch}'" in halted.error
    assert (
        f"refusing to merge head '{untested}': the re-test after the parent sync passed on '{tested_first}'"
        in refused["merge_error"]
    )
    assert _git(origin, "show", "-s", "--format=%P", untested).split() == [tested_first, moved[0]]
    assert (refused["status"], plan_tip_when_halted, merges_when_halted) == ("review_done", moved[0], 1)
    assert resumed.status == StageStatus.SUCCESS, resumed.error
    assert len(reviews.synced_tests.calls) == 3
    merged = resumed.payload["children_progress"][1]
    assert merged["parent_sync"] == {"head": untested, "parent_tip": moved[0], "mode": "full"}
    assert _git(origin, "show", "-s", "--format=%P", merged["merge_commit"]).split() == [moved[0], untested]


def _retest_lines(ready: _ReadyChild) -> list[str]:
    return [line.split(": ", 2)[2] for line in ready.context.logs if "parent-sync re-test" in line]


@pytest.mark.parametrize(
    ("targeted", "mode"), [(True, "targeted"), (False, "full")], ids=["c1-targeted", "c3-review-flag-off"]
)
def test_c1_c3_a_passing_retest_logs_one_line_with_its_mode_and_seconds(ready, targeted, mode):
    ready.context.targeted_review_tests = targeted
    ready.reviews.synced_tests.outcomes.append(TestMeasurement(1.0, 3, 0, 0, 0, None, "", mode=mode, seconds=2.5))

    _sync_and_retest_child(ready.context, PAYLOAD, ready.entry)

    synced = ready.reviews.gh.tips()[CHILD]
    (line,) = [line for line in ready.context.logs if "parent-sync re-test" in line]
    assert line.endswith(
        f"Stage 3: sub-intent 'add-the-parser' parent-sync re-test on {synced}: "
        f"source parent_sync_{mode}, test_mode={mode}, test_seconds=2.500."
    )


@pytest.mark.parametrize(
    ("outcome", "logged"),
    [
        (TestMeasurement(0.5, 1, 1, 0, 1, None, "", seconds=6.0), "test_mode=full, test_seconds=6.000."),
        (
            TestMeasurement(None, None, None, None, 127, "uv missing", "", seconds=0.25),
            "test_mode=full, test_seconds=0.250, error uv missing.",
        ),
        (RuntimeError("the run broke"), "test_mode=full, test_seconds=0.000, error the tests could not run"),
    ],
    ids=["x1-failing", "erroring", "unable-to-run"],
)
def test_c4_x1_a_retest_that_blocks_the_sync_logs_its_mode_and_seconds_before_the_block(
    ready, monkeypatch, outcome, logged
):
    ready.reviews.synced_tests.outcomes.append(outcome)
    blocked_after: list[int] = []
    block = child_parent_sync._blocked

    def counting_lines_then_blocking(*args: Any) -> Any:
        blocked_after.append(len(_retest_lines(ready)))
        return block(*args)

    monkeypatch.setattr(child_parent_sync, "_blocked", counting_lines_then_blocking)

    gate = _sync_and_retest_child(ready.context, PAYLOAD, ready.entry)

    (line,) = _retest_lines(ready)
    assert gate.error is not None and ready.entry["merge_error"]
    assert line.startswith(f"source parent_sync_full, {logged}")
    assert blocked_after == [1]


PARENT_EXEC = "I-1-parent/P-2-agent-model/E-9-agent-model/_"
ROW_PAYLOAD = {"plan_branch": PLAN, "execution_branch": PARENT_EXEC, "execution_id": "E-9-agent-model"}


def _push_parent_execution(ready: _ReadyChild) -> None:
    push_commit(ready.origin, PARENT_EXEC, {"plans/exec.md": "the parent execution\n"}, base="main")
    _git(ready.host, "fetch", "origin", f"+refs/heads/{PARENT_EXEC}:refs/remotes/origin/{PARENT_EXEC}")


def _retest_rows(ready: _ReadyChild) -> list[dict[str, Any]]:
    rows = read_merged_rows_at_ref(str(ready.origin), PARENT_EXEC, "executions.jsonl")
    return [row for row in rows if row.get("action") == "parent_sync_retest"]


def test_c2_an_unmeasured_halt_commits_a_blocked_row_and_an_unmeasured_merge_commits_none(ready):
    _push_parent_execution(ready)
    host_status = _git(ready.host, "status", "--porcelain")
    ready.context.targeted_review_tests = True
    ready.reviews.synced_tests.outcomes += [NOT_MEASURED, NOT_MEASURED]

    halted = _sync_and_retest_child(ready.context, ROW_PAYLOAD, ready.entry)

    (row,) = _retest_rows(ready)
    assert halted.error is not None
    assert (row["outcome"], row["parent_execution_id"], row["synced_head"]) == (
        "blocked",
        "E-9-agent-model",
        ready.reviews.gh.tips()[CHILD],
    )
    assert (row["test_run_source"], row["test_mode"], row["test_seconds"]) == ("parent_sync_targeted", "targeted", 0.0)
    assert row["test_runs"] == [] and "not measured" in row["error_context"]

    _change_the_child(ready, RECORD_FILES)
    assert _sync_and_retest_child(ready.context, ROW_PAYLOAD, ready.entry).error is None

    assert _retest_rows(ready) == [row]
    assert _git(ready.host, "status", "--porcelain") == host_status


def test_c4_x1_a_failing_retest_commits_its_row_before_the_sync_is_blocked(ready, monkeypatch):
    _push_parent_execution(ready)
    ready.reviews.synced_tests.outcomes.append(TestMeasurement(0.5, 1, 1, 0, 1, None, "", seconds=6.0))
    rows_before_block: list[int] = []
    block = child_parent_sync._blocked

    def counting_rows_then_blocking(*args: Any) -> Any:
        rows_before_block.append(len(_retest_rows(ready)))
        return block(*args)

    monkeypatch.setattr(child_parent_sync, "_blocked", counting_rows_then_blocking)

    gate = _sync_and_retest_child(ready.context, ROW_PAYLOAD, ready.entry)

    (row,) = _retest_rows(ready)
    assert gate.error is not None and rows_before_block == [1]
    assert (row["outcome"], row["test_mode"], row["test_seconds"], row["test_runs"]) == ("blocked", "full", 6.0, [])
    assert row["error_context"].startswith("the tests failed on the synced head")


def test_a_cleanup_that_raises_after_a_passing_targeted_run_adds_no_attempt_of_its_own(ready, monkeypatch):
    ready.context.targeted_review_tests = True
    ready.reviews.synced_tests.outcomes.append(TestMeasurement(1.0, 3, 0, 0, 0, None, "", mode="targeted", seconds=2.5))

    def busy_cleanup(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("busy")

    monkeypatch.setattr(child_parent_sync, "_remove_worktree", busy_cleanup)

    gate = _sync_and_retest_child(ready.context, PAYLOAD, ready.entry)

    assert gate.error is not None and "OSError: busy" in gate.error
    assert _retest_lines(ready) == ["source parent_sync_targeted, test_mode=targeted, test_seconds=2.500."]


def test_a_resume_after_an_unmeasured_halt_measures_the_child_again_and_merges_it(flow_repos, tmp_path):
    host, origin = flow_repos
    ctx, agents = _decomposed_context(host, origin, tmp_path)
    ctx.targeted_review_tests = True

    with decomposed_flow(origin, tmp_path) as reviews:
        reviews.synced_tests.outcomes += [reviews.synced_tests.PASSED, NOT_MEASURED]
        halted = PipelineEngine(ctx).run()["execute"]
        second = dict(halted.payload["children_progress"][1])
        resumed = _resume_execute_stage(host, agents)

    head = reviews.gh.tips()[second["execution_branch"]]
    assert halted.status == StageStatus.FAILED and "failed_tests" not in halted.payload
    assert "no test was selected for the changed files" in second["merge_error"]
    assert "parent_sync_not_measured" in second and "parent_sync" not in second
    assert resumed.status == StageStatus.SUCCESS, resumed.error
    assert reviews.synced_tests.heads()[1:] == [head, head]
    merged = resumed.payload["children_progress"][1]
    assert (merged["status"], merged["parent_sync"]["head"]) == ("merged", head)
    assert "parent_sync_not_measured" not in merged
