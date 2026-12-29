from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from sandbox_executor.cli import main
from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.flow.context import StageResult
from sandbox_executor.flow.run_lock import release_flow_run_lock
from sandbox_executor.flow.stages import decomposition
from sandbox_executor.flow.stages.children import run_children
from sandbox_executor.flow.stages.flow_start_record import _checkpoint_key, _record_dir_path, _record_file
from sandbox_executor.intent_assumption_rules import default_assumptions_fields
from sandbox_executor.intent_refresh import SELF_EXPLAINING_SENTENCE

from tests.flow.decomposition_fakes import NestedRoleAgents
from tests.flow.helpers import SUB_INTENT_LIST, FakeRoleAgents, _git, build_flow_repos, guarded_flow_run
from tests.flow.test_flow_start_record import UNREADABLE_RECORDS

SLUG = "recorded"
FIRST_PART = "add-the-parser"
GOAL = f"Change the application. {SELF_EXPLAINING_SENTENCE}"
INTENT = {**default_assumptions_fields(), "slug": SLUG, "goal": GOAL, "labels": ["flow"]}
REFS = ("for-each-ref", "--format=%(refname) %(objectname)")
RUNNER = {"HOLON_AGENT": "claude-agent", "HOLON_MODEL": "claude-opus-5-5"}
HALT = "Pipeline halted due to failure in stage"


class Ended(NamedTuple):
    exit_code: int
    output: str


class CommandFlow:
    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        self.root, self.monkeypatch, self.capsys = root, monkeypatch, capsys
        self.host, self.origin, self.intent_file = root / "host", root / "origin.git", root / "intent.json"
        self.home_outside_the_repository = root / "home"
        self.home_inside_the_worktree = root / f"flow-{SLUG}" / "home"
        monkeypatch.setenv("HOME", str(self.home_outside_the_repository))
        for name, value in RUNNER.items():
            monkeypatch.setenv(name, value)
        monkeypatch.chdir(self.host)
        monkeypatch.setattr(subprocess, "run", guarded_flow_run())
        # why: the pre-flight probe starts the runner, and no test starts a container
        monkeypatch.setattr("sandbox_executor.cli.preflight_gate", lambda *probe, **options: None)
        self.agents: FakeRoleAgents = FakeRoleAgents(root, self.origin, planner_writes_plan=False)
        self.played_by(self.agents)

    @property
    def checkpoint(self) -> Path:
        (saved,) = self.root.glob(get_default_checkpoint_path("*", SLUG))
        return saved

    @property
    def worktree(self) -> Path:
        return self.checkpoint.parents[2]

    def played_by(self, agents: FakeRoleAgents) -> None:
        self.agents = agents
        self.monkeypatch.setattr("sandbox_executor.launcher.role_dispatch.dispatch_role_agent", agents)

    def split_at_the_first_part(self) -> None:
        plans = [(9.0, SUB_INTENT_LIST), (2.0, "")]
        self.played_by(NestedRoleAgents(self.root, self.origin, plans=plans, fail_planning_for=FIRST_PART))

    def run(self, *options: str) -> Ended:
        with pytest.raises(SystemExit) as exited:
            main(["--flow-log-dir", str(self.root / "run-logs"), "flow", *options])
        # why: the run lock lives as long as the process, whose exit hook releases it as this call does
        release_flow_run_lock()
        captured = self.capsys.readouterr()
        return Ended(int(exited.value.code or 0), captured.out + captured.err)

    def write_intent(self, **fields: Any) -> str:
        self.intent_file.write_text(json.dumps({**INTENT, **fields}), encoding="utf-8")
        return str(self.intent_file)

    def part_checkpoint(self) -> Path:
        (part,) = [saved for saved in self.checkpoint.parent.glob("checkpoint-*.json") if saved != self.checkpoint]
        return part

    def roles(self) -> list[str]:
        return [call["role"] for call in self.agents.calls]

    def flow_branches(self) -> list[str]:
        refs = (*_git(self.host, *REFS).splitlines(), *_git(self.origin, *REFS).splitlines())
        return [ref for ref in refs if f"-{SLUG}/" in ref]

    def saved_targets(self) -> list[str]:
        checkpoints = self.checkpoint.parent.glob("checkpoint-*.json")
        saved = [json.loads(checkpoint.read_text(encoding="utf-8")) for checkpoint in checkpoints]
        return sorted(progress["context"]["intent_data"]["target_branch"] for progress in saved)

    def recorded_targets(self) -> list[str]:
        records = Path(_record_dir_path()).glob("*.json")
        return sorted(json.loads(record.read_text(encoding="utf-8"))["target_branch"] for record in records)

    def written(self, *other_files: Path) -> dict[str, Any]:
        ledgers = (self.worktree / "holon-knowledge" / "ledger").glob("*.jsonl")
        checkpoints = self.checkpoint.parent.glob("checkpoint-*.json")
        records = Path(_record_dir_path()).glob("*")
        return {
            "local branches": _git(self.host, *REFS),
            "remote branches": _git(self.origin, *REFS),
            "checked out": _git(self.worktree, "rev-parse", "--abbrev-ref", "HEAD"),
            "files": {str(path): path.read_bytes() for path in (*ledgers, *checkpoints, *records, *other_files)},
            "role calls": len(self.agents.calls),
        }


