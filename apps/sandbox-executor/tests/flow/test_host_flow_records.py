from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.cli.commands._flow_amend import apply_intent_amendment
from sandbox_executor.flow import (
    FlowContext,
    FlowStage,
    PipelineEngine,
    StageResult,
    StageStatus,
    stage5,
    target_sync_merge,
)
from sandbox_executor.flow.checkpoint import load_checkpoint
from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.flow.child_progress import MERGED, PROGRESS_KEY
from sandbox_executor.flow.host_flow_records import (
    _HostRecord,
    _HostRecordError,
    _merge_content_record,
    _merge_record,
    _split_record,
    _stored_parents,
)
from sandbox_executor.flow.resolved_merge_record import _record_resolved_merge
from sandbox_executor.flow.stages.decomposition import PlanDecomposition
from sandbox_executor.flow.target_probe import TargetProbe
from sandbox_executor.flow.target_sync import sync_with_target
from sandbox_executor.flow.target_sync_result import CodeResolution, SyncRequest, SyncResult
from sandbox_executor.flow.target_sync_resume import adopt_merge_in_progress
from sandbox_executor.merge_commit_guard import MergeRecord

from tests.flow.decomposition_fakes import NestedRoleAgents, decomposed_flow
from tests.flow.helpers import SUB_INTENT_LIST, _budget_context, _git
from tests.flow.test_stage5_host_records import (
    CONFLICTING,
    HIDDEN,
    RESOLVED_TEST,
    _advance_target,
    _forge_an_unmerged_entry,
    _merge_record_file,
    _move_head_to,
    _named_files,
    _no_start,
    _plain_commit,
    _sync_request,
)
from tests.flow.test_stage5_target_content import EXECUTION_BRANCH, OWN, PART, PLAN_BRANCH, TAKEN, _commit, _context
from tests.flow.test_stage5_target_content import repo as repo
from tests.flow.test_target_sync import (
    BASE_FILES,
    BASE_ROW,
    CODE_CONFLICT,
    LEDGER,
    TARGET_MOVE,
    RecordingResolver,
    _request,
)
from tests.flow.test_target_sync_resume import _interrupted_merge
from tests.flow_repo_templates import FlowCommit, flow_history_copy
from tests.ledger_conflict_repos import FLOW_BRANCH

PLAN = "I-100-recorded/P-200-A-B"
PARTS = (f"{PLAN}--301-first/_", f"{PLAN}--302-second/_")
MERGE = " ".join(("c" * 40, "d" * 40, "e" * 40))
RESOLVED = ("src/app.py", "tests/test_app.py")
SPLIT_KIND, MERGE_KIND = "split", "merge"
LISTED = {SPLIT_KIND: PARTS, MERGE_KIND: RESOLVED}
SUBJECT_FIELDS = {SPLIT_KIND: "plan_branch", MERGE_KIND: "tree_and_parents"}
SPLIT_PLANS = [(9.0, SUB_INTENT_LIST), (2.0, "")]
ROLES_BEFORE_THE_PARTS = ["intent-creator", "planner", "executor"]
SPLIT_SLUG = "budget-test"
AMENDED_GOAL = "Change the application and its manual"
SUBDIRS = {SPLIT_KIND: "flow-splits", MERGE_KIND: "flow-merges"}


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    monkeypatch.setenv("HOME", str(home_dir))
    return home_dir


