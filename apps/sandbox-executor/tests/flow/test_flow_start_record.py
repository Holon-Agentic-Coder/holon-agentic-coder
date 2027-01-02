from __future__ import annotations

import json
import os
import shutil
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext, FlowStage, PipelineEngine, StageResult, StageStatus
from sandbox_executor.flow.checkpoint import load_checkpoint, save_checkpoint
from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.flow.stages.flow_start_record import (
    _RECORD_MISSING_NOTE,
    _checkpoint_key,
    _FlowStartRecordError,
    _new_start_key,
    _read_flow_start_record,
    _record_dir_path,
    _record_file,
    _recorded_flow_start,
    _target_branch_difference,
    _write_flow_start_record,
)
from sandbox_executor.flow.stages.intent import run_intent_stage
from sandbox_executor.flow.trusted_widenings import _TrustedStateLocationError
from sandbox_executor.flow_guard import SKIP_PUSH_DISPATCH_ERROR
from sandbox_executor.intent_assumption_rules import default_assumptions_fields

from tests.flow.decomposition_fakes import NestedRoleAgents, decomposed_flow
from tests.flow.helpers import SUB_INTENT_LIST, FakeRoleAgents, _budget_context, _dispatch_context, _git

ROOT_SLUG = "recorded-flow"
ROOT_INTENT = {"slug": ROOT_SLUG, "branch": "I-100-recorded-flow"}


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


def _written_record(worktree: Path, target_branch: str = "release", intent: dict[str, Any] | None = None) -> Path:
    key = _new_start_key(str(worktree), intent or ROOT_INTENT)
    return Path(_write_flow_start_record(str(worktree), key, target_branch))


def test_the_key_resolves_the_worktree_and_keeps_the_rest_as_written(worktree: Path, tmp_path: Path) -> None:
    linked_worktree = tmp_path / "linked"
    linked_worktree.symlink_to(worktree)
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "flow").mkdir(parents=True)
    expected = os.path.join(os.path.realpath(worktree), ".holon", "flow", "checkpoint-recorded-flow.json")

    assert _checkpoint_key(get_default_checkpoint_path(str(worktree), ROOT_SLUG)) == expected
    assert _checkpoint_key(get_default_checkpoint_path(str(linked_worktree), ROOT_SLUG)) == expected
    assert _new_start_key(str(linked_worktree), ROOT_INTENT) == expected

    (worktree / ".holon").symlink_to(elsewhere)
    assert _checkpoint_key(get_default_checkpoint_path(str(worktree), ROOT_SLUG)) == expected


def test_a_checkpoint_outside_the_flow_directory_is_keyed_by_its_resolved_directory(tmp_path: Path) -> None:
    copies = tmp_path / "copies"
    copies.mkdir()
    linked_copies = tmp_path / "linked-copies"
    linked_copies.symlink_to(copies)

    key = _checkpoint_key(str(linked_copies / "copy.json"))

    assert key == os.path.join(os.path.realpath(copies), "copy.json")