@pytest.fixture
def flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> CommandFlow:
    build_flow_repos(tmp_path)
    _git(tmp_path / "host", "push", "-q", "origin", "main:release")
    (tmp_path / "home").mkdir()
    return CommandFlow(tmp_path, monkeypatch, capsys)


def edit_saved_intent(checkpoint: Path, **fields: Any) -> None:
    saved = json.loads(checkpoint.read_text(encoding="utf-8"))
    intent = saved["context"]["intent_data"]
    intent.update(fields)
    for removed in [name for name, value in fields.items() if value is None]:
        del intent[removed]
    checkpoint.write_text(json.dumps(saved), encoding="utf-8")


class Tampered(NamedTuple):
    command: tuple[str, ...]
    checkpoint: Path
    checkpoint_target: str
    recorded_target: str


def _checkpoint_alone(flow: CommandFlow) -> Tampered:
    flow.run(flow.write_intent())
    edit_saved_intent(flow.checkpoint, target_branch="release")
    return Tampered(("--checkpoint", str(flow.checkpoint)), flow.checkpoint, "release", "main")


def _checkpoint_with_an_amended_intent(flow: CommandFlow) -> Tampered:
    flow.run(flow.write_intent())
    edit_saved_intent(flow.checkpoint, target_branch="release")
    amended = flow.write_intent(goal=f"{GOAL} Twice.", target_branch="release")
    command = (amended, "--amend-intent", "--checkpoint", str(flow.checkpoint))
    return Tampered(command, flow.checkpoint, "release", "main")


def _checkpoint_found_for_the_intent_file(flow: CommandFlow) -> Tampered:
    flow.run(flow.write_intent())
    edit_saved_intent(flow.checkpoint, target_branch="release")
    intent_file = flow.write_intent(target_branch="release")
    return Tampered((intent_file, "--from-stage", "plan"), flow.checkpoint, "release", "main")


def _target_branch_removed(flow: CommandFlow) -> Tampered:
    flow.run(flow.write_intent(target_branch="release"))
    edit_saved_intent(flow.checkpoint, target_branch=None)
    return Tampered(("--checkpoint", str(flow.checkpoint)), flow.checkpoint, "main", "release")


def _target_slug_and_intent_id_changed_together(flow: CommandFlow) -> Tampered:
    flow.run(flow.write_intent())
    renamed = {"slug": "another", "intent_id": "I-1-another", "branch": "I-1-another"}
    edit_saved_intent(flow.checkpoint, target_branch="release", **renamed)
    return Tampered(("--checkpoint", str(flow.checkpoint)), flow.checkpoint, "release", "main")


def _edited_copy_from_another_place(flow: CommandFlow) -> Tampered:
    flow.run(flow.write_intent())
    copy = flow.root / "another-place" / "copied-checkpoint.json"
    copy.parent.mkdir()
    shutil.copy(flow.checkpoint, copy)
    edit_saved_intent(copy, target_branch="release")
    return Tampered(("--checkpoint", str(copy)), copy, "release", "main")


def _holon_directory_replaced_by_a_link(flow: CommandFlow) -> Tampered:
    flow.run(flow.write_intent())
    checkpoint, holon_dir, linked_dir = flow.checkpoint, flow.worktree / ".holon", flow.root / "linked-holon"
    shutil.copytree(holon_dir, linked_dir)
    shutil.rmtree(holon_dir)
    holon_dir.symlink_to(linked_dir, target_is_directory=True)
    edit_saved_intent(linked_dir / "flow" / checkpoint.name, target_branch="release")
    return Tampered(("--checkpoint", str(checkpoint)), checkpoint, "release", "main")


