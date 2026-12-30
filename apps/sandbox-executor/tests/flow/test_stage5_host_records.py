from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import PipelineEngine, stage5, target_sync_merge
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.host_flow_records import _merge_record, _split_record
from sandbox_executor.flow.stages.flow_start_record import _new_start_key, _write_flow_start_record
from sandbox_executor.flow.target_probe import TargetProbe
from sandbox_executor.flow.target_sync import sync_with_target
from sandbox_executor.flow.target_sync_result import CodeResolution, SyncBoundary, SyncRequest, SyncResult
from sandbox_executor.flow.target_sync_resume import adopt_merge_in_progress

from tests.flow.decomposition_fakes import NestedRoleAgents, decomposed_flow
from tests.flow.helpers import SUB_INTENT_LIST, _budget_context
from tests.flow.test_stage5_target_content import (
    EXECUTION_BRANCH,
    OWN,
    PART,
    PLAN_BRANCH,
    TAKEN,
    _commit,
    _context,
    _fail_reads_matching,
    _git,
)
from tests.flow.test_stage5_target_content import repo as repo
from tests.flow.test_target_sync_resume import _interrupted_merge

HIDDEN = "src/hidden.py"
RESOLVED_TEST = "tests/test_app.py"
CONFLICTING = {OWN: "of main\n", RESOLVED_TEST: "of main\n"}
OF_A_PART = "src/of_a_part.py"
PLAN_FILE = "plans/I-1-demo/P-2-ANA-G4N.md"
NOTES = "executions/E-3-ANA-G4N.md"
LEDGER = "holon-knowledge/ledger/executions.jsonl"
PENDING_ROWS = "holon-knowledge/ledger/pending/plans/I-1-demo.jsonl"
REFUSED = "fatal: Authentication failed"


def _assert_parents(repo: Path, *expected: str) -> None:
    stored = _git(repo, "--no-replace-objects", "cat-file", "commit", "HEAD").split("\n\n")[0]
    assert tuple(line[7:] for line in stored.splitlines() if line.startswith("parent ")) == expected


def _move_head_to(repo: Path, tree_of: str, *parents: str) -> None:
    commits = [_git(repo, "rev-parse", parent) for parent in parents]
    linked = [argument for commit in commits for argument in ("-p", commit)]
    head = _git(repo, "commit-tree", f"{tree_of}^{{tree}}", *linked, "-m", "another shape")
    _git(repo, "reset", "-q", "--hard", head)
    _assert_parents(repo, *commits)


def _one_more_commit(repo: Path) -> None:
    before = _git(repo, "rev-parse", "HEAD")
    _commit(repo, OWN, "own, once more\n")
    _assert_parents(repo, before)


def _advance_target(repo: Path, **files: str) -> None:
    _git(repo, "checkout", "-q", "main")
    for path, text in (files or {"src/later.py": "later\n"}).items():
        _commit(repo, path, text)
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "checkout", "-q", EXECUTION_BRANCH)


def _plain_commit(repo: Path) -> None:
    before = _git(repo, "rev-parse", "HEAD")
    _commit(repo, HIDDEN, "hidden\n")
    _assert_parents(repo, before)


def _merge_of_an_earlier_flow_commit(repo: Path) -> None:
    earlier = _git(repo, "rev-parse", "HEAD")
    _plain_commit(repo)
    _move_head_to(repo, "HEAD", earlier, "HEAD")


def _target_as_first_parent(repo: Path) -> None:
    _plain_commit(repo)
    _move_head_to(repo, "HEAD", "main", "HEAD")


def _target_as_first_parent_and_one_more(repo: Path) -> None:
    _target_as_first_parent(repo)
    _one_more_commit(repo)


def _older_target_as_first_parent(repo: Path) -> None:
    _plain_commit(repo)
    _move_head_to(repo, "HEAD", "main~1", "HEAD")


def _merge_of_the_target_adding_the_file(repo: Path) -> None:
    _advance_target(repo)
    before = _git(repo, "rev-parse", "HEAD")
    _git(repo, "merge", "-q", "--no-ff", "--no-commit", "main")
    (repo / HIDDEN).write_text("hidden\n")
    _git(repo, "add", "--", HIDDEN)
    _git(repo, "commit", "-q", "-m", "merge main")
    _assert_parents(repo, before, _git(repo, "rev-parse", "main"))


def _one_commit_on_the_target(repo: Path) -> None:
    _plain_commit(repo)
    _move_head_to(repo, "HEAD", "main")


def _parentless_first_parent(repo: Path) -> None:
    _plain_commit(repo)
    parentless = _git(repo, "commit-tree", "HEAD^{tree}", "-m", "no parent")
    _move_head_to(repo, "HEAD", parentless, "HEAD")


def _parentless_first_parent_and_one_more(repo: Path) -> None:
    _parentless_first_parent(repo)
    _one_more_commit(repo)


def _behind_a_graft(repo: Path) -> None:
    _advance_target(repo)
    _plain_commit(repo)
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "grafts").write_text(
        f"{_git(repo, 'rev-parse', 'main')} {_git(repo, 'rev-parse', 'HEAD')}\n"
    )
    assert _git(repo, "merge-base", "HEAD", "main") == _git(repo, "rev-parse", "HEAD")