def test_a_written_record_reads_back_owner_only_in_its_own_subdirectory(home: Path, worktree: Path) -> None:
    trusted_dir = home / ".holon" / "flow-trust"

    record_file = _written_record(worktree, "release")

    assert _recorded_flow_start(get_default_checkpoint_path(str(worktree), ROOT_SLUG)).target_branch == "release"
    assert record_file.parent == trusted_dir / "flow-starts" == Path(_record_dir_path())
    assert stat.S_IMODE(record_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(record_file.parent.stat().st_mode) == 0o700
    assert [entry.name for entry in trusted_dir.iterdir() if entry.name.endswith(".json")] == []
    data = json.loads(record_file.read_text())
    assert sorted(data) == ["checkpoint_path", "recorded_at", "splits_recorded", "target_branch", "version"]
    assert (data["version"], data["splits_recorded"]) == (1, True)


def test_slug_intent_id_and_remote_are_not_part_of_the_key(home: Path, worktree: Path) -> None:
    record_file = _written_record(worktree, "release")
    _git(worktree, "remote", "add", "origin", "https://github.com/acme/widgets.git")
    renamed = {"context": {"target_worktree": str(worktree), "intent_data": {"slug": "other", "branch": "I-9-other"}}}

    record = _recorded_flow_start(get_default_checkpoint_path(str(worktree), ROOT_SLUG), renamed)

    assert (record.target_branch, record.record_file) == ("release", str(record_file))


def test_a_second_write_for_the_same_key_replaces_the_record(home: Path, worktree: Path) -> None:
    first = _written_record(worktree, "release")
    second = _written_record(worktree, "hotfix")

    assert first == second
    assert _recorded_flow_start(get_default_checkpoint_path(str(worktree), ROOT_SLUG)).target_branch == "hotfix"


def test_an_unknown_field_is_ignored(home: Path, worktree: Path) -> None:
    record_file = _written_record(worktree, "release")
    record_file.write_text(json.dumps({**json.loads(record_file.read_text()), "later_fact": [1, 2]}))

    assert _recorded_flow_start(get_default_checkpoint_path(str(worktree), ROOT_SLUG)).target_branch == "release"


def test_no_file_and_no_record_directory_read_as_no_record(home: Path, worktree: Path) -> None:
    checkpoint = get_default_checkpoint_path(str(worktree), ROOT_SLUG)

    assert _recorded_flow_start(checkpoint) is None
    _written_record(worktree, "release", {"slug": "another-flow"})
    assert _recorded_flow_start(checkpoint) is None


def _rewritten(without: str = "", **changed: Any) -> Callable[[Path], None]:
    def rewrite(record_file: Path) -> None:
        kept = {key: value for key, value in json.loads(record_file.read_text()).items() if key != without}
        record_file.write_text(json.dumps({**kept, **changed}))

    return rewrite


def test_a_record_of_an_earlier_engine_is_readable_and_says_nothing_about_splits(home: Path, worktree: Path) -> None:
    record_file = _written_record(worktree, "release")
    checkpoint = get_default_checkpoint_path(str(worktree), ROOT_SLUG)
    assert _recorded_flow_start(checkpoint).splits_recorded is True

    _rewritten(without="splits_recorded")(record_file)

    earlier = _recorded_flow_start(checkpoint)
    assert (earlier.target_branch, earlier.splits_recorded) == ("release", False)


def _replaced_by_link(record_file: Path) -> None:
    moved = record_file.with_name("moved-record")
    record_file.rename(moved)
    record_file.symlink_to(moved)


UNREADABLE_RECORDS: dict[str, Callable[[Path], None]] = {
    "wrong version": _rewritten(version=2),
    "missing target branch": _rewritten(without="target_branch"),
    "missing checkpoint path": _rewritten(without="checkpoint_path"),
    "empty target branch": _rewritten(target_branch=""),
    "number as target branch": _rewritten(target_branch=7),
    "text as splits flag": _rewritten(splits_recorded="true"),
    "number as splits flag": _rewritten(splits_recorded=1),
    "list instead of object": lambda record_file: record_file.write_text("[]"),
    "invalid json": lambda record_file: record_file.write_text("{not json"),
    "no text encoding": lambda record_file: record_file.write_bytes(b"\xff\xfe"),
    "group-readable file": lambda record_file: record_file.chmod(0o640),
    "world-readable file": lambda record_file: record_file.chmod(0o604),
    "group-readable directory": lambda record_file: record_file.parent.chmod(0o750),
    "symbolic link": _replaced_by_link,
}


@pytest.mark.parametrize("damage", UNREADABLE_RECORDS.values(), ids=UNREADABLE_RECORDS.keys())
def test_a_record_that_exists_but_cannot_be_trusted_raises_and_names_the_record_file(
    damage: Callable[[Path], None], home: Path, worktree: Path
) -> None:
    record_file = _written_record(worktree, "release")
    damage(record_file)

    with pytest.raises(_FlowStartRecordError, match="cannot be read") as raised:
        _recorded_flow_start(get_default_checkpoint_path(str(worktree), ROOT_SLUG))

    assert str(record_file) in str(raised.value)
    assert raised.value.cause
    assert "flow-starts" not in raised.value.cause


def test_a_regular_file_in_place_of_the_record_directory_is_no_missing_record(home: Path, worktree: Path) -> None:
    record_dir = Path(_record_dir_path())
    record_dir.parent.mkdir(parents=True)
    record_dir.write_text("not a directory")
    key = _new_start_key(str(worktree), ROOT_INTENT)

    with pytest.raises(_FlowStartRecordError) as raised:
        _read_flow_start_record(key)
    assert _record_file(key) in str(raised.value)
    assert raised.value.cause == "Not a directory"
    with pytest.raises(OSError, match="flow-starts"):
        _write_flow_start_record(str(worktree), key, "release")


def test_a_home_inside_the_worktree_refuses_the_write(worktree: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(worktree / "home"))

    with pytest.raises(_TrustedStateLocationError, match="lies in the mounted path"):
        _written_record(worktree)

    assert not (worktree / "home").exists()


def test_a_record_directory_linked_into_the_worktree_refuses_the_write(home: Path, worktree: Path) -> None:
    inside_worktree = worktree / "records"
    inside_worktree.mkdir()
    record_dir = Path(_record_dir_path())
    record_dir.parent.mkdir(parents=True, mode=0o700)
    record_dir.symlink_to(inside_worktree)

    with pytest.raises(_TrustedStateLocationError, match="lies in the mounted path"):
        _written_record(worktree)

    assert list(inside_worktree.iterdir()) == []


def test_a_copy_from_another_place_is_found_under_the_default_path_it_names(
    home: Path, worktree: Path, tmp_path: Path
) -> None:
    record_file = _written_record(worktree, "release")
    copied_checkpoint = str(tmp_path / "copy.json")
    names = {"context": {"target_worktree": str(worktree), "intent_data": dict(ROOT_INTENT)}}

    assert _recorded_flow_start(copied_checkpoint) is None
    assert _recorded_flow_start(copied_checkpoint, names).record_file == str(record_file)


def test_a_part_is_found_under_its_intent_id(home: Path, worktree: Path, tmp_path: Path) -> None:
    part = {"slug": "recorded-flow", "branch": "I-100-recorded-flow--1-part", "parent_intent_id": "I-100-recorded-flow"}
    record_file = _written_record(worktree, "I-100-recorded-flow/P-1/_", part)
    part_checkpoint = get_default_checkpoint_path(str(worktree), "I-100-recorded-flow--1-part")
    names = {"context": {"target_worktree": str(worktree), "intent_data": part}}

    assert _recorded_flow_start(part_checkpoint).record_file == str(record_file)
    assert _recorded_flow_start(str(tmp_path / "copy.json"), names).target_branch == "I-100-recorded-flow/P-1/_"


@pytest.mark.parametrize(
    "checkpoint_data",
    [
        {},
        {"context": []},
        {"context": {"target_worktree": 7, "intent_data": {}}},
        {"context": {"target_worktree": "", "intent_data": {}}},
        {"context": {"target_worktree": "/nowhere", "intent_data": "text"}},
        {"context": {"target_worktree": "/nowhere", "intent_data": {"slug": 7, "branch": ["x"]}}},
        {"context": {"target_worktree": "/no\x00where", "intent_data": {}}},
        {"context": {"target_worktree": "/no\ud800where", "intent_data": {}}},
        {"context": {"target_worktree": "/no\udc80where", "intent_data": {}}},
    ],
)
def test_names_that_cannot_be_used_give_no_record_and_no_error(
    checkpoint_data: dict[str, Any], home: Path, worktree: Path, tmp_path: Path
) -> None:
    _written_record(worktree, "release")

    assert _recorded_flow_start(str(tmp_path / "copy.json"), checkpoint_data) is None


def test_the_difference_message_names_both_branches_and_both_files(home: Path, worktree: Path) -> None:
    record_file = _written_record(worktree, "release")
    checkpoint = get_default_checkpoint_path(str(worktree), ROOT_SLUG)
    record = _recorded_flow_start(checkpoint)

    message = _target_branch_difference(checkpoint, "main", record)

    assert _target_branch_difference(checkpoint, "release", record) is None
    assert all(named in message for named in ("'main'", "'release'", checkpoint, str(record_file)))


FlowRepos = tuple[Path, Path]
STARTED_SLUG = "dispatch-test"
SPLIT_SLUG = "budget-test"
BRANCH_NAMES = ("for-each-ref", "--format=%(refname:short)", "refs/heads")
SPLIT_PLANS = [(9.0, SUB_INTENT_LIST), (2.0, "")]


def _stored_records() -> dict[str, str]:
    stored = [json.loads(path.read_text()) for path in Path(_record_dir_path()).glob("*.json")]
    return {record["checkpoint_path"]: record["target_branch"] for record in stored}


def _resumed(checkpoint: str, agents: FakeRoleAgents) -> dict[str, StageResult]:
    saved = load_checkpoint(checkpoint)
    saved.context.dispatcher = agents
    return PipelineEngine(saved.context, from_stage=saved.current_stage, checkpoint_path=checkpoint).run()


def test_a_new_start_records_the_target_branch_under_the_path_of_its_first_checkpoint(
    flow_repos: FlowRepos, tmp_path: Path
) -> None:
    host, origin = flow_repos
    _git(host, "push", "-q", "origin", "main:release")
    agents = FakeRoleAgents(tmp_path, origin, planner_writes_plan=False)
    intent = {**default_assumptions_fields(), "slug": STARTED_SLUG, "goal": "g", "target_branch": "release"}

    results = PipelineEngine(_dispatch_context(host, agents, intent_data=intent)).run()

    assert results["intent"].status == StageStatus.SUCCESS
    (first_checkpoint,) = map(str, (host / ".holon" / "flow").glob("checkpoint-*.json"))
    assert first_checkpoint == get_default_checkpoint_path(str(host), STARTED_SLUG)
    assert _stored_records() == {_checkpoint_key(first_checkpoint): "release"}
    assert _recorded_flow_start(first_checkpoint).target_branch == "release"


def test_an_intent_with_an_empty_target_branch_records_main_and_the_record_reads_back(
    flow_repos: FlowRepos, tmp_path: Path
) -> None:
    host, origin = flow_repos
    agents = FakeRoleAgents(tmp_path, origin)
    intent = {**default_assumptions_fields(), "slug": STARTED_SLUG, "goal": "g", "target_branch": ""}

    run_intent_stage(_dispatch_context(host, agents, intent_data=intent))

    checkpoint = get_default_checkpoint_path(str(host), STARTED_SLUG)
    assert _stored_records() == {_checkpoint_key(checkpoint): "main"}
    assert _recorded_flow_start(checkpoint).target_branch == "main"


def test_every_part_of_a_split_flow_gets_its_own_record_with_the_plan_branch_as_target(
    flow_repos: FlowRepos, tmp_path: Path
) -> None:
    host, origin = flow_repos
    context = _budget_context(host, NestedRoleAgents(tmp_path, origin, plans=SPLIT_PLANS), 5.0)

    with decomposed_flow(origin, tmp_path):
        results = PipelineEngine(context).run()

    assert results["execute"].status == StageStatus.SUCCESS
    root_checkpoint = get_default_checkpoint_path(str(host), SPLIT_SLUG)
    saved_checkpoints = sorted(str(path) for path in (host / ".holon" / "flow").glob("checkpoint-*.json"))
    part_checkpoints = [saved for saved in saved_checkpoints if saved != root_checkpoint]
    parts = results["execute"].payload["children_progress"]
    assert part_checkpoints == sorted(
        get_default_checkpoint_path(str(host), part["intent_branch"].removesuffix("/_")) for part in parts
    )
    assert len(part_checkpoints) == 2 and context.plan_branch
    assert _stored_records() == {
        _checkpoint_key(root_checkpoint): "main",
        **{_checkpoint_key(saved): context.plan_branch for saved in part_checkpoints},
    }


def test_the_record_exists_while_the_first_container_runs_and_before_the_first_branch(
    flow_repos: FlowRepos, tmp_path: Path
) -> None:
    host, origin = flow_repos
    seen_by_the_container: list[tuple[str, list[str], str]] = []
    agents = FakeRoleAgents(
        tmp_path,
        origin,
        during_dispatch=lambda role, _args: seen_by_the_container.append(
            (role, list(_stored_records().values()), _git(origin, *BRANCH_NAMES))
        ),
    )

    result = run_intent_stage(_dispatch_context(host, agents))

    assert result.status == StageStatus.SUCCESS
    assert seen_by_the_container == [("intent-creator", ["main"], "main")]


def test_a_first_start_that_cannot_reach_the_remote_still_leaves_the_record(
    flow_repos: FlowRepos, tmp_path: Path
) -> None:
    host, origin = flow_repos
    _git(host, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    agents = FakeRoleAgents(tmp_path, origin)

    result = run_intent_stage(_dispatch_context(host, agents))

    assert result.status == StageStatus.FAILED
    assert _RECORD_MISSING_NOTE not in result.payload
    assert agents.calls == []
    assert _stored_records() == {_checkpoint_key(get_default_checkpoint_path(str(host), STARTED_SLUG)): "main"}


def test_a_dry_run_writes_no_record(flow_repos: FlowRepos, tmp_path: Path) -> None:
    host, origin = flow_repos
    agents = FakeRoleAgents(tmp_path, origin)

    result = run_intent_stage(_dispatch_context(host, agents, dry_run=True))

    assert result.status == StageStatus.SUCCESS
    assert agents.calls == []
    assert not os.path.exists(_record_dir_path())


@pytest.mark.parametrize(
    ("checkpoint_given", "saved_failure"),
    [(True, True), (True, False), (False, True)],
    ids=["resume-at-stage-1", "checkpoint-without-a-stage-1-result", "part-resumed-by-its-parent"],
)
def test_a_resume_of_a_flow_without_a_record_writes_none(
    checkpoint_given: bool, saved_failure: bool, flow_repos: FlowRepos, tmp_path: Path
) -> None:
    host, origin = flow_repos
    agents = FakeRoleAgents(tmp_path, origin)
    context = _dispatch_context(host, agents)
    if checkpoint_given:
        context.checkpoint_path = get_default_checkpoint_path(str(host), STARTED_SLUG)
    if saved_failure:
        context.stage_results[FlowStage.INTENT.value] = StageResult(
            stage=FlowStage.INTENT,
            status=StageStatus.FAILED,
            error="an earlier failure",
            payload={"intent_branch": "I-1-earlier/_"},
        )

    result = run_intent_stage(context)

    assert result.status == StageStatus.SUCCESS
    assert agents.roles() == ["intent-creator"]
    assert not os.path.exists(_record_dir_path())


def test_a_retry_never_replaces_an_existing_record(flow_repos: FlowRepos, tmp_path: Path) -> None:
    host, origin = flow_repos
    context = _dispatch_context(host, FakeRoleAgents(tmp_path, origin))
    context.stage_results[FlowStage.INTENT.value] = StageResult(
        stage=FlowStage.INTENT,
        status=StageStatus.FAILED,
        error="an earlier failure",
        payload={_RECORD_MISSING_NOTE: True},
    )
    key = _checkpoint_key(get_default_checkpoint_path(str(host), STARTED_SLUG))
    _write_flow_start_record(str(host), key, "release")

    result = run_intent_stage(context)

    assert result.status == StageStatus.SUCCESS
    assert _stored_records() == {key: "release"}


def _home_moved_into_the_worktree(host: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    home_outside = os.environ["HOME"]
    monkeypatch.setenv("HOME", str(host / "home"))
    return lambda: monkeypatch.setenv("HOME", home_outside)


def _file_in_place_of_the_record_directory(host: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    record_dir = Path(_record_dir_path())
    record_dir.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    record_dir.write_text("not a directory")
    return record_dir.unlink


WRITE_REFUSALS: dict[str, tuple[Callable[[Path, pytest.MonkeyPatch], Callable[[], None]], str]] = {
    "home inside the worktree": (_home_moved_into_the_worktree, "lies in the mounted path"),
    "regular file in place of the record directory": (_file_in_place_of_the_record_directory, "File exists"),
}


@pytest.mark.parametrize("cause", WRITE_REFUSALS)
def test_a_record_that_cannot_be_written_stops_stage_1_until_the_cause_is_gone(
    cause: str, flow_repos: FlowRepos, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, origin = flow_repos
    agents = FakeRoleAgents(tmp_path, origin, planner_writes_plan=False)
    refuse_the_write, reason = WRITE_REFUSALS[cause]
    checkpoint = get_default_checkpoint_path(str(host), STARTED_SLUG)
    allow_the_write = refuse_the_write(host, monkeypatch)
    refused_record_file = _record_file(_checkpoint_key(checkpoint))

    first_start = PipelineEngine(_dispatch_context(host, agents)).run()["intent"]
    retry_while_the_cause_lasts = _resumed(checkpoint, agents)["intent"]

    for stopped in (first_start, retry_while_the_cause_lasts):
        assert stopped.status == StageStatus.FAILED
        assert stopped.error.startswith("Intent stage failed: the record of the flow start ")
        assert refused_record_file in stopped.error and reason in stopped.error
        assert stopped.payload[_RECORD_MISSING_NOTE] is True
    assert agents.calls == []
    assert _git(host, *BRANCH_NAMES) == "main" == _git(origin, *BRANCH_NAMES)
    assert not os.path.isfile(refused_record_file)

    allow_the_write()
    retry_after_the_cause_is_gone = _resumed(checkpoint, agents)["intent"]

    assert retry_after_the_cause_is_gone.status == StageStatus.SUCCESS
    assert _RECORD_MISSING_NOTE not in retry_after_the_cause_is_gone.payload
    assert agents.roles()[0] == "intent-creator"
    assert _stored_records() == {_checkpoint_key(checkpoint): "main"}


OTHER_STAGE_1_FAILURES: dict[str, tuple[str, Any, str]] = {
    "validation": ("intent_data", {"slug": STARTED_SLUG}, "Validation failed: Intent must have at least 'goal'"),
    "branch naming": ("agent", "codex-agent", "ticker"),
    "push skipped": ("skip_push", True, SKIP_PUSH_DISPATCH_ERROR),
}


def _stage_1_resumed_from_saved_progress(context: FlowContext, **changed: Any) -> tuple[FlowContext, StageResult]:
    checkpoint = save_checkpoint(context, get_default_checkpoint_path(context.target_worktree, STARTED_SLUG))
    resumed = load_checkpoint(checkpoint).context
    resumed.dispatcher, resumed.checkpoint_path = context.dispatcher, checkpoint
    for changed_field, value in changed.items():
        setattr(resumed, changed_field, value)
    return resumed, run_intent_stage(resumed)


@pytest.mark.parametrize("another_failure", OTHER_STAGE_1_FAILURES)
def test_another_stage_1_failure_of_a_resume_keeps_the_record_noted_missing_until_it_is_written(
    another_failure: str, flow_repos: FlowRepos, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, origin = flow_repos
    agents = FakeRoleAgents(tmp_path, origin)
    changed_field, failing_value, named_failure = OTHER_STAGE_1_FAILURES[another_failure]
    started = _dispatch_context(host, agents)
    value_of_the_start = getattr(started, changed_field)
    allow_the_write = _file_in_place_of_the_record_directory(host, monkeypatch)

    refused_start = run_intent_stage(started)
    failed_otherwise, stopped_for_another_reason = _stage_1_resumed_from_saved_progress(
        started, **{changed_field: failing_value}
    )
    still_refused, retry_while_the_cause_lasts = _stage_1_resumed_from_saved_progress(
        failed_otherwise, **{changed_field: value_of_the_start}
    )

    assert named_failure in stopped_for_another_reason.error
    assert "the record of the flow start" not in stopped_for_another_reason.error
    for stopped in (refused_start, stopped_for_another_reason, retry_while_the_cause_lasts):
        assert stopped.status == StageStatus.FAILED
        assert stopped.payload[_RECORD_MISSING_NOTE] is True
    assert retry_while_the_cause_lasts.error == refused_start.error
    assert agents.calls == []
    assert _git(host, *BRANCH_NAMES) == "main" == _git(origin, *BRANCH_NAMES)

    allow_the_write()
    _, retry_after_the_cause_is_gone = _stage_1_resumed_from_saved_progress(still_refused)

    assert retry_after_the_cause_is_gone.status == StageStatus.SUCCESS
    assert _RECORD_MISSING_NOTE not in retry_after_the_cause_is_gone.payload
    assert agents.roles() == ["intent-creator"]
    assert _stored_records() == {_checkpoint_key(get_default_checkpoint_path(str(host), STARTED_SLUG)): "main"}


def test_a_resume_whose_intent_branch_already_exists_stops_at_stage_1_while_the_record_is_refused(
    flow_repos: FlowRepos, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, origin = flow_repos
    agents = FakeRoleAgents(tmp_path, origin, planner_writes_plan=False)
    checkpoint = get_default_checkpoint_path(str(host), STARTED_SLUG)
    PipelineEngine(_dispatch_context(host, agents)).run()
    intent_of_the_existing_branch = load_checkpoint(checkpoint).context.intent_data
    roles_of_the_earlier_run = agents.roles()
    os.remove(checkpoint)
    shutil.rmtree(_record_dir_path())
    allow_the_write = _file_in_place_of_the_record_directory(host, monkeypatch)

    first_start = PipelineEngine(_dispatch_context(host, agents, intent_data=intent_of_the_existing_branch)).run()
    _git(host, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    retry_without_the_remote = _resumed(checkpoint, agents)
    _git(host, "remote", "set-url", "origin", str(origin))
    retry_with_the_remote = _resumed(checkpoint, agents)

    for stopped in (first_start, retry_without_the_remote, retry_with_the_remote):
        assert list(stopped) == ["intent"]
        assert stopped["intent"].status == StageStatus.FAILED
        assert stopped["intent"].error.startswith("Intent stage failed: the record of the flow start ")
        assert stopped["intent"].payload[_RECORD_MISSING_NOTE] is True
    assert load_checkpoint(checkpoint).context.intent_branch is None
    assert roles_of_the_earlier_run == ["intent-creator", "planner"] == agents.roles()
    assert _stored_records() == {}

    allow_the_write()
    retry_after_the_cause_is_gone = _resumed(checkpoint, agents)

    assert retry_after_the_cause_is_gone["intent"].status == StageStatus.SUCCESS
    assert _RECORD_MISSING_NOTE not in retry_after_the_cause_is_gone["intent"].payload
    assert agents.roles() == [*roles_of_the_earlier_run, "planner"]
    assert _stored_records() == {_checkpoint_key(checkpoint): "main"}


def test_a_part_whose_record_cannot_be_written_stops_the_parent_with_the_same_message(
    flow_repos: FlowRepos, tmp_path: Path
) -> None:
    host, origin = flow_repos
    agents = NestedRoleAgents(tmp_path, origin, plans=SPLIT_PLANS)
    record_dir = Path(_record_dir_path())
    kept_record_dir = record_dir.with_name("flow-starts-of-the-root")

    def block_the_record_directory(role: str, _args: list[str]) -> None:
        if role == "executor":
            record_dir.rename(kept_record_dir)
            record_dir.write_text("not a directory")

    agents.during_dispatch = block_the_record_directory
    context = _budget_context(host, agents, 5.0)

    with decomposed_flow(origin, tmp_path):
        stopped = PipelineEngine(context).run()["execute"]

    first_part = stopped.payload["children_progress"][0]
    part_checkpoint = get_default_checkpoint_path(str(host), first_part["intent_branch"].removesuffix("/_"))
    part_stage_1 = load_checkpoint(part_checkpoint).context.stage_results["intent"]
    assert stopped.status == part_stage_1.status == StageStatus.FAILED
    assert part_stage_1.payload[_RECORD_MISSING_NOTE] is True
    assert _record_file(_checkpoint_key(part_checkpoint)) in part_stage_1.error and "File exists" in part_stage_1.error
    assert part_stage_1.error in stopped.error
    assert agents.roles() == ["intent-creator", "planner", "executor"]
    assert first_part["intent_branch"] not in _git(origin, *BRANCH_NAMES).splitlines()

    record_dir.unlink()
    kept_record_dir.rename(record_dir)
    agents.during_dispatch = None
    with decomposed_flow(origin, tmp_path):
        resumed = _resumed(get_default_checkpoint_path(str(host), SPLIT_SLUG), agents)["execute"]

    assert resumed.status == StageStatus.SUCCESS
    assert _stored_records()[_checkpoint_key(part_checkpoint)] == context.plan_branch