def _checkpoint_of_a_part_passed_directly(flow: CommandFlow) -> Tampered:
    flow.split_at_the_first_part()
    flow.run(flow.write_intent(entropy_budget=5.0))
    part = flow.part_checkpoint()
    plan_branch = json.loads(part.read_text(encoding="utf-8"))["context"]["intent_data"]["target_branch"]
    edit_saved_intent(part, target_branch="main")
    return Tampered(("--checkpoint", str(part)), part, "main", plan_branch)


TAMPERINGS: dict[str, Callable[[CommandFlow], Tampered]] = {
    "checkpoint alone": _checkpoint_alone,
    "checkpoint with an amended intent": _checkpoint_with_an_amended_intent,
    "checkpoint found for the intent file": _checkpoint_found_for_the_intent_file,
    "target branch removed": _target_branch_removed,
    "target, slug and intent id changed together": _target_slug_and_intent_id_changed_together,
    "edited copy from another place": _edited_copy_from_another_place,
    "holon directory replaced by a link": _holon_directory_replaced_by_a_link,
    "checkpoint of a part passed directly": _checkpoint_of_a_part_passed_directly,
}


@pytest.mark.parametrize("tamper", list(TAMPERINGS.values()), ids=list(TAMPERINGS))
def test_a_checkpoint_that_names_another_target_branch_is_refused_before_anything_is_written(
    flow: CommandFlow, tamper: Callable[[CommandFlow], Tampered]
) -> None:
    tampered = tamper(flow)
    written_before = flow.written(tampered.checkpoint)
    tampered_intent = json.loads(tampered.checkpoint.read_text(encoding="utf-8"))["context"]["intent_data"]
    assert tampered_intent.get("target_branch", "main") == tampered.checkpoint_target
    assert tampered.checkpoint_target != tampered.recorded_target

    refused = flow.run(*tampered.command)

    assert refused.exit_code == 1
    named = f"the target branch '{tampered.checkpoint_target}' of the checkpoint {tampered.checkpoint} differs"
    assert named in refused.output
    assert f"'{tampered.recorded_target}' the host recorded at the flow start in {_record_dir_path()}" in refused.output
    assert flow.written(tampered.checkpoint) == written_before


def halts(ended: Ended) -> list[str]:
    return [line.partition(HALT)[2] for line in ended.output.splitlines() if HALT in line]


class Unchanged(NamedTuple):
    first_start: Ended
    second_command: tuple[str, ...]
    targets: list[str]


def _resume_of(flow: CommandFlow, **intent_fields: Any) -> Unchanged:
    first_start = flow.run(flow.write_intent(**intent_fields))
    return Unchanged(first_start, ("--checkpoint", str(flow.checkpoint)), [intent_fields.get("target_branch", "main")])


def _resume_with_an_amended_intent(flow: CommandFlow) -> Unchanged:
    first_start = flow.run(flow.write_intent())
    amended = flow.write_intent(goal=f"{GOAL} Twice.", target_branch="main")
    return Unchanged(first_start, (amended, "--amend-intent", "--checkpoint", str(flow.checkpoint)), ["main"])


def _resume_of_a_parent_whose_part_has_its_own_record(flow: CommandFlow) -> Unchanged:
    flow.split_at_the_first_part()
    first_start = flow.run(flow.write_intent(entropy_budget=5.0))
    plan_branch = json.loads(flow.checkpoint.read_text(encoding="utf-8"))["context"]["plan_branch"]
    return Unchanged(first_start, ("--checkpoint", str(flow.checkpoint)), sorted([plan_branch, "main"]))


UNCHANGED_RESUMES: dict[str, Callable[[CommandFlow], Unchanged]] = {
    "target main": lambda flow: _resume_of(flow, target_branch="main"),
    "another target branch": lambda flow: _resume_of(flow, target_branch="release"),
    "no target branch named": _resume_of,
    "amended intent": _resume_with_an_amended_intent,
    "parent whose part has its own record": _resume_of_a_parent_whose_part_has_its_own_record,
}