def _behind_a_replace_reference(repo: Path) -> None:
    _plain_commit(repo)
    same_tree = _git(repo, "commit-tree", "HEAD^{tree}", "-p", "main~1", "-m", "the tree of the head")
    _git(repo, "replace", _git(repo, "rev-parse", "main"), same_tree)
    assert not _git(repo, "diff", "--name-only", _git(repo, "merge-base", "HEAD", "main"), "HEAD")


def _behind_a_forged_commit_graph(repo: Path) -> None:
    _plain_commit(repo)
    _git(repo, "commit-graph", "write", "--reachable")
    graph = repo / ".git" / "objects" / "info" / "commit-graph"
    of_the_head, of_the_target = (bytes.fromhex(_git(repo, "rev-parse", f"{ref}^{{tree}}")) for ref in ("HEAD", "main"))
    forged = graph.read_bytes()[:-20].replace(of_the_head, of_the_target)
    graph.unlink()
    graph.write_bytes(forged + hashlib.sha1(forged, usedforsecurity=False).digest())
    assert not _git(repo, "diff", "--name-only", "main", "HEAD")


def _add_a_gitlink(repo: Path) -> None:
    _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{_git(repo, 'rev-parse', 'main')},{HIDDEN}")
    _git(repo, "commit", "-q", "-m", "add a gitlink")


def _behind_a_setting_that_ignores_every_submodule(repo: Path) -> None:
    _add_a_gitlink(repo)
    _git(repo, "config", "diff.ignoreSubmodules", "all")
    assert not _git(repo, "diff", "--name-only", "HEAD~1", "HEAD")


def _behind_a_setting_that_ignores_this_submodule(repo: Path) -> None:
    _add_a_gitlink(repo)
    (repo / ".gitmodules").write_text(f'[submodule "hidden"]\n\tpath = {HIDDEN}\n\turl = ./hidden\n\tignore = all\n')
    assert not _git(repo, "-c", "diff.ignoreSubmodules=none", "diff", "--name-only", "HEAD~1", "HEAD")


HISTORIES = {
    "plain commit": _plain_commit,
    "merge of an earlier flow commit and the commit": _merge_of_an_earlier_flow_commit,
    "target first": _target_as_first_parent,
    "target first and one more commit": _target_as_first_parent_and_one_more,
    "older target first": _older_target_as_first_parent,
    "merge of the target adding the file": _merge_of_the_target_adding_the_file,
    "one commit on the target": _one_commit_on_the_target,
    "parentless commit first": _parentless_first_parent,
    "parentless commit first and one more commit": _parentless_first_parent_and_one_more,
    "graft": _behind_a_graft,
    "replace reference": _behind_a_replace_reference,
    "forged commit graph": _behind_a_forged_commit_graph,
    "every submodule ignored": _behind_a_setting_that_ignores_every_submodule,
    "this submodule ignored": _behind_a_setting_that_ignores_this_submodule,
}


def _leave_the_plan(_repo: Path) -> None:
    pass


def _move_the_plan_to_the_head(repo: Path) -> None:
    _git(repo, "branch", "-f", PLAN_BRANCH, "HEAD")
    _git(repo, "update-ref", f"refs/remotes/origin/{PLAN_BRANCH}", "HEAD")


def _move_the_plan_past_the_head(repo: Path) -> None:
    past = _git(repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "past the head")
    _git(repo, "branch", "-f", PLAN_BRANCH, past)


PLAN_PLACES = {
    "plan unmoved": _leave_the_plan,
    "plan at the head": _move_the_plan_to_the_head,
    "plan past the head": _move_the_plan_past_the_head,
}


def _named_files(repo: Path) -> tuple[bool, tuple[str, ...]]:
    readiness = stage5._check_stage5_readiness(_context(repo, scope=[OWN]))
    return readiness.ready, readiness.out_of_scope_files


@pytest.mark.parametrize("place_the_plan", PLAN_PLACES.values(), ids=PLAN_PLACES.keys())
@pytest.mark.parametrize("history", HISTORIES.values(), ids=HISTORIES.keys())
def test_a_file_outside_the_touch_set_is_named_whatever_the_history_looks_like(
    repo: Path, history: Callable[[Path], None], place_the_plan: Callable[[Path], None]
) -> None:
    history(repo)
    place_the_plan(repo)

    assert _named_files(repo) == (False, (HIDDEN,))


@pytest.mark.parametrize("split", [False, True], ids=["one flow", "split"])
def test_a_head_without_a_common_commit_stops_with_the_reason(repo: Path, split: bool) -> None:
    _plain_commit(repo)
    _move_head_to(repo, "HEAD")
    _move_the_plan_to_the_head(repo)
    if split:
        _split_record(str(repo), PLAN_BRANCH).write([PART])

    readiness = stage5._check_stage5_readiness(_context(repo, scope=[OWN]))

    assert (readiness.ready, readiness.out_of_scope_files) == (False, ())
    assert f"no common commit with '{PLAN_BRANCH if split else 'main'}'" in str(readiness.detail)