@pytest.fixture
def worktree(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    return repo


def _record(kind: str, worktree: Path) -> _HostRecord:
    if kind == SPLIT_KIND:
        return _split_record(str(worktree), f"{PLAN}/_")
    tree, *parents = MERGE.split()
    return _merge_content_record(str(worktree), tree, parents)


def _record_dir(home: Path, kind: str) -> Path:
    return home / ".holon" / "flow-trust" / SUBDIRS[kind]


def _written_file(kind: str, home: Path, worktree: Path) -> Path:
    _record(kind, worktree).write(LISTED[kind])
    (record_file,) = _record_dir(home, kind).iterdir()
    return record_file


def _refusal(attempt: Callable[[], object], kind: str, home: Path) -> str:
    with pytest.raises(_HostRecordError) as raised:
        attempt()
    message = str(raised.value)
    assert (PLAN if kind == SPLIT_KIND else MERGE) in message
    assert "flow-trust" not in message
    assert str(home) not in message
    return message


@pytest.mark.parametrize("kind", LISTED)
def test_a_written_record_reads_back_owner_only_in_its_own_subdirectory(kind: str, home: Path, worktree: Path) -> None:
    record_file = _written_file(kind, home, worktree)
    data = json.loads(record_file.read_text())

    subject_field = SUBJECT_FIELDS[kind]
    listed_field = "intent_branches" if kind == SPLIT_KIND else "resolved_paths"
    assert set(data) == {"version", subject_field, listed_field, "recorded_at"}
    assert (data["version"], data[subject_field]) == (1, PLAN if kind == SPLIT_KIND else MERGE)
    assert tuple(data[listed_field]) == LISTED[kind]
    assert stat.S_IMODE(record_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(record_file.parent.stat().st_mode) == 0o700
    assert _record(kind, worktree).read() == LISTED[kind]


def test_a_split_is_found_by_the_bare_plan_branch_and_the_resolved_worktree(
    home: Path, worktree: Path, tmp_path: Path
) -> None:
    linked = tmp_path / "linked"
    linked.symlink_to(worktree)
    _split_record(str(worktree), f"{PLAN}/_").write(PARTS)

    assert _split_record(str(linked), PLAN).read() == PARTS
    assert _split_record(str(worktree), f"{PLAN}9/_").read() is None
    assert _split_record(str(tmp_path), PLAN).read() is None


def test_a_second_split_record_of_the_same_plan_branch_replaces_the_first(home: Path, worktree: Path) -> None:
    _written_file(SPLIT_KIND, home, worktree)
    _split_record(str(worktree), PLAN).write([f"{PLAN}--401-first/_"])

    assert len(list(_record_dir(home, SPLIT_KIND).iterdir())) == 1
    assert _split_record(str(worktree), PLAN).read() == (f"{PLAN}--401-first/_",)


@pytest.mark.parametrize("kind", LISTED)
def test_a_looser_record_directory_is_made_owner_only_by_the_next_write(kind: str, home: Path, worktree: Path) -> None:
    record_file = _written_file(kind, home, worktree)
    record_file.parent.chmod(0o755)
    _record(kind, worktree).write(LISTED[kind])

    assert stat.S_IMODE(record_file.parent.stat().st_mode) == 0o700


@pytest.mark.parametrize("kind", LISTED)
def test_only_a_record_that_does_not_exist_reads_as_none(kind: str, home: Path, worktree: Path) -> None:
    assert _record(kind, worktree).read() is None
    assert not (home / ".holon").exists()


def _changed(**fields: object) -> Callable[[Path], object]:
    def change(record_file: Path) -> None:
        data = json.loads(record_file.read_text())
        subject = "plan_branch" if "plan_branch" in data else "tree_and_parents"
        listed = "intent_branches" if "intent_branches" in data else "resolved_paths"
        names = {"subject": subject, "listed": listed}
        record_file.write_text(json.dumps({**data, **{names.get(key, key): value for key, value in fields.items()}}))

    return change


def _replaced_by_a_dangling_link(record_file: Path) -> None:
    record_file.unlink()
    record_file.symlink_to(record_file.with_name("gone"))


def _replaced_by_a_directory(record_file: Path) -> None:
    record_file.unlink()
    record_file.mkdir(mode=0o700)


UNREADABLE_RECORDS: dict[str, tuple[Callable[[Path], object], str]] = {
    "invalid json": (lambda file: file.write_text("{not json"), "no valid JSON"),
    "no text encoding": (lambda file: file.write_bytes(b"\xff\xfe"), "no valid JSON"),
    "list instead of object": (lambda file: file.write_text("[]"), "no JSON object"),
    "wrong version": (_changed(version=2), "version"),
    "true as version": (_changed(version=True), "version"),
    "another subject": (_changed(subject="another"), "is another one"),
    "number as subject": (_changed(subject=7), "is another one"),
    "text instead of a list": (_changed(listed="src/app.py"), "no list of non-empty texts"),
    "number in the list": (_changed(listed=["src/app.py", 7]), "no list of non-empty texts"),
    "empty text in the list": (_changed(listed=[""]), "no list of non-empty texts"),
    "group-readable file": (lambda file: file.chmod(0o640), "permission bits"),
    "world-readable file": (lambda file: file.chmod(0o604), "permission bits"),
    "group-readable directory": (lambda file: file.parent.chmod(0o750), "permission bits"),
    "dangling link": (_replaced_by_a_dangling_link, "no regular file"),
    "directory": (_replaced_by_a_directory, "no regular file"),
}


@pytest.mark.parametrize("kind", LISTED)
@pytest.mark.parametrize(("damage", "cause"), UNREADABLE_RECORDS.values(), ids=UNREADABLE_RECORDS.keys())
def test_a_record_that_exists_but_cannot_be_read_raises_with_the_cause_and_no_path(
    damage: Callable[[Path], object], cause: str, kind: str, home: Path, worktree: Path
) -> None:
    damage(_written_file(kind, home, worktree))

    message = _refusal(_record(kind, worktree).read, kind, home)

    assert "cannot be read" in message
    assert cause in message


@pytest.mark.parametrize("kind", LISTED)
def test_a_file_in_place_of_the_record_directory_refuses_both_directions(kind: str, home: Path, worktree: Path) -> None:
    record_dir = _record_dir(home, kind)
    record_dir.parent.mkdir(parents=True, mode=0o700)
    record_dir.write_text("not a directory")
    record = _record(kind, worktree)

    assert "cannot be read: Not a directory" in _refusal(record.read, kind, home)
    assert "cannot be written: " in _refusal(lambda: record.write(LISTED[kind]), kind, home)


@pytest.mark.parametrize("kind", LISTED)
def test_a_home_inside_the_worktree_refuses_both_directions(
    kind: str, home: Path, worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record, inside = _record(kind, worktree), worktree / "home"
    record_file = _written_file(kind, home, worktree)
    monkeypatch.setenv("HOME", str(inside))

    assert "not outside every mounted path" in _refusal(lambda: record.write(LISTED[kind]), kind, inside)
    assert not inside.exists()
    planted = _record_dir(inside, kind) / record_file.name
    planted.parent.mkdir(parents=True, mode=0o700)
    os.replace(record_file, planted)
    assert "not outside every mounted path" in _refusal(record.read, kind, inside)


def _stored_splits() -> dict[str, dict[str, Any]]:
    record_dir = Path.home() / ".holon" / "flow-trust" / SUBDIRS[SPLIT_KIND]
    return {str(path): json.loads(path.read_text()) for path in record_dir.glob("*.json")}


class _ObservedRoleAgents(NestedRoleAgents):
    def __call__(self, role: str, runner: str, model: str, positional_args: list[str], **kwargs: Any) -> int:
        self.splits_at_start = [*getattr(self, "splits_at_start", []), list(_stored_splits().values())]
        return super().__call__(role, runner, model, positional_args, **kwargs)


def _resumed(checkpoint: str, agents: NestedRoleAgents) -> dict[str, StageResult]:
    saved = load_checkpoint(checkpoint)
    saved.context.dispatcher = agents
    return PipelineEngine(saved.context, from_stage=saved.current_stage, checkpoint_path=checkpoint).run()


def _amend_the_stopped_part(checkpoint: str, tmp_path: Path) -> None:
    context = load_checkpoint(checkpoint).context
    intent_file = tmp_path / "amended-intent.json"
    intent_file.write_text(json.dumps({**context.intent_data, "goal": AMENDED_GOAL}))
    args = argparse.Namespace(intent_file=str(intent_file), amend_intent=True, dry_run=False, from_stage="execute")
    apply_intent_amendment(args, context, checkpoint)
    amended = load_checkpoint(checkpoint).context.stage_results[FlowStage.EXECUTE.value].payload
    assert AMENDED_GOAL in json.dumps(amended)


def test_the_first_part_starts_only_after_the_host_recorded_every_part(
    flow_repos: tuple[Path, Path], tmp_path: Path
) -> None:
    host, origin = flow_repos
    agents = _ObservedRoleAgents(tmp_path, origin, plans=SPLIT_PLANS)
    context = _budget_context(host, agents, 5.0)

    with decomposed_flow(origin, tmp_path):
        results = PipelineEngine(context).run()

    parts = [part["intent_branch"] for part in results["execute"].payload[PROGRESS_KEY]]
    assert [call["role"] for call in agents.calls[:4]] == [*ROLES_BEFORE_THE_PARTS, "intent-creator"]
    assert agents.splits_at_start[:3] == [[], [], []]
    (recorded,) = agents.splits_at_start[3]
    assert len(parts) == 2
    assert recorded["intent_branches"] == parts
    assert f"{recorded['plan_branch']}/_" == context.plan_branch
    assert list(_stored_splits().values()) == [recorded]


def test_a_refused_split_record_stops_stage_3_before_a_part_and_a_resume_writes_it(
    flow_repos: tuple[Path, Path], tmp_path: Path
) -> None:
    host, origin = flow_repos
    agents = _ObservedRoleAgents(tmp_path, origin, plans=SPLIT_PLANS)
    context = _budget_context(host, agents, 5.0)
    blocked = Path.home() / ".holon" / "flow-trust" / SUBDIRS[SPLIT_KIND]
    blocked.parent.mkdir(parents=True, mode=0o700)
    blocked.write_text("not a directory")
    checkpoint = get_default_checkpoint_path(str(host), SPLIT_SLUG)

    with decomposed_flow(origin, tmp_path):
        stopped = PipelineEngine(context).run()["execute"]
        still_stopped = _resumed(checkpoint, agents)["execute"]
        assert [call["role"] for call in agents.calls] == ROLES_BEFORE_THE_PARTS
        blocked.unlink()
        finished = _resumed(checkpoint, agents)["execute"]

    for refused in (stopped, still_stopped):
        assert refused.status == StageStatus.FAILED
        assert str(context.plan_branch).removesuffix("/_") in str(refused.error)
        assert "cannot be written: File exists" in str(refused.error)
        assert "flow-trust" not in str(refused.error)
        assert PROGRESS_KEY not in refused.payload
    assert finished.status == StageStatus.SUCCESS
    (recorded,) = agents.splits_at_start[3]
    assert recorded["intent_branches"] == [part["intent_branch"] for part in finished.payload[PROGRESS_KEY]]


@pytest.mark.parametrize("amended", [False, True], ids=["unchanged", "amended"])
def test_a_resume_after_the_first_part_leaves_the_split_record_unchanged(
    amended: bool, flow_repos: tuple[Path, Path], tmp_path: Path
) -> None:
    host, origin = flow_repos
    agents = NestedRoleAgents(tmp_path, origin, plans=SPLIT_PLANS)
    checkpoint = get_default_checkpoint_path(str(host), SPLIT_SLUG)

    with decomposed_flow(origin, tmp_path, fail_once_for="add-the-cli-flag"):
        stopped = PipelineEngine(_budget_context(host, agents, 5.0)).run()["execute"]
        before = _stored_splits()
        if amended:
            _amend_the_stopped_part(checkpoint, tmp_path)
        finished = _resumed(checkpoint, agents)["execute"]

    assert stopped.status == StageStatus.FAILED
    assert [part["status"] == MERGED for part in stopped.payload[PROGRESS_KEY]] == [True, False]
    assert finished.status == StageStatus.SUCCESS
    assert _stored_splits() == before
    (recorded,) = before.values()
    assert recorded["intent_branches"] == [part["intent_branch"] for part in finished.payload[PROGRESS_KEY]]


def test_a_dry_run_records_no_split(home: Path, worktree: Path) -> None:
    context = FlowContext(target_worktree=str(worktree), dry_run=True)
    payload = {PROGRESS_KEY: [{"intent_branch": PARTS[0]}]}

    assert PlanDecomposition(context, [], PLAN).split_record_error(payload) is None
    assert (payload[PROGRESS_KEY], (home / ".holon").exists()) == ([{"intent_branch": PARTS[0]}], False)


RESOLVER = RecordingResolver(resolve=True, test_run={"test_edits": ("tests/test_app.py",)})


@pytest.fixture
def conflicted(home: Path, tmp_path_factory: pytest.TempPathFactory, tmp_path: Path) -> SyncRequest:
    work = flow_history_copy(tmp_path_factory, tmp_path, BASE_FILES, CODE_CONFLICT).work
    return _request(work, resolver=RESOLVER)


def _adopted(request: SyncRequest) -> SyncResult:
    _interrupted_merge(Path(request.worktree), "origin/main")
    adoption = adopt_merge_in_progress(request)
    assert adoption is not None
    assert (adoption.action, adoption.result is None) == ("completed", False)
    return adoption.result


def _refused_push(*_args: object, **_kwargs: object) -> None:
    raise TimeoutError("push rejected: timed out")


SYNCS = {"synced": sync_with_target, "adopted": _adopted}


@pytest.mark.parametrize("push_fails", [False, True], ids=["pushed", "push failed"])
@pytest.mark.parametrize("sync", SYNCS.values(), ids=SYNCS.keys())
def test_a_merge_with_resolved_files_is_recorded_whether_or_not_its_push_succeeds(
    sync: Callable[[SyncRequest], SyncResult],
    push_fails: bool,
    conflicted: SyncRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if push_fails:
        monkeypatch.setattr(target_sync_merge, "push_commit", _refused_push)

    result = sync(conflicted)

    assert result.status == ("blocked" if push_fails else "merged")
    assert _git(Path(conflicted.worktree), "rev-parse", "HEAD") == result.head_after
    assert _git(Path(conflicted.worktree), "rev-parse", "HEAD^2") == result.target_sha
    assert _merge_record(conflicted.worktree, result.head_after).read() == ("src/app.py", "tests/test_app.py")


def test_a_ledger_file_the_host_merged_is_recorded_too(
    home: Path, tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    rows = {
        branch: json.dumps({"execution_id": f"E-{branch[:4]}", "created_at": "2026-11-02T00:00:00Z"})
        for branch in ("main", FLOW_BRANCH)
    }
    commits = [FlowCommit(branch, {LEDGER: f"{BASE_ROW}{row}\n"}, "row") for branch, row in rows.items()]
    work = flow_history_copy(tmp_path_factory, tmp_path, BASE_FILES, commits).work

    result = sync_with_target(_request(work))

    assert result.status == "merged"
    assert _merge_record(str(work), result.head_after).read() == (LEDGER,)


APP_LINES = [f"line {number}\n" for number in range(20)]
APP_OF_THE_FLOW = "".join([*APP_LINES[:-1], "of the flow\n"])


@pytest.mark.parametrize(
    ("at_the_base", "of_the_target"),
    [
        (
            {".gitattributes": "src/app.py -merge\n"},
            {"src/app.py": "".join(["of main\n", *APP_LINES[1:]])},
        ),
        (
            {},
            {".gitattributes": "src/app.py merge=union\n", "src/app.py": "".join([*APP_LINES[:-1], "of main\n"])},
        ),
    ],
    ids=["marked as not mergeable", "newly marked as a union"],
)
def test_a_conflict_is_recorded_whatever_attributes_the_target_gives_the_file(
    at_the_base: dict[str, str],
    of_the_target: dict[str, str],
    home: Path,
    tmp_path_factory: pytest.TempPathFactory,
    tmp_path: Path,
) -> None:
    base = {**BASE_FILES, "src/app.py": "".join(APP_LINES), **at_the_base}
    commits = [
        FlowCommit("main", of_the_target, "target"),
        FlowCommit(FLOW_BRANCH, {"src/app.py": APP_OF_THE_FLOW}, "flow"),
    ]
    work = flow_history_copy(tmp_path_factory, tmp_path, base, commits).work

    result = sync_with_target(_request(work, resolver=RecordingResolver(resolve=True)))

    assert (result.status, result.conflicted_paths) == ("merged", ("src/app.py",))
    assert _merge_record(str(work), result.head_after).read() == ("src/app.py",)


def _fail_git_matching(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arguments: str) -> None:
    shim = tmp_path / "shim"
    shim.mkdir()
    (shim / "git").write_text(
        f"""#!/bin/sh
case "$*" in {arguments}) exit 128;; esac
exec "{shutil.which("git")}" "$@"
"""
    )
    (shim / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim}{os.pathsep}{os.environ['PATH']}")


@pytest.mark.parametrize("sync", SYNCS.values(), ids=SYNCS.keys())
def test_a_git_without_the_attribute_source_option_still_records_the_resolved_files(
    sync: Callable[[SyncRequest], SyncResult],
    conflicted: SyncRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fail_git_matching(tmp_path, monkeypatch, "*--attr-source=*")

    result = sync(conflicted)

    assert _merge_record(conflicted.worktree, result.head_after).read() == ("src/app.py", "tests/test_app.py")


@pytest.mark.parametrize(
    ("sync", "failing"),
    [
        (sync_with_target, "*merge-tree*--no-messages*"),
        (_adopted, "*merge-tree*--no-messages*"),
        (_adopted, "*worktree*add*"),
    ],
    ids=["synced", "adopted", "adopted without attributes"],
)
def test_a_failed_automatic_merge_is_logged_as_such_and_not_as_a_missing_conflict(
    sync: Callable[[SyncRequest], SyncResult],
    failing: str,
    conflicted: SyncRequest,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _fail_git_matching(Path(conflicted.worktree).parent, monkeypatch, failing)

    result = sync(conflicted)

    assert _merge_record(conflicted.worktree, result.head_after).read() == ("tests/test_app.py",)
    (logged,) = [record.getMessage() for record in caplog.records if record.name.endswith("resolved_merge_record")]
    assert "src/app.py" in logged and f"{result.target_sha} into {result.head_before}" in logged
    assert "gave no result" in logged and "shows no conflict" not in logged


def test_a_sync_without_a_resolved_merge_leaves_no_record(
    home: Path, tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    clean = flow_history_copy(tmp_path_factory, tmp_path / "clean", BASE_FILES, [TARGET_MOVE]).work
    blocked = flow_history_copy(tmp_path_factory, tmp_path / "blocked", BASE_FILES, CODE_CONFLICT).work
    unresolved = RecordingResolver(test_run={"test_edits": ("tests/test_app.py",)})

    merged = sync_with_target(_request(clean, resolver=RESOLVER))
    stopped = sync_with_target(_request(blocked, resolver=unresolved))

    assert merged.status == "merged"
    assert (stopped.status, stopped.resolver_test_edits) == ("blocked", ("tests/test_app.py",))
    assert _git(blocked, "rev-parse", "HEAD") == stopped.head_after != stopped.head_before
    assert not (home / ".holon" / "flow-trust" / SUBDIRS[MERGE_KIND]).exists()


@pytest.mark.parametrize("sync", SYNCS.values(), ids=SYNCS.keys())
def test_a_refused_merge_record_keeps_the_merge_and_logs_the_merged_commit_and_the_cause(
    sync: Callable[[SyncRequest], SyncResult], conflicted: SyncRequest, home: Path, caplog: pytest.LogCaptureFixture
) -> None:
    blocked = _record_dir(home, MERGE_KIND)
    blocked.parent.mkdir(parents=True, mode=0o700)
    blocked.write_text("not a directory")

    with caplog.at_level("WARNING", logger="sandbox_executor.flow.resolved_merge_record"):
        result = sync(conflicted)

    assert (result.status, result.error) == ("merged", "")
    assert _git(Path(conflicted.worktree), "rev-parse", "HEAD") == result.head_after
    messages = [record.getMessage() for record in caplog.records if record.name.endswith("resolved_merge_record")]
    assert all(f"{result.target_sha} into {result.head_before}" in message for message in messages)
    assert "cannot be written: File exists" in messages[-1]
    assert not [message for message in messages if "flow-trust" in message or str(home) in message]


def _start_in_a_shallow_clone(repo: Path, depth: int = 1) -> Path:
    clone = repo.parent / "shallow"
    _git(repo.parent, "clone", "-q", "--depth", str(depth), f"file://{repo.parent / 'origin.git'}", str(clone))
    _git(clone, "checkout", "-q", "-b", PLAN_BRANCH)
    _git(clone, "push", "-q", "--force", "origin", PLAN_BRANCH)
    _git(clone, "checkout", "-q", "-b", EXECUTION_BRANCH)
    _commit(clone, OWN, "own\n")
    return clone


def _parents_in_the_clone(clone: Path, commit: str) -> dict[str, bool]:
    stored = _git(clone, "cat-file", "commit", commit).split("\n\n")[0]
    parents = [line[7:] for line in stored.splitlines() if line.startswith("parent ")]
    present = _git(clone, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)").split()
    return {parent: parent in present for parent in parents}


SHALLOW_FLOWS = ["earlier flow", "one flow", "split"]


def _readiness_in_a_clone(clone: Path, flow: str) -> tuple[bool, tuple[str, ...]]:
    context = _context(clone, scope=[OWN])
    if flow == "earlier flow":
        _no_start(clone)
    if flow == "split":
        _split_record(str(clone), PLAN_BRANCH).write([PART])
    readiness = stage5._check_stage5_readiness(context)
    return readiness.ready, readiness.out_of_scope_files


@pytest.mark.parametrize("hidden", [False, True], ids=["healthy", "with a file outside the touch set"])
@pytest.mark.parametrize("flow", SHALLOW_FLOWS)
def test_a_flow_in_a_shallow_clone_is_compared_like_any_other(repo: Path, flow: str, hidden: bool) -> None:
    clone = _start_in_a_shallow_clone(repo)
    assert list(_parents_in_the_clone(clone, "main").values()) == [False]
    if hidden:
        _plain_commit(clone)

    assert _readiness_in_a_clone(clone, flow) == (not hidden, (HIDDEN,) if hidden else ())


@pytest.mark.parametrize("flow", SHALLOW_FLOWS)
def test_a_shallow_clone_that_holds_one_parent_of_its_oldest_merge_is_compared(repo: Path, flow: str) -> None:
    _git(repo, "checkout", "-q", "main")
    shared = _git(repo, "rev-parse", "HEAD")
    _move_head_to(repo, "HEAD", shared, "main~1")
    oldest_merge = _git(repo, "rev-parse", "HEAD")
    _move_head_to(repo, "HEAD", oldest_merge, shared)
    _git(repo, "push", "-q", "origin", "main")
    clone = _start_in_a_shallow_clone(repo, depth=2)
    assert list(_parents_in_the_clone(clone, oldest_merge).values()) == [True, False]
    assert _stored_parents(str(clone), oldest_merge) == [shared]

    assert _readiness_in_a_clone(clone, flow) == (True, ())


def test_a_recorded_merge_in_a_shallow_clone_leaves_its_resolved_files_out(repo: Path) -> None:
    clone = _start_in_a_shallow_clone(repo)
    _advance_target(repo, **CONFLICTING)

    result = sync_with_target(_sync_request(clone))

    assert result.status == "merged"
    assert _merge_record(str(clone), result.head_after).read() == (OWN, RESOLVED_TEST)
    assert _named_files(clone) == (True, ())


def test_a_damaged_parent_does_not_let_a_shallow_file_hide_the_other_one(repo: Path) -> None:
    present = _git(repo, "rev-parse", "HEAD")
    damaged = _git(repo, "commit-tree", "HEAD^{tree}", "-m", "damaged")
    _move_head_to(repo, "HEAD", present, damaged)
    head = _git(repo, "rev-parse", "HEAD")
    stored_object = repo / ".git" / "objects" / damaged[:2] / damaged[2:]
    stored_object.chmod(0o644)
    stored_object.write_bytes(b"damaged")
    (repo / ".git" / "shallow").write_text(f"{head}\n")

    assert _stored_parents(str(repo), head) == [present, damaged]


def _cut_off(repo: Path, absent: str, *children: str) -> None:
    (repo / ".git" / "objects" / absent[:2] / absent[2:]).unlink()
    (repo / ".git" / "shallow").write_text("".join(f"{child}\n" for child in children))


def _recorded_merge_after_a_flow_commit(repo: Path) -> tuple[str, str]:
    _advance_target(repo, **CONFLICTING)
    _commit(repo, RESOLVED_TEST, "of the flow\n")
    absent = _git(repo, "rev-parse", "HEAD")
    merge_commit = sync_with_target(_sync_request(repo)).head_after
    assert RESOLVED_TEST in (_merge_record(str(repo), merge_commit).read() or ())
    return absent, merge_commit


def _merge_of_an_older_target_after_a_flow_commit(repo: Path) -> tuple[str, str]:
    _move_head_to(repo, "main", "main")
    _commit(repo, OWN, "own\n")
    absent = _git(repo, "rev-parse", "HEAD")
    (repo / TAKEN).write_text("middle\n")
    _git(repo, "add", "--", TAKEN)
    _move_head_to(repo, _git(repo, "write-tree"), absent, "main~1")
    return absent, _git(repo, "rev-parse", "HEAD")


CUT_FLOWS = {
    "a recorded merge": (_recorded_merge_after_a_flow_commit, RESOLVED_TEST),
    "a merge of an older target": (_merge_of_an_older_target_after_a_flow_commit, TAKEN),
}


@pytest.mark.parametrize("published", [True, False], ids=["origin has the commit", "origin lacks the commit"])
@pytest.mark.parametrize("flow", ["one flow", "split"])
@pytest.mark.parametrize(("history", "named"), CUT_FLOWS.values(), ids=CUT_FLOWS.keys())
def test_a_flow_commit_cut_off_by_a_shallow_file_hides_no_change(
    repo: Path, history: Callable[[Path], tuple[str, str]], named: str, flow: str, published: bool
) -> None:
    absent, child = history(repo)
    _git(repo, "push", "-q", "--force", "origin", f"{child}:refs/heads/{EXECUTION_BRANCH}")
    if not published:
        _git(repo.parent / "origin.git", "update-ref", "-d", f"refs/heads/{EXECUTION_BRANCH}")
        (repo.parent / "origin.git" / "objects" / absent[:2] / absent[2:]).unlink()
    _cut_off(repo, absent, child)
    context = _context(repo, scope=[OWN])
    if flow == "split":
        _split_record(str(repo), PLAN_BRANCH).write([PART])

    readiness = stage5._check_stage5_readiness(context)

    assert (readiness.ready, readiness.out_of_scope_files) == (False, (named,) if published else ())
    if not published:
        assert absent in str(readiness.detail) and "cannot be fetched" in str(readiness.detail)


def _flow_that_merged_the_child(repo: Path) -> tuple[str, str, list[str]]:
    _git(repo, "checkout", "-q", "main")
    older = _git(repo, "rev-parse", "HEAD")
    _commit(repo, TAKEN, "middle\n")
    absent = _git(repo, "rev-parse", "HEAD")
    _move_head_to(repo, "HEAD", absent, "main~2")
    child = _git(repo, "rev-parse", "HEAD")
    _move_head_to(repo, "HEAD", older, child)
    _git(repo, "checkout", "-q", EXECUTION_BRANCH)
    _git(repo, "merge", "-q", "--no-ff", "--no-edit", child)
    return absent, child, [child, older]


def _flow_from_before_the_absent_commit(repo: Path) -> tuple[str, str, list[str]]:
    _git(repo, "checkout", "-q", "main")
    older = _git(repo, "rev-parse", "HEAD")
    _commit(repo, TAKEN, "newer\n")
    _git(repo, "branch", "-f", EXECUTION_BRANCH, "HEAD")
    _commit(repo, "src/absent.py", "absent\n")
    absent = _git(repo, "rev-parse", "HEAD")
    _commit(repo, "src/child.py", "child\n")
    child = _git(repo, "rev-parse", "HEAD")
    _move_head_to(repo, "HEAD", older, child)
    _git(repo, "checkout", "-q", EXECUTION_BRANCH)
    return absent, child, [older]


@pytest.mark.parametrize(
    "history",
    [_flow_that_merged_the_child, _flow_from_before_the_absent_commit],
    ids=["a second merge base", "only an older merge base"],
)
def test_a_target_commit_cut_off_by_a_shallow_file_makes_no_older_merge_base(
    repo: Path, history: Callable[[Path], tuple[str, str, list[str]]]
) -> None:
    absent, child, cut_bases = history(repo)
    _commit(repo, TAKEN, "new\n")
    _git(repo, "push", "-q", "origin", "main")
    _cut_off(repo, absent, child)
    assert sorted(_git(repo, "merge-base", "--all", "HEAD", "main").split()) == sorted(cut_bases)

    assert _named_files(repo) == (False, (TAKEN,))


def test_a_history_that_stays_cut_confirms_no_resolved_file(repo: Path, caplog: pytest.LogCaptureFixture) -> None:
    earlier_merge = _git(repo, "rev-parse", "HEAD")
    _advance_target(repo, **CONFLICTING)
    result = sync_with_target(_sync_request(repo))
    _merge_record_file(repo, result.head_after).unlink()
    absent = _git(repo, "rev-parse", "main~2")
    _cut_off(repo, absent, earlier_merge, _git(repo, "rev-parse", "main~1"))
    (repo.parent / "origin.git" / "objects" / absent[:2] / absent[2:]).unlink()

    _record_resolved_merge(str(repo), MergeRecord(EXECUTION_BRANCH, result.head_before, result.target_sha), result)

    assert _merge_record(str(repo), result.head_after).read() == (RESOLVED_TEST,)
    assert any(absent in line and "count as edits" in line for line in caplog.messages)


def test_an_unreadable_shallow_file_does_not_end_the_check(repo: Path) -> None:
    _plain_commit(repo)
    shallow = repo / ".git" / "shallow"
    shallow.write_text("")
    shallow.chmod(0)

    assert _named_files(repo) == (False, (HIDDEN,))


def test_a_shallow_file_longer_than_a_command_line_hides_no_parent(repo: Path) -> None:
    parent = _git(repo, "rev-parse", "HEAD")
    _plain_commit(repo)
    head = _git(repo, "rev-parse", "HEAD")
    (repo / ".git" / "shallow").write_text("".join(f"{number:040x}\n" for number in range(1, 60_000)))

    assert _stored_parents(str(repo), head) == [parent]


@pytest.mark.parametrize(
    "staged", [(OWN,), (RESOLVED_TEST,), (OWN, RESOLVED_TEST)], ids=["own file", "other file", "every file"]
)
@pytest.mark.parametrize("older_git", [False, True], ids=["current git", "git without the attribute source option"])
def test_a_conflict_staged_before_the_interruption_is_recorded_by_the_adoption(
    repo: Path, staged: tuple[str, ...], older_git: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    if older_git:
        _fail_git_matching(repo.parent, monkeypatch, "*--attr-source=*")
    _advance_target(repo, **CONFLICTING, **{".gitattributes": "docs/* merge=union\n"})
    sync_with_target(_sync_request(repo))
    _advance_target(repo, **{OWN: "of main again\n", RESOLVED_TEST: "of main again\n"})
    _interrupted_merge(repo, "origin/main")
    assert _git(repo, "diff", "--name-only", "--diff-filter=U").split() == [OWN, RESOLVED_TEST]
    for path in staged:
        (repo / path).write_text("resolved before\n")
        _git(repo, "add", "--", path)

    def resolve_the_rest(worktree: str, code_paths: list[str], _probe: TargetProbe) -> CodeResolution:
        assert not set(code_paths) & set(staged)
        for path in code_paths:
            (Path(worktree) / path).write_text("resolved again\n")
            _git(Path(worktree), "add", "--", path)
        return CodeResolution(resolved=True, tier="fake", attempts=1, test_result="passed")

    adoption = adopt_merge_in_progress(replace(_sync_request(repo), code_resolver=resolve_the_rest))

    assert adoption is not None and adoption.result is not None
    assert not set(staged) & {path for path, _conflict_class, _tier in adoption.result.resolutions}
    assert _merge_record(str(repo), adoption.result.head_after).read() == (OWN, RESOLVED_TEST)
    assert _named_files(repo) == (True, ())


def test_a_file_edited_in_an_interrupted_merge_without_a_conflict_is_named(repo: Path) -> None:
    _advance_target(repo)
    _interrupted_merge(repo, "origin/main")
    (repo / HIDDEN).write_text("hidden\n")
    _git(repo, "add", "--", HIDDEN)

    adoption = adopt_merge_in_progress(_sync_request(repo))

    assert adoption is not None and adoption.result is not None and adoption.action == "completed"
    assert not _merge_record_file(repo, adoption.result.head_after).exists()
    assert _named_files(repo) == (False, (HIDDEN,))


UNION, NOT_MERGEABLE = f"{RESOLVED_TEST} merge=union\n", f"{RESOLVED_TEST} -merge\n"
SAME_LINE, OTHER_LINE = ("".join(["of main again\n", *APP_LINES[1:]]), "".join([*APP_LINES[:-1], "of main again\n"]))


@pytest.mark.parametrize("forged", [False, True], ids=["staged", "with a forged unmerged entry"])
@pytest.mark.parametrize(
    ("attributes", "of_the_flow", "of_the_target"),
    [(UNION, False, SAME_LINE), (UNION, True, SAME_LINE), (NOT_MERGEABLE, True, OTHER_LINE)],
    ids=["union of the target", "union of the flow", "conflict forged by the flow"],
)
def test_an_edit_to_a_file_that_merges_without_a_conflict_is_named(
    repo: Path, attributes: str, of_the_flow: bool, of_the_target: str, forged: bool
) -> None:
    def resolve_the_first_line(worktree: str, code_paths: list[str], _probe: TargetProbe) -> CodeResolution:
        for path in (*code_paths, RESOLVED_TEST):
            (Path(worktree) / path).write_text("".join(["resolved\n", *APP_LINES[1:]]))
            _git(Path(worktree), "add", "--", path)
        return CodeResolution(True, "fake", 1, "passed", test_edits=(RESOLVED_TEST,))

    from_the_target = {} if of_the_flow else {".gitattributes": attributes}
    _advance_target(repo, **{OWN: "of main\n", RESOLVED_TEST: "".join(APP_LINES)}, **from_the_target)
    sync_with_target(replace(_sync_request(repo), code_resolver=resolve_the_first_line))
    if of_the_flow:
        _commit(repo, ".gitattributes", attributes)
    _advance_target(repo, **{OWN: "of main again\n", RESOLVED_TEST: of_the_target})
    _interrupted_merge(repo, "origin/main")
    unmerged = [OWN] if attributes == UNION else [OWN, RESOLVED_TEST]
    assert _git(repo, "diff", "--name-only", "--diff-filter=U").split() == unmerged
    (repo / RESOLVED_TEST).write_text("edited\n")
    _git(repo, "add", "--", RESOLVED_TEST)
    if forged:
        _git(repo, "rm", "-q", "--cached", "--", RESOLVED_TEST)
        _forge_an_unmerged_entry(repo, RESOLVED_TEST)

    adoption = adopt_merge_in_progress(replace(_sync_request(repo), code_resolver=RecordingResolver(resolve=True)))

    assert adoption is not None and adoption.result is not None and adoption.result.status == "merged"
    assert forged == (RESOLVED_TEST in {path for path, _conflict_class, _tier in adoption.result.resolutions})
    assert _merge_record(str(repo), adoption.result.head_after).read() == (OWN,)
    readiness = stage5._check_stage5_readiness(_context(repo, scope=[OWN, ".gitattributes"]))
    assert (readiness.ready, readiness.out_of_scope_files) == (False, (RESOLVED_TEST,))


def test_an_aborted_adoption_does_not_record_the_merge_the_flow_made_before(repo: Path) -> None:
    _advance_target(repo, **CONFLICTING)
    _git(repo, "merge", "-q", "--no-ff", "-X", "ours", "-m", "merge main", "main")
    merge_commit = _git(repo, "rev-parse", "HEAD")
    (repo / ".git" / "MERGE_HEAD").write_text(f"{_git(repo, 'rev-parse', 'main')}\n")
    (repo / ".git" / "MERGE_MSG").write_text(f"{target_sync_merge.SYNC_MERGE_PREFIX}origin/main\n")
    _forge_an_unmerged_entry(repo, HIDDEN)

    adoption = adopt_merge_in_progress(replace(_sync_request(repo), code_resolver=RecordingResolver()))

    assert adoption is not None and adoption.result is not None
    assert (adoption.result.status, adoption.result.head_after) == ("blocked", merge_commit)
    assert not _merge_record_file(repo, merge_commit).exists()