@pytest.mark.parametrize("unchanged_resume", list(UNCHANGED_RESUMES.values()), ids=list(UNCHANGED_RESUMES))
def test_a_resume_with_an_unchanged_checkpoint_starts_the_next_role_and_ends_as_the_first_start_did(
    flow: CommandFlow, unchanged_resume: Callable[[CommandFlow], Unchanged]
) -> None:
    unchanged = unchanged_resume(flow)
    roles_of_the_first_start = flow.roles()
    assert flow.saved_targets() == flow.recorded_targets() == unchanged.targets

    resumed = flow.run(*unchanged.second_command)

    assert flow.roles() == [*roles_of_the_first_start, "planner"]
    assert (resumed.exit_code, halts(resumed)) == (unchanged.first_start.exit_code, halts(unchanged.first_start))
    assert halts(resumed) != []
    assert flow.saved_targets() == flow.recorded_targets() == unchanged.targets


@pytest.mark.parametrize("resumed_at", [(), ("--from-stage", "intent")], ids=["saved stage", "stage 1"])
def test_a_flow_without_a_record_is_resumed_and_gets_no_record(flow: CommandFlow, resumed_at: tuple[str, ...]) -> None:
    first_start = flow.run(flow.write_intent())
    shutil.rmtree(_record_dir_path())

    resumed = flow.run("--checkpoint", str(flow.checkpoint), *resumed_at)

    assert flow.roles() == ["intent-creator", "planner", "planner"]
    assert (resumed.exit_code, halts(resumed)) == (first_start.exit_code, halts(first_start))
    assert not Path(_record_dir_path()).exists()


def test_a_second_fresh_start_with_another_target_branch_replaces_the_record_and_its_resume_goes_on(
    flow: CommandFlow,
) -> None:
    _git(flow.host, "push", "-q", "origin", "main:staging")
    flow.run(flow.write_intent(target_branch="release"))
    assert flow.recorded_targets() == ["release"]

    second_start = flow.run(flow.write_intent(target_branch="staging"))

    assert flow.saved_targets() == flow.recorded_targets() == ["staging"]
    roles_of_both_starts = flow.roles()
    resumed = flow.run("--checkpoint", str(flow.checkpoint))
    assert flow.roles() == [*roles_of_both_starts, "planner"]
    assert (resumed.exit_code, halts(resumed)) == (second_start.exit_code, halts(second_start))
    assert flow.recorded_targets() == ["staging"]


def edit_saved_plan_branch(checkpoint: Path, plan_branch: str) -> None:
    saved = json.loads(checkpoint.read_text(encoding="utf-8"))
    saved["context"]["plan_branch"] = plan_branch
    for stage in ("plan", "execute"):
        saved["context"]["stage_results"][stage]["payload"]["plan_branch"] = plan_branch
    checkpoint.write_text(json.dumps(saved), encoding="utf-8")


def test_a_parent_whose_saved_plan_branch_was_changed_passes_the_guard_and_stops_at_the_resume_of_its_part(
    flow: CommandFlow,
) -> None:
    flow.split_at_the_first_part()
    flow.run(flow.write_intent(entropy_budget=5.0))
    part = flow.part_checkpoint()
    plan_branch = json.loads(part.read_text(encoding="utf-8"))["context"]["intent_data"]["target_branch"]
    another_plan_branch = plan_branch.replace("/P-1", "/P-2", 1)
    _git(flow.host, "push", "-q", "origin", f"refs/remotes/origin/{plan_branch}:refs/heads/{another_plan_branch}")
    edit_saved_plan_branch(flow.checkpoint, another_plan_branch)
    roles_of_the_first_start = flow.roles()

    stopped = flow.run("--checkpoint", str(flow.checkpoint))

    assert stopped.exit_code == 1
    assert "Entering stage: EXECUTE" in stopped.output
    handed = f"the plan branch '{another_plan_branch}' that the parent hands to the part as its target branch"
    recorded = f"the target branch '{plan_branch}' the host recorded at the flow start of the part in "
    named = f"'{FIRST_PART}' could not be resumed: {handed} differs from {recorded}{_record_dir_path()}"
    assert named in stopped.output
    assert flow.roles() == roles_of_the_first_start
    saved_targets = {
        saved: json.loads(saved.read_text(encoding="utf-8"))["context"]["intent_data"]["target_branch"]
        for saved in (flow.checkpoint, part)
    }
    assert saved_targets == {flow.checkpoint: "main", part: plan_branch}