def _publish_code_on_the_plan(repo: Path, path: str = HIDDEN) -> None:
    _git(repo, "checkout", "-q", PLAN_BRANCH)
    _commit(repo, path, "from the plan\n")
    _git(repo, "push", "-q", "origin", PLAN_BRANCH)
    _git(repo, "checkout", "-q", "-B", EXECUTION_BRANCH)
    _commit(repo, OWN, "own\n")


@pytest.mark.parametrize("second_branch", [False, True], ids=["alone", "with a second branch named like a part"])
def test_code_on_the_published_plan_branch_of_an_unsplit_flow_is_named(repo: Path, second_branch: bool) -> None:
    _publish_code_on_the_plan(repo)
    if second_branch:
        _git(repo, "push", "-q", "origin", f"main:refs/heads/{PART}")

    assert _named_files(repo) == (False, (HIDDEN,))


def test_a_checkpoint_that_says_split_does_not_make_a_flow_split(repo: Path) -> None:
    _publish_code_on_the_plan(repo)
    context = _context(repo, scope=[OWN])
    payload = {"decomposed": True, "plan_branch": PLAN_BRANCH, "children": [{"intent_branch": PART}]}
    checkpoint = Path(_new_start_key(str(repo), context.intent_data))
    checkpoint.parent.mkdir(parents=True)
    checkpoint.write_text(
        json.dumps({"context": context.to_dict(), "stage_results": {"execute": {"payload": payload}}})
    )
    context.checkpoint_path = str(checkpoint)
    context.stage_results[FlowStage.EXECUTE.value] = StageResult(
        stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS, payload=payload
    )

    readiness = stage5._check_stage5_readiness(context)

    assert (readiness.ready, readiness.out_of_scope_files) == (False, (HIDDEN,))


def _resolver(worktree: str, code_paths: list[str], _probe: TargetProbe) -> CodeResolution:
    for path in (*code_paths, RESOLVED_TEST):
        (Path(worktree) / path).write_text("resolved\n")
        _git(Path(worktree), "add", "--", path)
    return CodeResolution(resolved=True, tier="fake", attempts=1, test_result="passed", test_edits=(RESOLVED_TEST,))


def _sync_request(repo: Path) -> SyncRequest:
    ledger = str(repo / LEDGER)
    boundary = SyncBoundary.STAGE_START
    return SyncRequest(
        str(repo), EXECUTION_BRANCH, "main", "review", boundary, ledger, "E-3-ANA-G4N", code_resolver=_resolver
    )


def _adopted(request: SyncRequest) -> SyncResult:
    _interrupted_merge(Path(request.worktree), "origin/main")
    adoption = adopt_merge_in_progress(request)
    assert adoption is not None and adoption.result is not None
    return adoption.result


def _push_refused(*_args: object, **_kwargs: object) -> None:
    raise TimeoutError("push rejected: timed out")


def _merge_record_file(repo: Path, commit: str) -> Path:
    return repo.parent / "home" / ".holon" / "flow-trust" / "flow-merges" / _merge_record(str(repo), commit).file_name


@pytest.mark.parametrize("split", [False, True], ids=["one flow", "split"])
@pytest.mark.parametrize("push_fails", [False, True], ids=["pushed", "push failed"])
@pytest.mark.parametrize("sync", [sync_with_target, _adopted], ids=["synced", "adopted"])
def test_a_file_only_a_recorded_merge_of_the_target_edited_is_not_named(
    repo: Path,
    sync: Callable[[SyncRequest], SyncResult],
    push_fails: bool,
    split: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if split:
        _split_record(str(repo), PLAN_BRANCH).write([PART])
    if push_fails:
        monkeypatch.setattr(target_sync_merge, "push_commit", _push_refused)
    _advance_target(repo, **CONFLICTING)
    before = _git(repo, "rev-parse", "HEAD")

    result = sync(_sync_request(repo))

    assert result.status == ("blocked" if push_fails else "merged")
    _assert_parents(repo, before, _git(repo, "rev-parse", "main"))
    assert _named_files(repo) == (True, ())


def _without_the_record(repo: Path) -> None:
    result = sync_with_target(_sync_request(repo))
    _merge_record_file(repo, result.head_after).unlink()


def _after_a_flow_commit_changed_the_file(repo: Path) -> None:
    _commit(repo, RESOLVED_TEST, "of the flow\n")
    sync_with_target(_sync_request(repo))


def _after_a_flow_commit_a_shallow_file_hides(repo: Path) -> None:
    _commit(repo, RESOLVED_TEST, "of the flow\n")
    _one_more_commit(repo)
    visible = _git(repo, "rev-parse", "HEAD")
    sync_with_target(_sync_request(repo))
    (repo / ".git" / "shallow").write_text(f"{visible}\n")
    assert _git(repo, "rev-list", "HEAD", "--not", "main").split() == [_git(repo, "rev-parse", "HEAD"), visible]


def _then_the_file_changed_again(repo: Path) -> None:
    sync_with_target(_sync_request(repo))
    _commit(repo, RESOLVED_TEST, "changed again\n")


def _then_changed_and_taken_back(repo: Path) -> None:
    _then_the_file_changed_again(repo)
    _commit(repo, RESOLVED_TEST, "resolved\n")


def _then_changed_by_a_merge_without_a_record(repo: Path) -> None:
    sync_with_target(_sync_request(repo))
    recorded = _git(repo, "rev-parse", "HEAD")
    _then_the_file_changed_again(repo)
    changed = _git(repo, "rev-parse", "HEAD")
    _git(repo, "reset", "-q", "--hard", recorded)
    _one_more_commit(repo)
    _move_head_to(repo, changed, "HEAD", recorded)


def _then_a_merge_dropped_it_again(repo: Path) -> None:
    sync_with_target(_sync_request(repo))
    _git(repo, "rm", "-q", "--", RESOLVED_TEST)
    _git(repo, "commit", "-q", "-m", "dropped")
    dropped = _git(repo, "rev-parse", "HEAD")
    _git(repo, "reset", "-q", "--hard", "HEAD~1")
    _move_head_to(repo, dropped, "HEAD", "main~1")


def _after_a_merge_took_nothing_of_the_target(repo: Path) -> None:
    _git(repo, "merge", "-q", "-s", "ours", "-m", "merge main, keep the flow", "main")
    _advance_target(repo, **{OWN: "of main again\n", RESOLVED_TEST: "of main again\n"})
    sync_with_target(_sync_request(repo))


def _then_a_merge_driver_kept_it(repo: Path) -> None:
    sync_with_target(_sync_request(repo))
    _advance_target(repo, **{RESOLVED_TEST: "of main again\n"})
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "attributes").write_text(f"{RESOLVED_TEST} merge=keep\n")
    _git(repo, "config", "merge.keep.driver", "true")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge main", "main")
    assert (repo / RESOLVED_TEST).read_text() == "resolved\n"


