from __future__ import annotations

import argparse
import functools
import json
import os
import subprocess
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO

import pytest
from sandbox_executor.cli.commands._flow_terminal import state_file_path
from sandbox_executor.cli.commands.watch_slots_cards import flow_state_dir, launched_state_path
from sandbox_executor.cli.commands.watch_slots_stages import intent_files_in
from sandbox_executor.git_flow_worktrees import derive_worktree_layout, ensure_flow_worktree_off_default
from sandbox_executor.orchestration.flow_exit import flow_state_path, read_flow_state, slot_state_path
from sandbox_executor.orchestration.host_limits import HostReading
from sandbox_executor.orchestration.slot_card_launcher import CardFlowLauncher, FlowTarget
from sandbox_executor.orchestration.slot_keeper import DEFAULT_LEASE_TTL_SECONDS
from sandbox_executor.orchestration.slot_launcher import LaunchedChild
from sandbox_executor.orchestration.slot_orchestrator import OrchestratorSeams, SlotOrchestrator
from sandbox_executor.orchestration.slot_resume_parking import checkpoint_beside, release_held_card
from sandbox_executor.orchestration.slot_resume_records import SLOT_RESUMES_FILE
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.work_queue import WorkEntry
from tests.orchestration.slot_rigs import RecordingMover, SlotRig
from tests.worktree_repo_templates import build_checkout_behind_origin, copy_of

_LONG_AGO_NS = 1_000_000_000


@dataclass
class _FlowProcess:
    slug: str
    exit_code: int | None = None

    def poll(self) -> int | None:
        return self.exit_code


class _FlowSpawn:
    def __init__(self) -> None:
        self.flows: list[_FlowProcess] = []
        self.next_exit_code: int | None = None

    def __call__(self, argv: Sequence[str], env: dict[str, str], stderr: IO[bytes]) -> _FlowProcess:
        launched_intent = json.loads(Path(argv[2]).read_text(encoding="utf-8"))
        flow = _FlowProcess(launched_intent["slug"], self.next_exit_code)
        self.flows.append(flow)
        return flow


class _CardlessLaunchRecorder(CardFlowLauncher):
    cardless_launches = 0

    def launch(self, row: SlotRow, child_env: dict[str, str]) -> LaunchedChild:
        self.cardless_launches += 1
        return LaunchedChild(poll=lambda: None)


class _WatchedCheckout(SlotRig):
    def __init__(self, tmp_path: Path, checkout: Path, slots: Sequence[str] = ("slot-1",)) -> None:
        super().__init__(tmp_path, [], slots)
        self.checkout = checkout
        self.args = argparse.Namespace(target_worktree=str(checkout), flow_state_dir=None)
        self.flow_state_dir = flow_state_dir(self.args)
        self.spawn = _FlowSpawn()
        self.mover = RecordingMover()
        self.elapsed_seconds = 0.0
        self._intents = tmp_path / "intents"
        self._intents.mkdir()
        self.restart()

    def restart(self) -> None:
        target = FlowTarget(self.checkout, self.flow_state_dir, functools.partial(launched_state_path, self.args))
        intent_files = functools.partial(intent_files_in, self._intents)
        self.launcher = _CardlessLaunchRecorder(target, intent_files, "owner/repo", self.state_dir, self.spawn)
        seams = OrchestratorSeams(
            launcher=self.launcher,
            now=lambda: time.time() + self.elapsed_seconds,
            sleep=lambda seconds: None,
            host_probe=lambda: HostReading(cpu_load=0.5, free_memory_mb=8_192.0),
            read_open_pr_files=lambda: frozenset(),
            read_intent_cards=lambda: tuple(self.cards),
            card_mover=self.mover,
            flow_state_dir=self.flow_state_dir,
        )
        self._orchestrator = SlotOrchestrator(
            slot_table_path=self.table,
            state_dir=self.state_dir,
            lease_dir=self.lease_dir,
            grace_seconds=0.0,
            seams=seams,
        )

    def slot_states_after_pass(self, *ready_cards: str) -> dict[str, str]:
        self.cards[:] = [{"entry_id": card, "files": [], "launch_ready": True} for card in ready_cards]
        for card in ready_cards:
            intent_path, _ = intent_files_in(self._intents, WorkEntry(card, "launch_ready"))
            Path(intent_path).write_text(json.dumps({"slug": "drafted-slug"}), encoding="utf-8")
        slots = self._orchestrator.run_pass()["slots"]
        assert isinstance(slots, list)
        return {slot["slot_id"]: slot["state"] for slot in slots}

    def flow_worktree_and_state_file(self, slug: str) -> tuple[Path, Path]:
        worktree, _ = derive_worktree_layout(str(self.checkout), slug)
        return Path(worktree), Path(state_file_path(worktree, slug))

    def flow_writes_state(self, slug: str, status: str) -> Path:
        worktree = ensure_flow_worktree_off_default(str(self.checkout), slug, "main")
        written = Path(state_file_path(worktree, slug))
        written.parent.mkdir(parents=True, exist_ok=True)
        written.write_text(json.dumps({"status": status, "slug": slug}), encoding="utf-8")
        return written

    def remove_flow_worktree(self, slug: str) -> None:
        flow_worktree, _ = self.flow_worktree_and_state_file(slug)
        subprocess.run(["git", "worktree", "remove", "--force", str(flow_worktree)], cwd=self.checkout, check=True)
        assert not flow_worktree.exists()