@pytest.mark.parametrize("damage", ["list instead of object", "group-readable file", "number as target branch"])
def test_a_record_that_cannot_be_read_refuses_the_resume_before_anything_is_written(
    flow: CommandFlow, damage: str
) -> None:
    flow.run(flow.write_intent())
    (record_file,) = Path(_record_dir_path()).glob("*.json")
    UNREADABLE_RECORDS[damage](record_file)
    written_before = flow.written()

    refused = flow.run("--checkpoint", str(flow.checkpoint))

    assert refused.exit_code == 1
    assert f"the record of the flow start {record_file} cannot be read: " in refused.output
    assert flow.written() == written_before


def test_a_dry_run_on_a_fresh_repository_writes_no_record(flow: CommandFlow) -> None:
    dry_run = flow.run(flow.write_intent(), "--dry-run")

    assert "Exited stage: INTENT (status=success)" in dry_run.output
    assert not Path(_record_dir_path()).exists()
    assert flow.roles() == []


def _file_in_place_of_the_record_directory(flow: CommandFlow) -> Callable[[], None]:
    record_dir = Path(_record_dir_path())
    record_dir.parent.mkdir(parents=True, mode=0o700)
    record_dir.write_text("no directory", encoding="utf-8")
    return record_dir.unlink


def _home_inside_the_worktree(flow: CommandFlow) -> Callable[[], None]:
    flow.monkeypatch.setenv("HOME", str(flow.home_inside_the_worktree))
    return lambda: flow.monkeypatch.setenv("HOME", str(flow.home_outside_the_repository))


UNWRITABLE_RECORDS: dict[str, Callable[[CommandFlow], Callable[[], None]]] = {
    "regular file in place of the record directory": _file_in_place_of_the_record_directory,
    "home inside the worktree": _home_inside_the_worktree,
}


@pytest.mark.parametrize("cause", list(UNWRITABLE_RECORDS.values()), ids=list(UNWRITABLE_RECORDS))
def test_a_first_start_that_cannot_write_its_record_stops_before_any_branch_and_its_resume_writes_it_later(
    flow: CommandFlow, cause: Callable[[CommandFlow], Callable[[], None]]
) -> None:
    end_the_cause = cause(flow)
    record_named = f"the record of the flow start {_record_dir_path()}{os.sep}"

    stopped = flow.run(flow.write_intent())

    assert stopped.exit_code == 1
    assert record_named in stopped.output
    assert "cannot be written: " in stopped.output
    assert (flow.flow_branches(), flow.roles()) == ([], [])

    stopped_again = flow.run("--checkpoint", str(flow.checkpoint))

    assert stopped_again.exit_code == 1
    assert record_named in stopped_again.output
    assert (flow.flow_branches(), flow.roles()) == ([], [])

    end_the_cause()
    resumed = flow.run("--checkpoint", str(flow.checkpoint))

    assert flow.roles() == ["intent-creator", "planner"]
    assert flow.saved_targets() == flow.recorded_targets() == ["main"]
    assert flow.flow_branches() != []
    assert halts(resumed) == [" 'plan'."]


def test_a_part_whose_record_cannot_be_written_stops_its_parent_naming_the_record_file(flow: CommandFlow) -> None:
    flow.split_at_the_first_part()

    def run_children_with_the_home_inside_the_worktree(*args: Any, **options: Any) -> StageResult:
        flow.monkeypatch.setenv("HOME", str(flow.home_inside_the_worktree))
        return run_children(*args, **options)

    # why: the parent writes its own records before its first part starts, so only the part meets the cause
    flow.monkeypatch.setattr(decomposition, "run_children", run_children_with_the_home_inside_the_worktree)

    stopped = flow.run(flow.write_intent(entropy_budget=5.0))

    part_record = _record_file(_checkpoint_key(str(flow.part_checkpoint())))
    assert stopped.exit_code == 1
    failed_part = f"sub-intent 1/2 '{FIRST_PART}' failed at stage 'intent': Intent stage failed"
    assert f"{failed_part}: the record of the flow start {part_record} cannot be written: " in stopped.output
    assert flow.roles() == ["intent-creator", "planner", "executor"]
    flow.monkeypatch.setenv("HOME", str(flow.home_outside_the_repository))
    assert flow.recorded_targets() == ["main"]
