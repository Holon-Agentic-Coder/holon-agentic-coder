from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from sandbox_executor.cli import main
from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.flow.run_lock import release_flow_run_lock
from sandbox_executor.flow.stages.flow_start_record import _record_dir_path
from sandbox_executor.intent_assumption_rules import default_assumptions_fields
from sandbox_executor.intent_refresh import SELF_EXPLAINING_SENTENCE

from tests.flow.decomposition_fakes import NestedRoleAgents
from tests.flow.helpers import SUB_INTENT_LIST, FakeRoleAgents, _git, build_flow_repos, guarded_flow_run

SLUG = "recorded"
FIRST_PART = "add-the-parser"
GOAL = f"Change the application. {SELF_EXPLAINING_SENTENCE}"
INTENT = {**default_assumptions_fields(), "slug": SLUG, "goal": GOAL, "labels": ["flow"]}
REFS = ("for-each-ref", "--format=%(refname) %(objectname)")
RUNNER = {"HOLON_AGENT": "claude-agent", "HOLON_MODEL": "claude-opus-5-5"}


class Ended(NamedTuple):
    exit_code: int
    output: str


class CommandFlow:
    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        build_flow_repos(root)
        self.root, self.monkeypatch, self.capsys = root, monkeypatch, capsys
        self.host, self.origin, self.intent_file = root / "host", root / "origin.git", root / "intent.json"
        _git(self.host, "push", "-q", "origin", "main:release")
        (root / "home").mkdir()
        monkeypatch.setenv("HOME", str(root / "home"))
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

    def start(self, **intent_fields: Any) -> Ended:
        return self.run(self.write_intent(**intent_fields))

    def resume(self, *options: str) -> Ended:
        return self.run("--checkpoint", str(self.checkpoint), *options)

    def part_checkpoint(self) -> Path:
        (part,) = [saved for saved in self.checkpoint.parent.glob("checkpoint-*.json") if saved != self.checkpoint]
        return part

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
    return CommandFlow(tmp_path, monkeypatch, capsys)


def saved_intent(checkpoint: Path) -> dict[str, Any]:
    return json.loads(checkpoint.read_text(encoding="utf-8"))["context"]["intent_data"]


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
    flow.start()
    edit_saved_intent(flow.checkpoint, target_branch="release")
    return Tampered(("--checkpoint", str(flow.checkpoint)), flow.checkpoint, "release", "main")


def _checkpoint_with_an_amended_intent(flow: CommandFlow) -> Tampered:
    flow.start()
    edit_saved_intent(flow.checkpoint, target_branch="release")
    amended = flow.write_intent(goal=f"{GOAL} Twice.", target_branch="release")
    command = (amended, "--amend-intent", "--checkpoint", str(flow.checkpoint))
    return Tampered(command, flow.checkpoint, "release", "main")


def _checkpoint_found_for_the_intent_file(flow: CommandFlow) -> Tampered:
    flow.start()
    edit_saved_intent(flow.checkpoint, target_branch="release")
    intent_file = flow.write_intent(target_branch="release")
    return Tampered((intent_file, "--from-stage", "plan"), flow.checkpoint, "release", "main")


def _target_branch_removed(flow: CommandFlow) -> Tampered:
    flow.start(target_branch="release")
    edit_saved_intent(flow.checkpoint, target_branch=None)
    return Tampered(("--checkpoint", str(flow.checkpoint)), flow.checkpoint, "main", "release")


def _target_slug_and_intent_id_changed_together(flow: CommandFlow) -> Tampered:
    flow.start()
    renamed = {"slug": "another", "intent_id": "I-1-another", "branch": "I-1-another"}
    edit_saved_intent(flow.checkpoint, target_branch="release", **renamed)
    return Tampered(("--checkpoint", str(flow.checkpoint)), flow.checkpoint, "release", "main")


def _edited_copy_from_another_place(flow: CommandFlow) -> Tampered:
    flow.start()
    copy = flow.root / "another-place" / "copied-checkpoint.json"
    copy.parent.mkdir()
    shutil.copy(flow.checkpoint, copy)
    edit_saved_intent(copy, target_branch="release")
    return Tampered(("--checkpoint", str(copy)), copy, "release", "main")


def _holon_directory_replaced_by_a_link(flow: CommandFlow) -> Tampered:
    flow.start()
    checkpoint, holon_dir, linked_dir = flow.checkpoint, flow.worktree / ".holon", flow.root / "linked-holon"
    shutil.copytree(holon_dir, linked_dir)
    shutil.rmtree(holon_dir)
    holon_dir.symlink_to(linked_dir, target_is_directory=True)
    edit_saved_intent(linked_dir / "flow" / checkpoint.name, target_branch="release")
    return Tampered(("--checkpoint", str(checkpoint)), checkpoint, "release", "main")


def _checkpoint_of_a_part_passed_directly(flow: CommandFlow) -> Tampered:
    flow.split_at_the_first_part()
    flow.start(entropy_budget=5.0)
    part = flow.part_checkpoint()
    plan_branch = saved_intent(part)["target_branch"]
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
    assert saved_intent(tampered.checkpoint).get("target_branch", "main") == tampered.checkpoint_target
    assert tampered.checkpoint_target != tampered.recorded_target

    refused = flow.run(*tampered.command)

    assert refused.exit_code == 1
    named = f"the target branch '{tampered.checkpoint_target}' of the checkpoint {tampered.checkpoint} differs"
    assert named in refused.output
    assert f"'{tampered.recorded_target}' the host recorded at the flow start in {_record_dir_path()}" in refused.output
    assert flow.written(tampered.checkpoint) == written_before
