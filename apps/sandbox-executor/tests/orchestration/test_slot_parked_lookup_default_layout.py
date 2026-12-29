from __future__ import annotations

import argparse
import functools
import json
import threading
import time
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import IO

import pytest
from sandbox_executor.cli.commands.watch_slots_cards import flow_state_dir, launched_state_path
from sandbox_executor.cli.commands.watch_slots_stages import intent_files_in
from sandbox_executor.git_flow_worktrees import derive_worktree_layout, ensure_flow_worktree_off_default
from sandbox_executor.orchestration.flow_exit import LAUNCHING, recorded_launch, slot_state_path
from sandbox_executor.orchestration.github_budget import GitHubRequestBudget
from sandbox_executor.orchestration.launch_ledger import LAUNCHED_OUTCOME, LaunchLedger, LaunchRecord
from sandbox_executor.orchestration.slot_card_launcher import LAUNCH_INTENTS_DIR, CardFlowLauncher, FlowTarget
from sandbox_executor.orchestration.slot_card_moves import SlotCardMoves
from sandbox_executor.orchestration.slot_resume import SlotResumes
from sandbox_executor.orchestration.slot_resume_parking import (
    HOLD_FINGERPRINT_FORM,
    HeldSplit,
    HoldInputs,
    checkpoint_beside,
    release_held_card,
    split_held_cards,
)
from sandbox_executor.orchestration.slot_resume_records import (
    RESUME_IDLE,
    RESUME_PARKED,
    RESUME_QUEUED,
    SLOT_RESUMES_FILE,
    ResumeRecord,
    read_resume_records,
    write_resume_records,
)
from sandbox_executor.orchestration.slot_stage_runner import STAGE_LOG_FILE, CardStages, StageLog
from sandbox_executor.orchestration.work_queue import RESUME_PICK_CLASS, WorkEntry
from sandbox_executor.ref_names import MAX_SLUG_LENGTH, root_intent_slug
from tests.orchestration.slot_rigs import LEDGER_FILE, SLOT_A, RecordingMover
from tests.process_helpers import checked_git
from tests.worktree_repo_templates import build_checkout_behind_origin, copy_of

_AWKWARD_SLUGS = ("plain-slug", "two  spaces", "dot.ted.slug", "under_score--x")
_CARD = "42"
_ENTRY = WorkEntry(_CARD, "launch_ready", ("pkg/a.py",))
_SLOT = replace(SLOT_A, slot_id="slot-1")
_LAUNCH_SLUG = "slot-1-c42"
_TRACKED = ResumeRecord(_SLOT.slot_id, (), 0, "", RESUME_IDLE)


