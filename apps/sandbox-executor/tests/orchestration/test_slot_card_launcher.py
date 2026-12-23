from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.orchestration.flow_exit import confirm_launching, flow_state_path, record_launching
from sandbox_executor.orchestration.slot_card_launcher import (
    CardFlowLauncher,
    CardLauncher,
    FlowTarget,
    card_flow_slug,
    start_child,
    survived_launch,
)
from sandbox_executor.orchestration.slot_launcher import LaunchedChild, SubprocessLauncher
from sandbox_executor.orchestration.static_launch_check import MAX_SLUG_LENGTH
from sandbox_executor.orchestration.work_queue import WorkEntry
from sandbox_executor.ref_names import root_intent_slug
from tests.orchestration.slot_rigs import SLOT_A

_ENTRY = WorkEntry(entry_id="42", pick_class="launch_ready")
_SLOT = replace(SLOT_A, slot_id="slot-1", agent="agent-1", model="model-1")
_FORBIDDEN_FLAGS = ("--skip-review", "--skip-preflight", "--allow-overlap")


class _Child:
    def __init__(self, polls: Sequence[int | None]) -> None:
        self._polls = list(polls)

    def poll(self) -> int | None:
        return self._polls.pop(0) if len(self._polls) > 1 else self._polls[0]


class _Spawn:
    def __init__(self, polls: Sequence[int | None] = (None,)) -> None:
        self.polls = polls
        self.calls: list[tuple[list[str], dict[str, str]]] = []

    def __call__(self, argv: Sequence[str], env: dict[str, str]) -> _Child:
        self.calls.append((list(argv), env))
        return _Child(self.polls)


def _flow_target(tmp_path: Path) -> FlowTarget:
    def state_path_of(intent: dict[str, Any]) -> Path:
        return tmp_path / "flows" / f"state-{intent['slug']}.json"

    return FlowTarget(tmp_path / "worktree", tmp_path / "flow-state", state_path_of)


def _launcher(tmp_path: Path, spawn: _Spawn) -> CardFlowLauncher:
    intent_dir = tmp_path / "intents"
    intent_dir.mkdir(exist_ok=True)

    def intent_files(entry: WorkEntry) -> tuple[str, str]:
        return str(intent_dir / f"intent-{entry.entry_id}.json"), str(intent_dir / f"coverage-{entry.entry_id}.json")

    return CardFlowLauncher(_flow_target(tmp_path), intent_files, "owner/repo", tmp_path / "state", spawn)


def _write_intent(tmp_path: Path) -> dict[str, object]:
    intent = {"slug": "card-slug", "goal": "Do the work", "scope": ["pkg/a.py"]}
    (tmp_path / "intents").mkdir(exist_ok=True)
    (tmp_path / "intents" / "intent-42.json").write_text(json.dumps(intent), encoding="utf-8")
    return intent


def test_the_flow_argv_launches_the_card_intent_copy_on_the_slot_agent_and_model(tmp_path: Path) -> None:
    _write_intent(tmp_path)
    spawn = _Spawn()
    child = _launcher(tmp_path, spawn).launch_card(_SLOT, _ENTRY, {"PATH": "/bin"})
    assert child is not None
    ((argv, env),) = spawn.calls
    assert argv == [
        "holon",
        "flow",
        str(tmp_path / "state" / "launch-intents" / "slot-1-c42.json"),
        "--issue",
        "owner/repo#42",
        "--coverage",
        str(tmp_path / "intents" / "coverage-42.json"),
        "--agent",
        "agent-1",
        "--model",
        "model-1",
        "--target-worktree",
        str(tmp_path / "worktree"),
    ]
    assert env == {"PATH": "/bin"}
    assert not set(argv) & set(_FORBIDDEN_FLAGS)


def test_the_launch_copy_replaces_only_the_slug_inside_the_state_dir(tmp_path: Path) -> None:
    intent = _write_intent(tmp_path)
    spawn = _Spawn()
    _launcher(tmp_path, spawn).launch_card(_SLOT, _ENTRY, {})
    copy_path = Path(spawn.calls[0][0][2])
    assert copy_path.resolve().is_relative_to(tmp_path.resolve())
    assert json.loads(copy_path.read_text(encoding="utf-8")) == {**intent, "slug": "slot-1-c42"}