OLD_NAME = "tests/before/test_app.py"
OLD_LINES = [f"line {number}\n" for number in range(20)]


def _start_from_the_old_name(repo: Path) -> None:
    _git(repo, "checkout", "-q", "main")
    _git(repo, "rm", "-q", "--", RESOLVED_TEST)
    _commit(repo, OLD_NAME, "".join(OLD_LINES))
    _commit(repo, "tests/before/helpers.py", "helpers\n")
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "checkout", "-q", EXECUTION_BRANCH)
    _git(repo, "merge", "-q", "--no-ff", "-X", "ours", "-m", "merge main", "main")


def _rename_on_the_target(repo: Path, old: str, new: str) -> None:
    _git(repo, "checkout", "-q", "main")
    (repo / new).parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "mv", old, new)
    _git(repo, "commit", "-q", "-m", "rename on main")
    _git(repo, "checkout", "-q", EXECUTION_BRANCH)


def _after_a_flow_commit_changed_it_under_its_old_name(repo: Path) -> None:
    _start_from_the_old_name(repo)
    _commit(repo, OLD_NAME, "".join([*OLD_LINES, "of the flow\n"]))
    _rename_on_the_target(repo, OLD_NAME, RESOLVED_TEST)
    _advance_target(repo, **{OWN: "of main again\n"})
    sync_with_target(_sync_request(repo))


def _after_both_changed_the_same_line_of_a_short_renamed_file(repo: Path) -> None:
    _start_from_the_old_name(repo)
    _advance_target(repo, **{OLD_NAME: "".join(OLD_LINES[:4])})
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge main", "main")
    _commit(repo, OLD_NAME, "".join(["of the flow\n", *OLD_LINES[1:4]]))
    _rename_on_the_target(repo, OLD_NAME, RESOLVED_TEST)
    _advance_target(repo, **{RESOLVED_TEST: "".join(["of main\n", *OLD_LINES[1:4]])})
    result = sync_with_target(_sync_request(repo))
    assert result.conflicted_paths == (RESOLVED_TEST,)


def _after_an_earlier_merge_renamed_what_the_flow_changed(repo: Path) -> None:
    _start_from_the_old_name(repo)
    _commit(repo, OLD_NAME, "".join([*OLD_LINES, "of the flow\n"]))
    _rename_on_the_target(repo, OLD_NAME, RESOLVED_TEST)
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge main", "main")
    _advance_target(repo, **{OWN: "of main again\n", RESOLVED_TEST: "".join([*OLD_LINES, "of main\n"])})
    sync_with_target(_sync_request(repo))


def _after_the_target_renamed_the_directory_of_an_added_file(repo: Path) -> None:
    _start_from_the_old_name(repo)
    _rename_on_the_target(repo, OLD_NAME, "tests/other.py")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge main", "main")
    _commit(repo, OLD_NAME, "added by the flow\n")
    _rename_on_the_target(repo, "tests/before/helpers.py", "tests/helpers.py")
    _advance_target(repo, **{OWN: "of main again\n"})
    sync_with_target(_sync_request(repo))


NAMED_EDITS = {
    "the merge has no record": _without_the_record,
    "a flow commit changed it as well": _after_a_flow_commit_changed_the_file,
    "a shallow file hides the flow commit that changed it": _after_a_flow_commit_a_shallow_file_hides,
    "a later commit changed it again": _then_the_file_changed_again,
    "a later commit changed it and another took that back": _then_changed_and_taken_back,
    "a later merge without a record changed it": _then_changed_by_a_merge_without_a_record,
    "a later merge took the older version of the target": _then_a_merge_dropped_it_again,
    "an earlier merge took nothing of the target": _after_a_merge_took_nothing_of_the_target,
    "a merge driver of the repository kept it in a later merge": _then_a_merge_driver_kept_it,
    "a flow commit changed it under its old name": _after_a_flow_commit_changed_it_under_its_old_name,
    "both changed one line of a short renamed file": _after_both_changed_the_same_line_of_a_short_renamed_file,
    "an earlier merge renamed what a flow commit changed": _after_an_earlier_merge_renamed_what_the_flow_changed,
    "the target renamed the directory a flow commit added it to": (
        _after_the_target_renamed_the_directory_of_an_added_file
    ),
}