@pytest.fixture
def checkout(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = copy_of(tmp_path_factory, tmp_path / "git", "default-branch-checkout", build_checkout_behind_origin)
    return root / "checkout"


def test_every_slot_reads_the_state_file_its_own_flow_wrote(tmp_path: Path, checkout: Path) -> None:
    watched = _WatchedCheckout(tmp_path, checkout, slots=("slot-1", "slot-2"))
    assert watched.slot_states_after_pass("41", "42") == {"slot-1": "running", "slot-2": "running"}
    first, second = (flow.slug for flow in watched.spawn.flows)

    first_state = watched.flow_writes_state(first, "parked")
    assert flow_state_path(watched.flow_state_dir, "slot-1") == first_state
    assert watched.slot_states_after_pass() == {"slot-1": "open", "slot-2": "running"}

    second_state = watched.flow_writes_state(second, "parked")
    assert flow_state_path(watched.flow_state_dir, "slot-2") == second_state
    assert read_flow_state(watched.flow_state_dir, "slot-2") == {"status": "parked", "slug": second}
    assert watched.slot_states_after_pass() == {"slot-1": "open", "slot-2": "open"}


def test_two_successive_cards_on_one_slot_share_no_slug_worktree_or_state_file(tmp_path: Path, checkout: Path) -> None:
    watched = _WatchedCheckout(tmp_path, checkout)
    watched.slot_states_after_pass("41")
    first_state = watched.flow_writes_state(watched.spawn.flows[0].slug, "parked")
    first_content = first_state.read_text(encoding="utf-8")

    assert watched.slot_states_after_pass("42") == {"slot-1": "running"}
    first, second = (flow.slug for flow in watched.spawn.flows)
    second_state = watched.flow_writes_state(second, "parked")
    assert first != second
    first_worktree, expected_first_state = watched.flow_worktree_and_state_file(first)
    second_worktree, expected_second_state = watched.flow_worktree_and_state_file(second)
    assert first_worktree != second_worktree
    assert (first_state, second_state) == (expected_first_state, expected_second_state)
    assert first_state != second_state
    assert first_state.read_text(encoding="utf-8") == first_content

    assert watched.slot_states_after_pass() == {"slot-1": "open"}
    assert watched.mover.calls == [("41", "In progress"), ("41", "Ready"), ("42", "In progress"), ("42", "Ready")]


def test_a_restarted_watch_settles_a_flow_that_finished_in_between(tmp_path: Path, checkout: Path) -> None:
    watched = _WatchedCheckout(tmp_path, checkout)
    watched.slot_states_after_pass("42")
    watched.restart()
    assert watched.slot_states_after_pass() == {"slot-1": "running"}

    watched.flow_writes_state(watched.spawn.flows[0].slug, "parked")
    watched.restart()
    assert watched.slot_states_after_pass() == {"slot-1": "open"}
    assert watched.mover.calls == [("42", "In progress"), ("42", "Ready")]


def test_a_state_file_of_an_earlier_launch_is_not_the_result_of_the_new_one(tmp_path: Path, checkout: Path) -> None:
    watched = _WatchedCheckout(tmp_path, checkout)
    watched.slot_states_after_pass("42")
    slug = watched.spawn.flows[0].slug
    stale_state = watched.flow_writes_state(slug, "parked")
    checkpoint_beside(stale_state).write_text("{}", encoding="utf-8")
    os.utime(stale_state, ns=(_LONG_AGO_NS, _LONG_AGO_NS))
    assert watched.slot_states_after_pass("42") == {"slot-1": "open"}
    assert "resume queued" in release_held_card(watched.state_dir / SLOT_RESUMES_FILE, "42")

    assert watched.slot_states_after_pass("42") == {"slot-1": "running"}
    assert [flow.slug for flow in watched.spawn.flows] == [slug, slug]
    assert watched.slot_states_after_pass() == {"slot-1": "running"}

    watched.flow_writes_state(slug, "parked")
    assert watched.slot_states_after_pass() == {"slot-1": "open"}


def test_a_flow_that_exits_without_state_is_parked_and_leaves_its_worktree_path_free(
    tmp_path: Path, checkout: Path
) -> None:
    watched = _WatchedCheckout(tmp_path, checkout)
    watched.slot_states_after_pass("42")
    flow = watched.spawn.flows[0]
    flow.exit_code = 1

    assert watched.slot_states_after_pass() == {"slot-1": "open"}
    assert watched.mover.calls[-1] == ("42", "Ready")
    parked_state = json.loads(slot_state_path(watched.flow_state_dir, "slot-1").read_text(encoding="utf-8"))
    assert (parked_state["status"], parked_state["exit_code"]) == ("parked", 1)
    flow_worktree, flow_state_file = watched.flow_worktree_and_state_file(flow.slug)
    assert not flow_worktree.exists()
    assert watched.slot_states_after_pass() == {"slot-1": "open"}

    assert watched.flow_writes_state(flow.slug, "ready") == flow_state_file


def test_a_failed_launch_leaves_the_finished_card_before_it_settled(tmp_path: Path, checkout: Path) -> None:
    watched = _WatchedCheckout(tmp_path, checkout)
    watched.slot_states_after_pass("41")
    finished_state = watched.flow_writes_state(watched.spawn.flows[0].slug, "parked")
    watched.slot_states_after_pass()
    settled_moves = list(watched.mover.calls)

    watched.spawn.next_exit_code = 1
    assert watched.slot_states_after_pass("42") == {"slot-1": "open"}
    assert len(watched.spawn.flows) == 2
    assert flow_state_path(watched.flow_state_dir, "slot-1") == finished_state
    assert watched.slot_states_after_pass() == {"slot-1": "open"}
    assert watched.mover.calls == settled_moves


def test_a_launch_without_a_card_reads_the_plain_slot_state_again(tmp_path: Path, checkout: Path) -> None:
    watched = _WatchedCheckout(tmp_path, checkout)
    watched.slot_states_after_pass("42")
    watched.flow_writes_state(watched.spawn.flows[0].slug, "ready")

    assert watched.slot_states_after_pass() == {"slot-1": "running"}
    assert watched.launcher.cardless_launches == 1
    plain_state = slot_state_path(watched.flow_state_dir, "slot-1")
    assert flow_state_path(watched.flow_state_dir, "slot-1") == plain_state

    assert watched.slot_states_after_pass() == {"slot-1": "running"}
    assert watched.launcher.cardless_launches == 1

    plain_state.write_text(json.dumps({"status": "parked"}), encoding="utf-8")
    assert watched.slot_states_after_pass() == {"slot-1": "open"}


def test_a_settled_slot_stays_open_for_the_next_card_after_its_flow_worktree_is_removed(
    tmp_path: Path, checkout: Path
) -> None:
    watched = _WatchedCheckout(tmp_path, checkout)
    watched.slot_states_after_pass("41")
    slug = watched.spawn.flows[0].slug
    watched.flow_writes_state(slug, "parked")
    watched.slot_states_after_pass()
    settled_moves = list(watched.mover.calls)

    watched.remove_flow_worktree(slug)
    watched.restart()
    assert watched.slot_states_after_pass() == {"slot-1": "open"}
    assert watched.mover.calls == settled_moves

    assert watched.slot_states_after_pass("42") == {"slot-1": "running"}
    assert [flow.slug for flow in watched.spawn.flows] == [slug, "slot-1-c42"]


def test_a_restarted_watch_settles_a_flow_that_outlived_its_slot_lease_exactly_once(
    tmp_path: Path, checkout: Path
) -> None:
    watched = _WatchedCheckout(tmp_path, checkout)
    watched.slot_states_after_pass("41")
    slug = watched.spawn.flows[0].slug
    watched.elapsed_seconds = DEFAULT_LEASE_TTL_SECONDS + 1
    watched.flow_writes_state(slug, "parked")

    watched.restart()
    assert watched.slot_states_after_pass() == {"slot-1": "open"}
    settled_moves = [("41", "In progress"), ("41", "Ready")]
    assert watched.mover.calls == settled_moves

    watched.remove_flow_worktree(slug)
    watched.restart()
    assert watched.slot_states_after_pass() == {"slot-1": "open"}
    assert watched.mover.calls == settled_moves
    assert watched.slot_states_after_pass("42") == {"slot-1": "running"}
