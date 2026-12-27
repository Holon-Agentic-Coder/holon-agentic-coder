from __future__ import annotations

import subprocess
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow.checkpoint import save_checkpoint
from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.flow.child_progress import (
    FAILED,
    IN_PROGRESS,
    MERGED,
    PENDING,
    PROGRESS_KEY,
    REVIEW_DONE,
    _child_intent_branch,
    has_recorded_decomposition,
    initial_progress,
    next_child_action,
    reconcile_with_origin,
)
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.github.merge import merge_child_pr
from sandbox_executor.flow.sub_intent_records import _SubIntentLookupError

from tests.flow.decomposition_fakes import AGENT, MODEL, child_branch, publish_child
from tests.flow.fake_gh import FakeGitHub
from tests.flow.helpers import _git

PLAN = "I-1-root/P-2-agent-model/_"
MERGE_COMMIT = "abc123de" * 5
CO_AUTHOR = "Co-authored-by: Agent <agent@example.test>"
OLD_CHILD = "I-1-root/P-2-agent-model--1-x/_"
ITEMS = [{"slug": "add-the-parser"}, {"slug": "Add the CLI flag!"}, {}]


CLOCK = 1798007237


def _new_entries(host: Path, items: list[dict[str, str]], plan: str = PLAN) -> list[dict[str, Any]]:
    context = FlowContext(repo_dir=str(host), agent=AGENT, model=MODEL, token_reduce=False)
    return initial_progress(items, plan, context, CLOCK)


def _entry(**facts):
    entry = {"index": 1, "slug": "x", "intent_branch": OLD_CHILD, "original_slug": None, "status": PENDING}
    return {**entry, "execution_branch": None, "pr_number": None, "pr_url": None, "merge_commit": None, **facts}


def test_initial_progress_names_each_child_as_a_plan_branch_directly_under_the_plan(flow_repos):
    host, _origin = flow_repos

    progress = _new_entries(host, ITEMS)

    assert [e["intent_branch"] for e in progress] == [
        child_branch(PLAN, CLOCK),
        child_branch(PLAN, CLOCK, "-2"),
        child_branch(PLAN, CLOCK, "-3"),
    ]
    assert not any("--" in e["intent_branch"] or "parser" in e["intent_branch"] for e in progress)
    assert [e["index"] for e in progress] == [1, 2, 3]
    assert {e["status"] for e in progress} == {PENDING}
    assert progress[2]["slug"] == "sub-intent-3"


def test_a_decomposition_without_a_checkpoint_entry_reuses_the_children_recorded_on_origin(flow_repos):
    host, _origin = flow_repos
    _git(host, "push", "-q", "origin", f"origin/main:refs/heads/{PLAN}")
    items = [{"slug": "a", "goal": "Do a"}, {"slug": "b", "goal": "Do b"}]
    first = _new_entries(host, items)
    publish_child(host, first[1]["intent_branch"], PLAN, "b", "Do b")

    resumed = _new_entries(host, items)

    assert resumed[1]["intent_branch"] == first[1]["intent_branch"]
    # why: the plain id is free on origin, so the item that was never cut gets the name it had before the stop
    assert resumed[0]["intent_branch"] == first[0]["intent_branch"]
    assert len({e["intent_branch"] for e in resumed}) == 2


def test_an_old_form_child_on_origin_is_reused_while_a_new_item_gets_a_plan_branch(flow_repos):
    host, _origin = flow_repos
    _git(host, "push", "-q", "origin", f"origin/main:refs/heads/{PLAN}", f"origin/main:refs/heads/{OLD_CHILD}")

    old, new = _new_entries(host, [{"slug": "x"}, {"slug": "never-started"}])

    assert old["intent_branch"] == OLD_CHILD
    assert new["intent_branch"] == child_branch(PLAN, CLOCK)


def test_a_failed_fetch_of_the_children_names_no_branch(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "main")

    with pytest.raises(_SubIntentLookupError, match="could not fetch the child branches of"):
        _new_entries(tmp_path, ITEMS)

    assert _git(tmp_path, "for-each-ref") == ""