@pytest.mark.parametrize("edit", NAMED_EDITS.values(), ids=NAMED_EDITS.keys())
def test_an_edit_that_is_not_only_of_a_recorded_merge_is_named(repo: Path, edit: Callable[[Path], None]) -> None:
    _advance_target(repo, **CONFLICTING)

    edit(repo)

    assert _named_files(repo) == (False, (RESOLVED_TEST,))


def test_a_recorded_edit_stays_left_out_after_the_target_renamed_the_file(repo: Path) -> None:
    _advance_target(repo, **{OWN: "of main\n", RESOLVED_TEST: "".join(OLD_LINES)})
    sync_with_target(replace(_sync_request(repo), code_resolver=_resolver_of_the_first_line))
    renamed = "tests/test_renamed.py"
    _rename_on_the_target(repo, RESOLVED_TEST, renamed)
    _advance_target(repo, **{renamed: "".join(["of main again\n", *OLD_LINES[1:]])})

    def keep_the_first_line(worktree: str, code_paths: list[str], _probe: TargetProbe) -> CodeResolution:
        assert code_paths == [renamed]
        _git(Path(worktree), "checkout", "--ours", "--", renamed)
        _git(Path(worktree), "add", "--", renamed)
        return CodeResolution(resolved=True, tier="fake", attempts=1, test_result="passed")

    again = sync_with_target(replace(_sync_request(repo), code_resolver=keep_the_first_line))

    assert again.status == "merged"
    assert (repo / renamed).read_text() == "".join(["resolved\n", *OLD_LINES[1:]])
    assert _named_files(repo) == (True, ())


def test_a_recorded_edit_stays_left_out_after_a_clean_merge_of_its_new_name(repo: Path) -> None:
    _advance_target(repo, **{OWN: "of main\n", RESOLVED_TEST: "".join(OLD_LINES)})
    sync_with_target(replace(_sync_request(repo), code_resolver=_resolver_of_the_first_line))
    renamed = "tests/test_renamed.py"
    _rename_on_the_target(repo, RESOLVED_TEST, renamed)
    _advance_target(repo)

    clean = sync_with_target(_sync_request(repo))

    assert (clean.status, clean.conflicted_paths) == ("merged", ())
    assert (repo / renamed).read_text() == "".join(["resolved\n", *OLD_LINES[1:]])
    assert _named_files(repo) == (True, ())


UNION = f"{RESOLVED_TEST} merge=union\n"


def test_a_recorded_edit_stays_left_out_after_the_target_merges_the_file_as_a_union(repo: Path) -> None:
    _advance_target(repo, **CONFLICTING, **{".gitattributes": UNION})
    sync_with_target(_sync_request(repo))
    _advance_target(repo, **{RESOLVED_TEST: "of main again\n"})

    joined = sync_with_target(_sync_request(repo))

    assert (joined.status, joined.conflicted_paths) == ("merged", ())
    assert (repo / RESOLVED_TEST).read_text() == "resolved\nof main again\n"
    assert _named_files(repo) == (True, ())


def test_a_union_that_only_attributes_of_the_flow_allow_is_named(repo: Path) -> None:
    _advance_target(repo, **CONFLICTING)
    sync_with_target(_sync_request(repo))
    _advance_target(repo, **{RESOLVED_TEST: "of main again\n"})
    _git(repo, "checkout", "-q", "-b", "side", "main")
    _commit(repo, ".gitattributes", UNION)
    _git(repo, "checkout", "-q", EXECUTION_BRANCH)
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "attributes").write_text(UNION)
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge the side", "side")

    readiness = stage5._check_stage5_readiness(_context(repo, scope=[OWN, ".gitattributes"]))

    assert (repo / RESOLVED_TEST).read_text() == "resolved\nof main again\n"
    assert (readiness.ready, readiness.out_of_scope_files) == (False, (RESOLVED_TEST,))


def test_a_commit_message_that_is_no_utf_8_does_not_end_the_check(repo: Path) -> None:
    _advance_target(repo, **CONFLICTING)
    sync_with_target(_sync_request(repo))
    message = repo.parent / "message"
    message.write_bytes("geändert\n".encode("latin-1"))
    _git(repo, "-c", "i18n.commitEncoding=ISO-8859-1", "commit", "-q", "--allow-empty", "-F", str(message))

    assert _named_files(repo) == (True, ())


_the_flow_creates_the_old_name = partial(_commit, path=OLD_NAME, text="a new file of the flow\n")


def _the_flow_edits_what_the_target_creates_at_the_old_name(repo: Path) -> None:
    _advance_target(repo, **{OLD_NAME: "a new file of main\n"})
    assert sync_with_target(_sync_request(repo)).status == "merged"
    _commit(repo, OLD_NAME, "a new file of main\nedited by the flow\n")