def test_a_slot_id_longer_than_a_slug_launches_with_a_shortened_slug(tmp_path: Path) -> None:
    _write_intent(tmp_path)
    spawn = _Spawn()
    long_slot = replace(_SLOT, slot_id="s" * (MAX_SLUG_LENGTH + 1))
    assert _launcher(tmp_path, spawn).launch_card(long_slot, _ENTRY, {}) is not None
    launched_intent = json.loads(Path(spawn.calls[0][0][2]).read_text(encoding="utf-8"))
    assert len(launched_intent["slug"]) <= MAX_SLUG_LENGTH


def test_two_cards_on_a_slot_id_as_long_as_a_slug_get_different_slugs() -> None:
    slot_id = "s" * MAX_SLUG_LENGTH
    assert card_flow_slug(slot_id, "42") != card_flow_slug(slot_id, "43")


def test_slot_ids_the_engine_would_normalise_alike_get_different_slugs() -> None:
    assert card_flow_slug("Slot.A", "42") != card_flow_slug("slot-a", "42")


@pytest.mark.parametrize("slot_id", ["slot-1", "Slot.A", "slot_1", "-", "a--b", "s" * 32, f"{'s' * 22}-tail-of-slot"])
def test_a_card_flow_slug_is_stable_and_already_normalised(slot_id: str) -> None:
    slug = card_flow_slug(slot_id, "42")
    assert root_intent_slug({"slug": slug}, "") == slug
    assert card_flow_slug(slot_id, "42") == slug


def _launch_survives(tmp_path: Path, launcher: CardFlowLauncher) -> bool:
    def start() -> LaunchedChild | None:
        return start_child(launcher, _SLOT, _ENTRY, {})

    return survived_launch(start, tmp_path / "flow-state", _SLOT.slot_id, lambda: None)


def _confirm_previous_launch(tmp_path: Path) -> Path:
    previous = tmp_path / "flows" / "state-slot-1-c41.json"
    record_launching(tmp_path / "flow-state", _SLOT.slot_id, previous)
    confirm_launching(tmp_path / "flow-state", _SLOT.slot_id)
    return previous


def test_a_surviving_launch_records_the_state_file_of_its_own_card(tmp_path: Path) -> None:
    _write_intent(tmp_path)
    _confirm_previous_launch(tmp_path)
    assert _launch_survives(tmp_path, _launcher(tmp_path, _Spawn()))
    assert flow_state_path(tmp_path / "flow-state", "slot-1") == tmp_path / "flows" / "state-slot-1-c42.json"


def test_a_launch_that_dies_keeps_the_previous_launch_record(tmp_path: Path) -> None:
    _write_intent(tmp_path)
    previous = _confirm_previous_launch(tmp_path)
    assert not _launch_survives(tmp_path, _launcher(tmp_path, _Spawn(polls=(1,))))
    assert flow_state_path(tmp_path / "flow-state", "slot-1") == previous


def test_a_missing_intent_is_never_launched(tmp_path: Path) -> None:
    spawn = _Spawn()
    assert _launcher(tmp_path, spawn).launch_card(_SLOT, _ENTRY, {}) is None
    assert spawn.calls == []


def test_a_spawn_failure_is_no_launch_and_keeps_the_previous_launch_record(tmp_path: Path) -> None:
    _write_intent(tmp_path)
    previous = _confirm_previous_launch(tmp_path)

    def failing(argv: Sequence[str], env: dict[str, str]) -> _Child:
        raise FileNotFoundError("holon")

    launcher = CardFlowLauncher(
        _flow_target(tmp_path),
        lambda entry: (str(tmp_path / "intents" / "intent-42.json"), "c"),
        "o/r",
        tmp_path,
        failing,
    )
    assert not _launch_survives(tmp_path, launcher)
    assert flow_state_path(tmp_path / "flow-state", "slot-1") == previous
    assert launcher.reap() == {}


def test_reap_reports_exit_codes_like_the_subprocess_launcher(tmp_path: Path) -> None:
    _write_intent(tmp_path)
    launcher = _launcher(tmp_path, _Spawn(polls=(None, 3)))
    launcher.launch_card(_SLOT, _ENTRY, {})
    assert launcher.reap() == {}
    assert launcher.reap() == {"slot-1": 3}
    assert launcher.reap() == {}
    assert isinstance(launcher, SubprocessLauncher)
    assert isinstance(launcher, CardLauncher)
    assert not isinstance(SubprocessLauncher(), CardLauncher)