@pytest.mark.parametrize(
    ("facts", "checkpoint", "expected"),
    [
        ({}, False, "dispatch"),
        ({"status": MERGED, "pr_number": 7}, False, "skip"),
        ({"status": REVIEW_DONE, "pr_number": 7}, False, "merge"),
        ({"status": REVIEW_DONE}, False, "resume"),
        ({"execution_branch": "I-1/P-2--1-x/P-3/E-4/_"}, False, "resume"),
        ({"pr_number": 7}, False, "resume"),
        ({"pr_url": "https://example.test/pull/7"}, False, "resume"),
        ({"intent_branch_on_origin": True}, False, "resume"),
        ({"origin_lookup_failed": True}, False, "resume"),
        ({"status": IN_PROGRESS}, False, "resume"),
        ({"status": FAILED}, False, "resume"),
        ({}, True, "resume"),
    ],
    ids=[
        "nothing-anywhere",
        "merged",
        "review-done-with-pr",
        "review-done-without-pr",
        "execution-branch-no-pr",
        "pr-number",
        "pr-url",
        "intent-branch",
        "lookup-failed",
        "in-progress",
        "failed",
        "checkpoint",
    ],
)
def test_next_child_action_decision_table(facts, checkpoint, expected):
    assert next_child_action(_entry(**facts), checkpoint_exists=checkpoint) == expected


def test_has_recorded_decomposition_needs_both_the_flag_and_progress():
    execute = partial(StageResult, stage=FlowStage.EXECUTE, status=StageStatus.FAILED)
    assert has_recorded_decomposition(execute(payload={"decomposed": True, PROGRESS_KEY: [_entry()]})) is True
    assert has_recorded_decomposition(execute(payload={"decomposed": True, PROGRESS_KEY: []})) is False
    assert has_recorded_decomposition(execute(payload={"decomposed": True})) is False
    assert has_recorded_decomposition(execute(payload={PROGRESS_KEY: [_entry()]})) is False
    assert has_recorded_decomposition(None) is False


def test_default_checkpoint_path_is_the_path_save_checkpoint_writes_and_distinct_per_child(flow_repos, tmp_path):
    parent = FlowContext(repo_dir=str(tmp_path), token_reduce=False)
    paths = []
    for entry in _new_entries(flow_repos[0], ITEMS[:2]):
        child = FlowContext(
            repo_dir=str(tmp_path),
            token_reduce=False,
            intent_data={
                "slug": entry["slug"],
                "branch": entry["intent_branch"].removesuffix("/_"),
                "parent_intent_id": PLAN,
            },
        )
        assert save_checkpoint(child) == get_default_checkpoint_path(
            parent.target_worktree, entry["intent_branch"].removesuffix("/_")
        )
        paths.append(get_default_checkpoint_path(parent.target_worktree, entry["intent_branch"].removesuffix("/_")))
    assert len(set(paths)) == 2