@pytest.mark.parametrize(
    "reuse",
    [_the_flow_creates_the_old_name, _the_flow_edits_what_the_target_creates_at_the_old_name],
    ids=["created by the flow", "created by the target and edited by the flow"],
)
def test_a_new_file_at_the_old_name_of_a_recorded_edit_does_not_stop_the_flow(
    repo: Path, reuse: Callable[[Path], None]
) -> None:
    _advance_target(repo, **CONFLICTING)
    _start_from_the_old_name(repo)
    _rename_on_the_target(repo, OLD_NAME, RESOLVED_TEST)
    _advance_target(repo, **{OWN: "of main again\n"})
    merge_commit = sync_with_target(_sync_request(repo)).head_after
    assert RESOLVED_TEST in (_merge_record(str(repo), merge_commit).read() or ())

    reuse(repo)

    readiness = stage5._check_stage5_readiness(_context(repo, scope=[OWN, OLD_NAME]))
    assert (readiness.ready, readiness.out_of_scope_files) == (True, ())


def _forge_an_unmerged_entry(repo: Path, path: str) -> None:
    blobs = [_git(repo, "rev-parse", f"HEAD:{TAKEN}"), _git(repo, "rev-parse", f"HEAD:{OWN}")]
    entries = "".join(f"100644 {blob} {stage}\t{path}\n" for stage, blob in enumerate(blobs, start=2))
    subprocess.run(["git", "update-index", "--index-info"], cwd=repo, input=entries, text=True, check=True)


