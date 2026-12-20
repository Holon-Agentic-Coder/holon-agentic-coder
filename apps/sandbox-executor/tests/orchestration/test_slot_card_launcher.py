from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

from sandbox_executor.orchestration.slot_card_launcher import CardFlowLauncher, CardLauncher
from sandbox_executor.orchestration.slot_launcher import SubprocessLauncher
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.work_queue import WorkEntry

_ENTRY = WorkEntry(entry_id="42", pick_class="launch_ready")
_FORBIDDEN_FLAGS = ("--skip-review", "--skip-preflight", "--allow-overlap")


def _row(slot_id: str = "slot-1") -> SlotRow:
    return SlotRow(
        slot_id=slot_id, agent="agent-1", model="model-1", runner_class="local", env_var_names=(), enabled=True
    )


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


def _launcher(tmp_path: Path, spawn: _Spawn) -> CardFlowLauncher:
    intent_dir = tmp_path / "intents"
    intent_dir.mkdir(exist_ok=True)

    def intent_files(entry: WorkEntry) -> tuple[str, str]:
        return str(intent_dir / f"intent-{entry.entry_id}.json"), str(intent_dir / f"coverage-{entry.entry_id}.json")

    return CardFlowLauncher(tmp_path / "worktree", intent_files, "owner/repo", tmp_path / "state", spawn)


def _write_intent(tmp_path: Path) -> dict[str, object]:
    intent = {"slug": "card-slug", "goal": "Do the work", "scope": ["pkg/a.py"]}
    (tmp_path / "intents").mkdir(exist_ok=True)
    (tmp_path / "intents" / "intent-42.json").write_text(json.dumps(intent), encoding="utf-8")
    return intent


def test_the_flow_argv_launches_the_card_intent_copy_on_the_slot_agent_and_model(tmp_path: Path) -> None:
    _write_intent(tmp_path)
    spawn = _Spawn()
    child = _launcher(tmp_path, spawn).launch_card(_row(), _ENTRY, {"PATH": "/bin"})
    assert child is not None
    ((argv, env),) = spawn.calls
    assert argv == [
        "holon",
        "flow",
        str(tmp_path / "state" / "launch-intents" / "slot-1.json"),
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
    _launcher(tmp_path, spawn).launch_card(_row(), _ENTRY, {})
    copy_path = Path(spawn.calls[0][0][2])
    assert copy_path.resolve().is_relative_to(tmp_path.resolve())
    assert json.loads(copy_path.read_text(encoding="utf-8")) == {**intent, "slug": "slot-1"}


def test_a_slot_id_longer_than_a_slug_is_never_launched(tmp_path: Path) -> None:
    _write_intent(tmp_path)
    spawn = _Spawn()
    assert _launcher(tmp_path, spawn).launch_card(_row("s" * 33), _ENTRY, {}) is None
    assert spawn.calls == []
    assert _launcher(tmp_path, spawn).launch_card(_row("s" * 32), _ENTRY, {}) is not None


def test_a_missing_intent_is_never_launched(tmp_path: Path) -> None:
    spawn = _Spawn()
    assert _launcher(tmp_path, spawn).launch_card(_row(), _ENTRY, {}) is None
    assert spawn.calls == []


def test_a_spawn_failure_is_no_launch(tmp_path: Path) -> None:
    _write_intent(tmp_path)

    def failing(argv: Sequence[str], env: dict[str, str]) -> _Child:
        raise FileNotFoundError("holon")

    launcher = CardFlowLauncher(
        tmp_path, lambda entry: (str(tmp_path / "intents" / "intent-42.json"), "c"), "o/r", tmp_path, failing
    )
    assert launcher.launch_card(_row(), _ENTRY, {}) is None
    assert launcher.reap() == {}


def test_reap_reports_exit_codes_like_the_subprocess_launcher(tmp_path: Path) -> None:
    _write_intent(tmp_path)
    launcher = _launcher(tmp_path, _Spawn(polls=(None, 3)))
    launcher.launch_card(_row(), _ENTRY, {})
    assert launcher.reap() == {}
    assert launcher.reap() == {"slot-1": 3}
    assert launcher.reap() == {}
    assert isinstance(launcher, SubprocessLauncher)
    assert isinstance(launcher, CardLauncher)
    assert not isinstance(SubprocessLauncher(), CardLauncher)