@pytest.fixture(params=["old-form", "new-form"])
def origin_with_child(request: pytest.FixtureRequest, tmp_path: Path) -> tuple[Path, Path, str, str]:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
    work = tmp_path / "seed"
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True, capture_output=True)
    _git(work, "remote", "add", "origin", str(origin))
    (work / "README.md").write_text("seed\n", encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "seed")
    is_new_form = request.param == "new-form"
    intent = child_branch(PLAN, 3) if is_new_form else OLD_CHILD
    plan = intent if is_new_form else f"{intent.removesuffix('/_')}/P-3-agent-model/_"
    execution = f"{plan.removesuffix('/_')}/E-4-agent-model/_"
    below_child = f"{intent.removesuffix('/_')}/P-9-agent-model/E-9-agent-model/_"
    for branch in ("main", PLAN, intent, plan, execution, *([below_child] if is_new_form else [])):
        _git(work, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
    host = tmp_path / "host"
    subprocess.run(["git", "clone", "-q", str(origin), str(host)], check=True, capture_output=True)
    return origin, host, execution, intent


def test_reconcile_fills_in_the_execution_branch_and_pr_from_origin(origin_with_child, tmp_path):
    origin, host, execution, intent = origin_with_child
    gh = FakeGitHub(origin, tmp_path)
    number = gh.open_pr(execution, PLAN)
    progress = [_entry(intent_branch=intent, status=IN_PROGRESS)]

    notes = reconcile_with_origin(str(host), progress, PLAN, runner=gh)

    assert notes == []
    assert progress[0]["execution_branch"] == execution
    assert progress[0]["pr_number"] == number
    assert progress[0]["pr_url"].endswith(f"/pull/{number}")
    assert next_child_action(progress[0]) == "resume"


def test_a_draft_child_pull_request_is_taken_out_of_draft_and_merged_into_its_plan_branch(origin_with_child, tmp_path):
    origin, host, execution, _intent = origin_with_child
    gh = FakeGitHub(origin, tmp_path)
    number = gh.open_pr(execution, PLAN)

    result = merge_child_pr(str(host), number, PLAN, runner=gh)

    assert result.merged, result.reason
    assert [call for call in gh.calls if call[:2] == ["pr", "ready"]] == [["pr", "ready", str(number)]]


def test_a_draft_pull_request_based_on_main_is_neither_taken_out_of_draft_nor_merged(origin_with_child, tmp_path):
    origin, host, execution, _intent = origin_with_child
    gh = FakeGitHub(origin, tmp_path)
    number = gh.open_pr(execution, "main")

    result = merge_child_pr(str(host), number, PLAN, runner=gh)

    assert not result.merged
    assert gh.prs[number]["draft"] is True
    assert not [call for call in gh.calls if call[:2] in (["pr", "ready"], ["pr", "merge"])]


def test_reconcile_promotes_a_merged_pr_and_origin_overrides_a_stale_checkpoint(origin_with_child, tmp_path):
    origin, host, execution, intent = origin_with_child
    gh = FakeGitHub(origin, tmp_path)
    number = gh.open_pr(execution, PLAN)
    gh.prs[number].update(state="MERGED", oid=MERGE_COMMIT)
    gh.commit_messages[MERGE_COMMIT] = "feat: x (#101)"
    progress = [
        _entry(intent_branch=intent, status=REVIEW_DONE, execution_branch="I-1-root/stale/E-1-a-b/_", pr_number=99)
    ]

    notes = reconcile_with_origin(str(host), progress, PLAN, runner=gh)

    assert progress[0]["status"] == MERGED
    assert progress[0]["merge_commit"] == MERGE_COMMIT
    assert progress[0]["execution_branch"] == execution
    assert progress[0]["pr_number"] == number
    assert any("execution_branch" in note for note in notes)
    assert any("pr_number" in note for note in notes)
    assert next_child_action(progress[0]) == "skip"


@pytest.mark.parametrize("status", [PENDING, IN_PROGRESS, FAILED, REVIEW_DONE])
@pytest.mark.parametrize(
    ("message", "fragment"),
    [
        (f"feat: x (#101)\n\n{CO_AUTHOR}", f"its message carries the attribution line '{CO_AUTHOR}'"),
        (None, "its commit message could not be read: "),
    ],
    ids=["attributed", "unreadable"],
)
def test_a_merged_pr_with_an_unacceptable_message_is_left_to_the_guarded_merge(
    origin_with_child, tmp_path, status, message, fragment
):
    origin, host, execution, intent = origin_with_child
    gh = FakeGitHub(origin, tmp_path)
    number = gh.open_pr(execution, PLAN)
    gh.prs[number].update(state="MERGED", oid=MERGE_COMMIT)
    if message is not None:
        gh.commit_messages[MERGE_COMMIT] = message
    progress = [_entry(intent_branch=intent, status=status)]

    (note,) = reconcile_with_origin(str(host), progress, PLAN, runner=gh)

    assert f"PR #{number} not promoted" in note and MERGE_COMMIT in note and fragment in note
    assert progress[0]["status"] == REVIEW_DONE
    assert progress[0]["merge_commit"] is None
    assert fragment in progress[0]["merge_error"]
    assert next_child_action(progress[0], checkpoint_exists=True) == "merge"


def test_a_merged_pr_is_promoted_once_its_message_can_be_read(origin_with_child, tmp_path):
    origin, host, execution, intent = origin_with_child
    gh = FakeGitHub(origin, tmp_path)
    number = gh.open_pr(execution, PLAN)
    gh.prs[number].update(state="MERGED", oid=MERGE_COMMIT)
    gh.commit_messages[MERGE_COMMIT] = "feat: x (#101)"
    gh.commit_message_reads_fail = True
    progress = [_entry(intent_branch=intent, status=IN_PROGRESS)]
    reconcile_with_origin(str(host), progress, PLAN, runner=gh)
    assert "HTTP 502" in progress[0]["merge_error"]

    gh.commit_message_reads_fail = False
    reconcile_with_origin(str(host), progress, PLAN, runner=gh)

    assert (progress[0]["status"], progress[0]["merge_commit"]) == (MERGED, MERGE_COMMIT)
    assert "merge_error" not in progress[0]


def test_a_pr_merged_into_another_base_is_not_promoted(origin_with_child, tmp_path):
    origin, host, execution, intent = origin_with_child
    gh = FakeGitHub(origin, tmp_path)
    number = gh.open_pr(execution, "main")
    gh.prs[number].update(state="MERGED", oid="abc123")
    progress = [_entry(intent_branch=intent, status=REVIEW_DONE)]

    notes = reconcile_with_origin(str(host), progress, PLAN, runner=gh)

    assert progress[0]["status"] == REVIEW_DONE
    assert progress[0]["pr_number"] == number
    assert progress[0].get("merge_commit") is None
    assert any("not promoted" in note and "'main'" in note for note in notes)
    assert next_child_action(progress[0]) == "merge"


def test_an_execution_branch_without_a_pr_resumes_and_a_failed_lookup_never_dispatches(origin_with_child, tmp_path):
    origin, host, execution, intent = origin_with_child
    gh = FakeGitHub(origin, tmp_path)
    progress = [_entry(intent_branch=intent)]

    reconcile_with_origin(str(host), progress, PLAN, runner=gh)
    assert progress[0]["execution_branch"] == execution and progress[0]["pr_number"] is None
    assert next_child_action(progress[0]) == "resume"

    fresh = [_entry(intent_branch=intent)]
    reconcile_with_origin(
        str(host),
        fresh,
        PLAN,
        runner=lambda args, cwd: subprocess.CompletedProcess(["gh", *args], 1, "", "HTTP 502"),
    )
    assert fresh[0]["origin_lookup_failed"] is True
    assert next_child_action(fresh[0]) == "resume"


def test_a_child_with_nothing_on_origin_is_dispatched_and_a_merged_entry_is_not_queried(origin_with_child, tmp_path):
    origin, host, _, _ = origin_with_child
    gh = FakeGitHub(origin, tmp_path)
    nothing = _new_entries(host, [{"slug": "never-started"}])[0]
    merged = _entry(status=MERGED, pr_number=5)

    reconcile_with_origin(str(host), [nothing, merged], PLAN, runner=gh)

    assert next_child_action(nothing) == "dispatch"
    assert nothing["intent_branch_on_origin"] is False
    assert next_child_action(merged) == "skip"
    assert gh.calls == []


def test_a_failed_origin_fetch_marks_the_entry_for_resume(tmp_path):
    progress = [_entry()]
    reconcile_with_origin(str(tmp_path), progress, PLAN, runner=FakeGitHub(tmp_path, tmp_path))
    assert progress[0]["origin_lookup_failed"] is True
    assert next_child_action(progress[0]) == "resume"


def test_an_old_form_child_with_a_long_slug_is_found_by_its_cut_name(flow_repos) -> None:
    host, _origin = flow_repos
    long_slug = "very-long-slug-" * 20
    old_child = f"{PLAN.removesuffix('/_')}--1-very-long-slug-very-long-slug/_"
    _git(host, "push", "-q", "origin", f"origin/main:refs/heads/{old_child}")

    cut, untouched = _new_entries(host, [{"slug": long_slug}, {"slug": "x"}])

    assert cut["intent_branch"] == old_child
    assert cut["original_slug"] is None and untouched["original_slug"] is None


def test_an_old_form_child_keeps_the_original_of_its_shortened_slug(flow_repos) -> None:
    host, _origin = flow_repos
    # why: below a deep parent the 32-character slug leaves no room for a plan and execution, so it is shortened
    deep_plan = f"I-1-{'a' * 130}/P-2-CLA-CS5.5/_"
    slug = "b" * 32
    old_child = f"{_child_intent_branch(deep_plan, 1, slug).name}/_"
    assert slug not in old_child
    _git(host, "push", "-q", "origin", f"origin/main:refs/heads/{old_child}")

    shortened, untouched = _new_entries(host, [{"slug": slug}, {"slug": "x"}], deep_plan)

    assert (shortened["intent_branch"], shortened["original_slug"]) == (old_child, slug)
    assert untouched["original_slug"] is None