def test_a_file_with_a_forged_unmerged_entry_in_an_adopted_merge_is_named(
    repo: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _advance_target(repo, **CONFLICTING)
    request = _sync_request(repo)
    _interrupted_merge(repo, "origin/main")
    _forge_an_unmerged_entry(repo, HIDDEN)

    adoption = adopt_merge_in_progress(request)

    assert adoption is not None and adoption.result is not None
    assert HIDDEN in {path for path, _conflict_class, _tier in adoption.result.resolutions}
    assert _merge_record(str(repo), adoption.result.head_after).read() == (OWN, RESOLVED_TEST)
    assert any(HIDDEN in line and "shows no conflict" in line for line in caplog.messages)
    assert _named_files(repo) == (False, (HIDDEN,))


def _resolver_of_the_first_line(worktree: str, code_paths: list[str], probe: TargetProbe) -> CodeResolution:
    of_the_target = (Path(worktree) / RESOLVED_TEST).read_text()
    resolution = _resolver(worktree, code_paths, probe)
    (Path(worktree) / RESOLVED_TEST).write_text(of_the_target.replace("line 0\n", "resolved\n"))
    _git(Path(worktree), "add", "--", RESOLVED_TEST)
    return resolution


def test_a_recorded_edit_stays_left_out_after_a_clean_merge_of_the_same_file(repo: Path) -> None:
    lines = [f"line {number}\n" for number in range(20)]
    _advance_target(repo, **{OWN: "of main\n", RESOLVED_TEST: "".join(lines)})
    resolved = sync_with_target(replace(_sync_request(repo), code_resolver=_resolver_of_the_first_line))
    _advance_target(repo, **{RESOLVED_TEST: "".join([*lines[:-1], "later\n"])})

    clean = sync_with_target(_sync_request(repo))

    assert (resolved.status, clean.status) == ("merged", "merged")
    assert _merge_record_file(repo, resolved.head_after).exists()
    assert not _merge_record_file(repo, clean.head_after).exists()
    assert (repo / RESOLVED_TEST).read_text() == "".join(["resolved\n", *lines[1:-1], "later\n"])
    assert _named_files(repo) == (True, ())


def test_the_left_out_files_are_logged(repo: Path) -> None:
    _advance_target(repo, **CONFLICTING)
    sync_with_target(_sync_request(repo))
    context, lines = _context(repo, scope=[OWN]), []
    context.log = lines.append

    assert stage5._check_stage5_readiness(context).ready
    (line,) = [line for line in lines if RESOLVED_TEST in line]
    assert "the host recorded" in line


def _only_record_file(repo: Path, kind: str) -> Path:
    (record_file,) = (repo.parent / "home" / ".holon" / "flow-trust" / kind).glob("*.json")
    return record_file


def _start_without_the_field(repo: Path) -> None:
    record_file = _only_record_file(repo, "flow-starts")
    fields = json.loads(record_file.read_text())
    del fields["splits_recorded"]
    record_file.write_text(json.dumps(fields))


def _no_start(repo: Path) -> None:
    record_file = _only_record_file(repo, "flow-starts")
    record_file.unlink()


@pytest.mark.parametrize("earlier", [_no_start, _start_without_the_field], ids=["no record", "record without field"])
def test_an_earlier_split_flow_with_merged_parts_keeps_the_old_rule(
    repo: Path, earlier: Callable[[Path], None]
) -> None:
    _publish_code_on_the_plan(repo, OF_A_PART)
    _git(repo, "push", "-q", "origin", f"main:refs/heads/{PART}")
    context = _context(repo, scope=[OWN])
    earlier(repo)

    files, _exec_ref, error = stage5._stage5_diff_files(context)
    readiness = stage5._check_stage5_readiness(context)

    assert (files, error) == ([OWN], None)
    assert (readiness.ready, readiness.out_of_scope_files) == (True, ())


@pytest.mark.parametrize("earlier", [_no_start, _start_without_the_field], ids=["no record", "record without field"])
def test_an_earlier_flow_without_its_plan_branch_is_compared_with_the_target_on_origin(
    repo: Path, earlier: Callable[[Path], None]
) -> None:
    _plain_commit(repo)
    _git(repo, "branch", "-D", PLAN_BRANCH)
    _git(repo, "update-ref", "-d", f"refs/remotes/origin/{PLAN_BRANCH}")
    _git(repo, "branch", "-f", "main", "HEAD")
    context = _context(repo, scope=[OWN])
    earlier(repo)

    readiness = stage5._check_stage5_readiness(context)

    assert (readiness.ready, readiness.out_of_scope_files) == (False, (HIDDEN,))


@pytest.mark.parametrize("earlier", [_no_start, _start_without_the_field], ids=["no record", "record without field"])
def test_the_old_rule_leaves_out_no_recorded_edit(repo: Path, earlier: Callable[[Path], None]) -> None:
    _advance_target(repo, **CONFLICTING)
    sync_with_target(_sync_request(repo))
    context = _context(repo, scope=[OWN])
    earlier(repo)

    assert stage5._check_stage5_readiness(context).out_of_scope_files == (RESOLVED_TEST,)


@pytest.mark.parametrize("kind", ["flow-starts", "flow-splits", "flow-merges"])
def test_an_unreadable_record_stops_with_the_reason_and_without_a_path(repo: Path, kind: str) -> None:
    _split_record(str(repo), PLAN_BRANCH).write([PART])
    _advance_target(repo, **CONFLICTING)
    merge_commit = sync_with_target(_sync_request(repo)).head_after
    context = _context(repo, scope=[OWN])
    is_merge = kind == "flow-merges"
    record_file = _merge_record_file(repo, merge_commit) if is_merge else _only_record_file(repo, kind)
    record_file.write_text("{")

    readiness = stage5._check_stage5_readiness(context)

    detail = str(readiness.detail)
    assert (readiness.ready, readiness.out_of_scope_files) == (False, ())
    assert "cannot be read: it holds no valid JSON" in detail
    assert (merge_commit if kind == "flow-merges" else PLAN_BRANCH.removesuffix("/_")) in detail
    assert str(repo.parent) not in detail and "flow-trust" not in detail


def test_unpushed_plan_notes_and_ledger_commits_do_not_stop_an_unsplit_flow(repo: Path) -> None:
    _advance_target(repo)
    _git(repo, "checkout", "-q", PLAN_BRANCH)
    for path in (PLAN_FILE, NOTES, PENDING_ROWS):
        _commit(repo, path, "{}\n")
    _git(repo, "merge", "-q", "--no-ff", "-m", "sync: merge main", "main")
    _git(repo, "checkout", "-q", EXECUTION_BRANCH)
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge the plan", PLAN_BRANCH)

    assert _git(repo, "rev-parse", PLAN_BRANCH) != _git(repo, "ls-remote", "origin", PLAN_BRANCH).split()[0]
    assert _named_files(repo) == (True, ())


def test_a_recorded_split_parent_with_merged_parts_is_ready(repo: Path) -> None:
    _publish_code_on_the_plan(repo, OF_A_PART)
    _split_record(str(repo), PLAN_BRANCH).write([PART])

    assert _named_files(repo) == (True, ())


def _context_of_a_part(repo: Path) -> FlowContext:
    execution = PART.removesuffix("_") + "E-5-ANA-G4N/_"
    _git(repo, "checkout", "-q", "-B", PART, PLAN_BRANCH)
    _commit(repo, "src/planned_with_the_part.py", "planned\n")
    _git(repo, "push", "-q", "origin", PART)
    _git(repo, "checkout", "-q", "-b", execution)
    _commit(repo, HIDDEN, "hidden\n")
    intent = {"branch": PART, "parent_intent_id": "I-1-demo", "target_branch": PLAN_BRANCH, "scope": [OWN]}
    _write_flow_start_record(str(repo), _new_start_key(str(repo), intent), PLAN_BRANCH)
    return FlowContext(target_worktree=str(repo), plan_branch=PART, execution_branch=execution, intent_data=intent)


@pytest.mark.parametrize(
    ("listed", "named"),
    [(PART, (HIDDEN,)), (PART.replace("P-4", "P-6"), (HIDDEN, "src/planned_with_the_part.py"))],
    ids=["listed", "not listed"],
)
def test_only_a_part_its_parent_recorded_is_compared_with_its_own_plan_branch(
    repo: Path, listed: str, named: tuple[str, ...]
) -> None:
    context = _context_of_a_part(repo)
    _split_record(str(repo), PLAN_BRANCH).write([listed])

    readiness = stage5._check_stage5_readiness(context)

    assert (readiness.ready, readiness.out_of_scope_files) == (False, named)


def _of_its_branches_only(repo: Path, execution_branch: str) -> list[str]:
    context = FlowContext(target_worktree=str(repo), execution_branch=execution_branch)
    files, _head_ref, error = stage5._stage5_diff_files(context)
    assert error is None
    return files


@pytest.mark.parametrize(("recorded", "files"), [(True, [HIDDEN, OWN]), (False, [])], ids=["recorded", "earlier flow"])
def test_a_calibration_that_knows_only_its_branches_finds_the_record_of_the_flow_start(
    repo: Path, recorded: bool, files: list[str]
) -> None:
    _plain_commit(repo)
    _move_the_plan_to_the_head(repo)
    if recorded:
        _write_flow_start_record(
            str(repo),
            _new_start_key(str(repo), {"branch": "I-1-demo", "slug": "demo", "target_branch": "main"}),
            "main",
        )

    assert _of_its_branches_only(repo, EXECUTION_BRANCH) == files


def test_a_calibration_of_a_part_that_knows_only_its_branches_finds_its_record(repo: Path) -> None:
    execution_branch = str(_context_of_a_part(repo).execution_branch)
    _split_record(str(repo), PLAN_BRANCH).write([PART])
    _git(repo, "branch", "-f", PART, "HEAD")

    assert _of_its_branches_only(repo, execution_branch) == [HIDDEN]


def test_a_real_split_flow_compares_parent_and_parts_with_their_published_plan_branches(
    flow_repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, origin = flow_repos
    agents = NestedRoleAgents(tmp_path, origin, plans=[(9.0, SUB_INTENT_LIST), (2.0, "")])
    bases: dict[str, tuple[str | None, str]] = {}

    with decomposed_flow(origin, tmp_path) as reviews:

        def observed(context: FlowContext, *args: Any, **kwargs: Any) -> StageResult:
            plan, head = str(context.plan_branch), _git(host, "rev-parse", str(context.execution_branch))
            bases[plan] = (stage5._comparison_of(context, plan, head).plan_base, _git(origin, "rev-parse", plan))
            return reviews(context, *args, **kwargs)

        monkeypatch.setattr("sandbox_executor.flow.pipeline.run_review_stage", observed)
        PipelineEngine(_budget_context(host, agents, 5.0)).run()

    assert len(bases) == 3
    assert all(compared == published for compared, published in bases.values())


MISSING, UNREADABLE = "missing", "unreadable"


def _open_a_gap(repo: Path, monkeypatch: pytest.MonkeyPatch, branch: str, gap: str) -> None:
    if gap == MISSING:
        _git(repo.parent / "origin.git", "update-ref", "-d", f"refs/heads/{branch}")
    else:
        _fail_reads_matching(repo, monkeypatch, f"refs/heads/{branch}", REFUSED, 99)


GAPS = {
    "plan branch missing": ((PLAN_BRANCH, MISSING), (HIDDEN,)),
    "plan branch unreadable": ((PLAN_BRANCH, UNREADABLE), (HIDDEN,)),
    "target branch missing": (("main", MISSING), (HIDDEN, TAKEN)),
    "target branch unreadable": (("main", UNREADABLE), (HIDDEN, TAKEN)),
}


@pytest.mark.parametrize("split", [False, True], ids=["one flow", "split"])
@pytest.mark.parametrize(("gap", "named"), GAPS.values(), ids=GAPS.keys())
def test_one_gap_on_origin_does_not_bring_the_local_plan_branch_back(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    gap: tuple[str, str],
    named: tuple[str, ...],
    split: bool,
) -> None:
    _plain_commit(repo)
    _move_the_plan_to_the_head(repo)
    if split:
        _split_record(str(repo), PLAN_BRANCH).write([PART])
    _open_a_gap(repo, monkeypatch, *gap)

    assert _named_files(repo) == (False, named)


@pytest.mark.parametrize(
    "gaps",
    [
        (("main", MISSING), (PLAN_BRANCH, MISSING)),
        (("main", MISSING), (PLAN_BRANCH, UNREADABLE)),
        ((PLAN_BRANCH, MISSING), ("main", UNREADABLE)),
    ],
    ids=["both missing", "plan branch unreadable", "target branch unreadable"],
)
def test_an_origin_that_answers_without_any_base_stops_with_the_reason(
    repo: Path, monkeypatch: pytest.MonkeyPatch, gaps: tuple[tuple[str, str], ...]
) -> None:
    for gap in gaps:
        _open_a_gap(repo, monkeypatch, *gap)

    readiness = stage5._check_stage5_readiness(_context(repo, scope=[OWN]))

    assert (readiness.ready, readiness.out_of_scope_files) == (False, ())
    assert "origin gives neither a target branch nor a plan branch" in str(readiness.detail)


def test_an_origin_that_cannot_be_read_at_all_leaves_the_local_plan_branch_and_says_so(repo: Path) -> None:
    _plain_commit(repo)
    _git(repo, "remote", "set-url", "origin", str(repo.parent / "gone.git"))
    context, lines = _context(repo, scope=[OWN]), []
    context.log = lines.append

    readiness = stage5._check_stage5_readiness(context)

    assert (readiness.ready, readiness.out_of_scope_files) == (False, (HIDDEN, TAKEN))
    assert any("the local plan branch is the base" in line for line in lines)