@pytest.fixture
def checkout(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = copy_of(tmp_path_factory, tmp_path / "git", "default-branch-checkout", build_checkout_behind_origin)
    return (root / "checkout").resolve()


def _default_layout_target(checkout: Path) -> FlowTarget:
    args = argparse.Namespace(target_worktree=str(checkout), flow_state_dir=None)
    return FlowTarget(checkout, flow_state_dir(args), functools.partial(launched_state_path, args))


@pytest.mark.parametrize("slug", _AWKWARD_SLUGS)
def test_a_default_layout_launch_writes_its_state_in_the_sibling_flow_worktree_named_from_the_raw_slug(
    checkout: Path, slug: str
) -> None:
    target = _default_layout_target(checkout)
    flow_worktree, _ = derive_worktree_layout(str(checkout), slug)
    state_path = target.state_path_of({"slug": slug, "target_branch": "main"})
    assert state_path == slot_state_path(Path(flow_worktree) / ".holon" / "flow", slug)
    assert state_path.parent != target.flow_state_dir


@pytest.mark.parametrize(
    ("slug", "branch_segment"),
    [("plain-slug", "plain-slug"), ("two  spaces", "two-spaces"), ("dot.ted.slug", "dot-ted-slug")],
)
def test_the_intent_branch_collapses_separators_and_turns_underscores_into_dashes_unlike_the_state_file(
    slug: str, branch_segment: str
) -> None:
    assert root_intent_slug({"slug": slug}, slug) == branch_segment
    assert root_intent_slug({"slug": "under_score--x"}, "") == "under-score-x"
    assert slot_state_path(Path("flows"), "under_score--x").name == "state-under_score--x.json"


def test_the_intent_branch_keeps_a_supplied_slug_of_the_longest_accepted_length_whole() -> None:
    longest = "s" * MAX_SLUG_LENGTH
    assert root_intent_slug({"slug": longest}, longest) == longest


class _Child:
    def poll(self) -> int | None:
        return None


class _RecordingSpawn:
    def __init__(self) -> None:
        self.argvs: list[list[str]] = []

    def __call__(self, argv: Sequence[str], env: dict[str, str], stderr: IO[bytes]) -> _Child:
        self.argvs.append(list(argv))
        return _Child()


class _DefaultLayoutCards:
    def __init__(self, tmp_path: Path, checkout: Path, target: FlowTarget | None = None) -> None:
        self.checkout = checkout
        self.target = target or _default_layout_target(checkout)
        self.state_dir = tmp_path / "slot-state"
        self.records_path = self.state_dir / SLOT_RESUMES_FILE
        self._intents = tmp_path / "intents"
        self._intents.mkdir(parents=True)
        self.spawn = _RecordingSpawn()
        intent_files = functools.partial(intent_files_in, self._intents)
        self.launcher = CardFlowLauncher(self.target, intent_files, "owner/repo", self.state_dir, self.spawn)
        self.ledger = LaunchLedger(self.state_dir / LEDGER_FILE)
        budget = GitHubRequestBudget(read_json=lambda key: None, remaining_calls=lambda: 10_000)
        moves = SlotCardMoves(RecordingMover(), budget, self.ledger)
        stages = CardStages(StageLog(self.state_dir / STAGE_LOG_FILE), self.ledger, moves)
        self.resumes = SlotResumes(
            self.state_dir, stages, True, flow_state_dir=self.target.flow_state_dir, flows=self.launcher
        )
        self.placed = functools.partial(self.resumes.split_held, [_ENTRY], {_CARD: {"body": "body"}}, {}, persist=True)

    def draft(self, slug: str = "drafted-slug") -> None:
        intent = {"slug": slug, "goal": "Keep parked cards parked", "scope": ["pkg/a.py"]}
        Path(intent_files_in(self._intents, _ENTRY)[0]).write_text(json.dumps(intent), encoding="utf-8")

    def launch(self) -> Path:
        assert self.launcher.launch_card(_SLOT, _ENTRY, {}) is not None
        self.ledger.append_row(LaunchRecord(_SLOT.slot_id, _CARD, "launch_ready", LAUNCHED_OUTCOME, 1.0).to_row())
        launching = recorded_launch(self.target.flow_state_dir, _SLOT.slot_id, LAUNCHING)
        assert launching is not None
        launching.state_path.parent.mkdir(parents=True, exist_ok=True)
        return launching.state_path

    def flow_state_of(self, slug: str) -> Path:
        state_path = self.target.state_path_of({"slug": slug, "target_branch": "main"})
        state_path.parent.mkdir(parents=True, exist_ok=True)
        return state_path

    @property
    def record(self) -> ResumeRecord:
        return read_resume_records(self.records_path)[_CARD]


def _held(split: HeldSplit) -> bool:
    return split.held == (_CARD,) and split.launchable == []


def test_a_checkpoint_in_the_sibling_flow_worktree_with_no_intent_branch_holds_the_card(
    tmp_path: Path, checkout: Path
) -> None:
    cards = _DefaultLayoutCards(tmp_path, checkout)
    cards.draft()
    flow_worktree = Path(ensure_flow_worktree_off_default(str(checkout), _LAUNCH_SLUG, "main"))
    state_path = cards.launch()
    assert state_path == slot_state_path(flow_worktree / ".holon" / "flow", _LAUNCH_SLUG)
    checkpoint = checkpoint_beside(state_path)
    checkpoint.write_text("{}", encoding="utf-8")
    assert not checkpoint_beside(slot_state_path(cards.target.flow_state_dir, _LAUNCH_SLUG)).exists()
    assert "refs/heads/I-" not in checked_git(checkout, "for-each-ref", "--format=%(refname)")

    assert _held(cards.placed())
    assert (cards.record.state, cards.record.checkpoint) == (RESUME_PARKED, str(checkpoint))


def test_a_state_file_in_the_sibling_flow_worktree_holds_a_tracked_card(tmp_path: Path, checkout: Path) -> None:
    cards = _DefaultLayoutCards(tmp_path, checkout)
    cards.draft()
    state_path = cards.launch()
    state_path.write_text('{"status": "parked"}', encoding="utf-8")
    write_resume_records(cards.records_path, {_CARD: _TRACKED})
    assert _held(cards.placed())
    assert cards.record.reason == f"existing flow: state file {state_path}; no checkpoint to resume"


@pytest.mark.parametrize("slug", ["two  spaces", "dot.ted.slug", "under_score--x"])
def test_a_drafted_slug_with_spaces_dots_or_repeated_separators_is_matched_by_every_trace(
    tmp_path: Path, checkout: Path, slug: str
) -> None:
    by_checkpoint = _DefaultLayoutCards(tmp_path / "checkpoint", checkout)
    by_checkpoint.draft(slug)
    checkpoint = checkpoint_beside(by_checkpoint.flow_state_of(slug))
    checkpoint.write_text("{}", encoding="utf-8")
    assert _held(by_checkpoint.placed())
    checkpoint.unlink()

    by_state_file = _DefaultLayoutCards(tmp_path / "state-file", checkout)
    by_state_file.draft(slug)
    state_file = by_state_file.flow_state_of(slug)
    state_file.write_text("{}", encoding="utf-8")
    write_resume_records(by_state_file.records_path, {_CARD: _TRACKED})
    assert _held(by_state_file.placed())
    state_file.unlink()

    by_branch = _DefaultLayoutCards(tmp_path / "branch", checkout)
    by_branch.draft(slug)
    branch = f"refs/heads/I-9-{root_intent_slug({'slug': slug}, slug)}/_"
    checked_git(checkout, "update-ref", branch, "HEAD")
    assert _held(by_branch.placed())
    assert by_branch.record.held_branches == (branch,)


def test_releasing_a_card_held_by_its_sibling_checkpoint_queues_a_resume_from_that_checkpoint(
    tmp_path: Path, checkout: Path
) -> None:
    cards = _DefaultLayoutCards(tmp_path, checkout)
    cards.draft()
    checkpoint = checkpoint_beside(cards.launch())
    checkpoint.write_text("{}", encoding="utf-8")
    checked_git(checkout, "update-ref", f"refs/heads/I-3-{_LAUNCH_SLUG}/_", "HEAD")
    cards.placed()

    released = release_held_card(cards.records_path, _CARD)
    assert released == f"released card {_CARD} (resume queued on slot {_SLOT.slot_id})"
    assert (cards.record.state, cards.record.checkpoint) == (RESUME_QUEUED, str(checkpoint))
    assert (cards.record.set_aside_branches, checkpoint.is_file()) == ((), True)
    assert cards.launcher.launch_card(_SLOT, replace(_ENTRY, pick_class=RESUME_PICK_CLASS), {}) is not None
    launch_copy = cards.state_dir / LAUNCH_INTENTS_DIR / f"{_LAUNCH_SLUG}.json"
    assert cards.spawn.argvs[-1][:5] == ["holon", "flow", str(launch_copy), "--checkpoint", str(checkpoint)]
    assert "--amend-intent" not in cards.spawn.argvs[-1]


def test_a_branch_only_hold_is_released_without_deleting_its_branch_and_a_later_branch_holds_it_again(
    tmp_path: Path, checkout: Path
) -> None:
    cards = _DefaultLayoutCards(tmp_path, checkout)
    cards.draft()
    cards.launch()
    old_branch, new_branch = f"refs/heads/I-3-{_LAUNCH_SLUG}/_", f"refs/heads/I-4-{_LAUNCH_SLUG}/_"
    checked_git(checkout, "update-ref", old_branch, "HEAD")
    assert _held(cards.placed())

    released = release_held_card(cards.records_path, _CARD)
    assert f"set aside {old_branch};" in released
    assert cards.record.set_aside_branches == (old_branch,)
    assert cards.placed().launchable == [_ENTRY]
    assert checked_git(checkout, "for-each-ref", "--format=%(refname)", old_branch) == old_branch

    checked_git(checkout, "update-ref", new_branch, "HEAD")
    assert _held(cards.placed())
    assert (cards.record.held_branches, cards.record.set_aside_branches) == ((new_branch,), (old_branch,))


def test_an_explicit_flow_state_dir_is_still_where_the_lookup_reads(tmp_path: Path, checkout: Path) -> None:
    args = argparse.Namespace(target_worktree=str(checkout), flow_state_dir=str(tmp_path / "flows"))
    target = FlowTarget(checkout, flow_state_dir(args), functools.partial(launched_state_path, args))
    cards = _DefaultLayoutCards(tmp_path, checkout, target)
    cards.draft()
    state_path = cards.launch()
    assert state_path == slot_state_path((tmp_path / "flows").resolve(), _LAUNCH_SLUG)
    checkpoint_beside(state_path).write_text("{}", encoding="utf-8")
    assert _held(cards.placed())
    assert cards.record.checkpoint == str(checkpoint_beside(state_path))


def test_a_release_of_a_hold_that_also_rests_on_a_state_file_sets_no_branch_aside(
    tmp_path: Path, checkout: Path
) -> None:
    cards = _DefaultLayoutCards(tmp_path, checkout)
    cards.draft()
    cards.launch().write_text('{"status": "parked"}', encoding="utf-8")
    write_resume_records(cards.records_path, {_CARD: _TRACKED})
    checked_git(checkout, "update-ref", f"refs/heads/I-3-{_LAUNCH_SLUG}/_", "HEAD")
    assert _held(cards.placed())
    assert cards.record.held_branches == ()

    release_held_card(cards.records_path, _CARD)
    assert (cards.record.state, cards.record.set_aside_branches) == (RESUME_IDLE, ())
    assert _held(cards.placed())


def test_a_flow_launched_after_a_branch_only_release_keeps_the_branch_aside_when_it_halts(
    tmp_path: Path, checkout: Path
) -> None:
    cards = _DefaultLayoutCards(tmp_path, checkout)
    cards.draft()
    cards.launch()
    old_branch = f"refs/heads/I-3-{_LAUNCH_SLUG}/_"
    checked_git(checkout, "update-ref", old_branch, "HEAD")
    cards.placed()
    release_held_card(cards.records_path, _CARD)

    assert cards.resumes.halted(_SLOT.slot_id, _SLOT, _ENTRY, "stage failed", 2.0)
    assert (cards.record.state, cards.record.set_aside_branches) == (RESUME_QUEUED, (old_branch,))
    cards.resumes.flow_held(_ENTRY, _SLOT.slot_id, "flow parked")
    assert (cards.record.state, cards.record.set_aside_branches) == (RESUME_PARKED, (old_branch,))


def test_a_release_that_lands_between_a_pass_read_and_its_write_survives(tmp_path: Path) -> None:
    records_path = tmp_path / SLOT_RESUMES_FILE
    passing = ResumeRecord("slot-1", (), 2, "halted", RESUME_PARKED, "halted", fingerprint="content-v1:old")
    releasing = replace(passing, slot_id="slot-2", checkpoint=str(tmp_path / "checkpoint-slot-2-c43.json"))
    write_resume_records(records_path, {"42": passing, "43": releasing})
    pass_has_read = threading.Event()

    def fingerprint_after_the_read(entry: WorkEntry) -> str:
        pass_has_read.set()
        time.sleep(0.3)
        return HOLD_FINGERPRINT_FORM + "recorded"

    inputs = HoldInputs(fingerprint_after_the_read, lambda entry, earlier: None)
    scheduling = threading.Thread(
        target=split_held_cards, args=(records_path, [_ENTRY], inputs), kwargs={"persist": True}
    )
    release = threading.Thread(target=release_held_card, args=(records_path, "43"))
    scheduling.start()
    assert pass_has_read.wait(timeout=10)
    release.start()
    for worker in (scheduling, release):
        worker.join(timeout=10)
    assert not scheduling.is_alive() and not release.is_alive()
    records = read_resume_records(records_path)
    assert (records["42"].fingerprint, records["43"].state) == (HOLD_FINGERPRINT_FORM + "recorded", RESUME_QUEUED)
