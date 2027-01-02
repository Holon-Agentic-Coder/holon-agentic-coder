from __future__ import annotations

import functools
import json
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import IO, Any

import pytest
from sandbox_executor.cli import build_parser
from sandbox_executor.cli.commands._flow_amend import apply_intent_amendment, reject_stray_amend_intent
from sandbox_executor.flow.checkpoint import load_checkpoint, save_checkpoint
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.stages.flow_start_record import _checkpoint_key, _write_flow_start_record
from sandbox_executor.flow.stages.intent import IntentStage
from sandbox_executor.orchestration.flow_exit import (
    LAUNCHING,
    LaunchedFlowState,
    confirm_launching,
    flow_state_path,
    record_launching,
    recorded_launch,
)
from sandbox_executor.orchestration.slot_card_flows import CardFlowFinder
from sandbox_executor.orchestration.slot_card_launcher import (
    CardFlowLauncher,
    CardLauncher,
    FlowTarget,
    card_flow_slug,
    newest_launch_capture,
    start_child,
    survived_launch,
)
from sandbox_executor.orchestration.slot_launcher import SubprocessLauncher
from sandbox_executor.orchestration.slot_resume_parking import launch_copy_with_amended_intent
from sandbox_executor.orchestration.slot_resume_records import (
    RESUME_QUEUED,
    SLOT_RESUMES_FILE,
    ResumeRecord,
    write_resume_records,
)
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.static_launch_check import MAX_SLUG_LENGTH
from sandbox_executor.orchestration.work_queue import RESUME_PICK_CLASS, WorkEntry
from sandbox_executor.ref_names import root_intent_slug
from tests.flow.test_flow_start_record import UNREADABLE_RECORDS
from tests.orchestration.slot_rigs import SLOT_A
from tests.process_helpers import checked_git

_ENTRY = WorkEntry(entry_id="42", pick_class="launch_ready")
_SLOT = replace(SLOT_A, slot_id="slot-1", agent="agent-1", model="model-1")
_RESUME = replace(_ENTRY, pick_class=RESUME_PICK_CLASS)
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
        self.child_stderr: list[bytes] = []

    def __call__(self, argv: Sequence[str], env: dict[str, str], stderr: IO[bytes]) -> _Child:
        self.calls.append((list(argv), env))
        if self.child_stderr:
            stderr.write(self.child_stderr.pop(0))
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


def _write_intent(tmp_path: Path, **named: str) -> dict[str, object]:
    intent = {"slug": "card-slug", "goal": "Do the work", "scope": ["pkg/a.py"], **named}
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


def test_the_launch_copy_replaces_the_slug_and_names_the_target_branch_inside_the_state_dir(tmp_path: Path) -> None:
    intent = _write_intent(tmp_path)
    spawn = _Spawn()
    _launcher(tmp_path, spawn).launch_card(_SLOT, _ENTRY, {})
    copy_path = Path(spawn.calls[0][0][2])
    assert copy_path.resolve().is_relative_to(tmp_path.resolve())
    launch_copy = json.loads(copy_path.read_text(encoding="utf-8"))
    assert launch_copy == {**intent, "slug": "slot-1-c42", "target_branch": "main"}


def test_the_launch_copy_preserves_an_explicit_title_unchanged(tmp_path: Path) -> None:
    _write_intent(tmp_path, title="  Keep Explicit Title  ", description="Fallback description")
    spawn = _Spawn()
    _launcher(tmp_path, spawn).launch_card(_SLOT, _ENTRY, {})
    launch_copy = json.loads(Path(spawn.calls[0][0][2]).read_text(encoding="utf-8"))
    assert launch_copy["title"] == "  Keep Explicit Title  "


@pytest.mark.parametrize(
    ("named", "expected_title"),
    [
        ({"description": "First line\nSecond line"}, "First line"),
        ({"title": "", "description": "\n  Padded summary  \nMore details"}, "Padded summary"),
        ({"title": "   \t\n ", "description": "  From description  "}, "From description"),
    ],
)
def test_the_launch_copy_falls_back_to_the_first_non_empty_description_line(
    tmp_path: Path, named: dict[str, str], expected_title: str
) -> None:
    _write_intent(tmp_path, **named)
    spawn = _Spawn()
    _launcher(tmp_path, spawn).launch_card(_SLOT, _ENTRY, {})
    launch_copy = json.loads(Path(spawn.calls[0][0][2]).read_text(encoding="utf-8"))
    assert launch_copy["title"] == expected_title


@pytest.mark.parametrize(
    "named",
    [
        {},
        {"title": "", "description": ""},
        {"title": "   \n\t ", "description": "  \n  "},
        {"description": "   "},
    ],
)
def test_the_launch_copy_omits_title_when_title_and_description_are_blank(
    tmp_path: Path, named: dict[str, str]
) -> None:
    _write_intent(tmp_path, **named)
    spawn = _Spawn()
    _launcher(tmp_path, spawn).launch_card(_SLOT, _ENTRY, {})
    launch_copy = json.loads(Path(spawn.calls[0][0][2]).read_text(encoding="utf-8"))
    assert "title" not in launch_copy


@pytest.mark.parametrize("named", [{}, {"target_branch": "release"}], ids=["no_target_branch", "target_branch"])
def test_the_engine_accepts_a_launch_copy_on_a_resume_from_its_own_checkpoint(
    tmp_path: Path, named: dict[str, str]
) -> None:
    _write_intent(tmp_path, **named)
    spawn = _Spawn()
    _launcher(tmp_path, spawn).launch_card(_SLOT, _ENTRY, {})
    launch_copy = spawn.calls[0][0][2]
    launched_intent = json.loads(Path(launch_copy).read_text(encoding="utf-8"))
    flow = FlowContext(intent_data=launched_intent, agent=SLOT_A.agent, model=SLOT_A.model)
    assert IntentStage(flow, "", dict(launched_intent)).resolve_branch() is None
    assert flow.intent_data["target_branch"] == named.get("target_branch", "main")
    checkpoint = save_checkpoint(flow, str(tmp_path / "checkpoint-slot-1-c42.json"))
    resume = build_parser().parse_args(["flow", launch_copy, "--checkpoint", checkpoint])
    apply_intent_amendment(resume, load_checkpoint(checkpoint).context, checkpoint)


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
    start = functools.partial(start_child, launcher, _SLOT, _ENTRY, {})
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

    def failing(argv: Sequence[str], env: dict[str, str], stderr: IO[bytes]) -> _Child:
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


def test_each_card_launch_writes_the_child_stderr_to_its_own_capture_file(tmp_path: Path) -> None:
    _write_intent(tmp_path)
    spawn = _Spawn()
    spawn.child_stderr = [b"first refusal\n", b"second refusal\n"]
    launcher = _launcher(tmp_path, spawn)
    launcher.launch_card(_SLOT, _ENTRY, {})
    launcher.launch_card(_SLOT, _ENTRY, {})
    captures = tmp_path / "state" / "launch-stderr"
    assert {capture.name: capture.read_bytes() for capture in captures.iterdir()} == {
        "slot-1-c42.1.log": b"first refusal\n",
        "slot-1-c42.2.log": b"second refusal\n",
    }
    assert newest_launch_capture(tmp_path / "state", "slot-1", "42") == captures / "slot-1-c42.2.log"


def test_the_newest_capture_is_the_highest_number_not_the_last_name(tmp_path: Path) -> None:
    captures = tmp_path / "state" / "launch-stderr"
    captures.mkdir(parents=True)
    for name in ("slot-1-c42.9.log", "slot-1-c42.10.log", "slot-1-c42.eleven.log", "slot-1-c42.12.log.tmp"):
        (captures / name).write_bytes(b"")
    assert newest_launch_capture(tmp_path / "state", "slot-1", "42") == captures / "slot-1-c42.10.log"
    _write_intent(tmp_path)
    _launcher(tmp_path, _Spawn()).launch_card(_SLOT, _ENTRY, {})
    assert newest_launch_capture(tmp_path / "state", "slot-1", "42") == captures / "slot-1-c42.11.log"


def test_an_unreadable_intent_leaves_an_empty_newest_capture(tmp_path: Path) -> None:
    spawn = _Spawn()
    assert _launcher(tmp_path, spawn).launch_card(_SLOT, _ENTRY, {}) is None
    newest = newest_launch_capture(tmp_path / "state", "slot-1", "42")
    assert newest is not None
    assert newest.read_bytes() == b""
    assert spawn.calls == []


def test_a_card_never_launched_has_no_capture(tmp_path: Path) -> None:
    assert newest_launch_capture(tmp_path / "state", "slot-1", "42") is None
    _write_intent(tmp_path)
    _launcher(tmp_path, _Spawn()).launch_card(_SLOT, _ENTRY, {})
    assert newest_launch_capture(tmp_path / "state", "slot-1", "4") is None
    assert newest_launch_capture(tmp_path / "state", "slot-2", "42") is None


def test_a_resume_entry_spawns_the_resume_command_with_the_launch_environment(tmp_path: Path) -> None:
    _write_intent(tmp_path)
    spawn = _Spawn()
    launcher = _launcher(tmp_path, spawn)
    launcher.launch_card(_SLOT, _ENTRY, {"PATH": "/bin"})
    confirm_launching(tmp_path / "flow-state", "slot-1")
    halted_state = tmp_path / "flows" / "state-slot-1-c42.json"
    checkpoint = tmp_path / "flows" / "checkpoint-slot-1-c42.json"
    halted_state.parent.mkdir()
    for flow_file in (halted_state, checkpoint):
        flow_file.write_text(json.dumps({"status": "halted"}), encoding="utf-8")
    spawn.child_stderr.append(b"resumed\n")

    assert launcher.launch_card(_SLOT, _RESUME, {"PATH": "/bin"}) is not None
    (launch_argv, launch_env), (resume_argv, resume_env) = spawn.calls
    assert resume_argv == [
        "holon",
        "flow",
        launch_argv[2],
        "--checkpoint",
        str(checkpoint),
        "--agent",
        "agent-1",
        "--model",
        "model-1",
        "--target-worktree",
        str(tmp_path / "worktree"),
    ]
    assert resume_env == launch_env == {"PATH": "/bin"}
    capture = newest_launch_capture(tmp_path / "state", "slot-1", "42")
    assert capture is not None
    assert (capture.name, capture.read_bytes()) == ("slot-1-c42.2.log", b"resumed\n")
    stale_halted_state = LaunchedFlowState(halted_state, halted_state.stat().st_mtime_ns)
    assert recorded_launch(tmp_path / "flow-state", "slot-1", LAUNCHING) == stale_halted_state
    assert launcher.reap() == {}


def test_an_unbuildable_resume_spawns_nothing_and_leaves_the_reason_in_the_newest_capture(tmp_path: Path) -> None:
    spawn = _Spawn()
    assert _launcher(tmp_path, spawn).launch_card(_SLOT, _RESUME, {}) is None
    assert spawn.calls == []
    capture = newest_launch_capture(tmp_path / "state", "slot-1", "42")
    assert capture is not None
    assert capture.read_text(encoding="utf-8") == "resume refused: slot slot-1 has no launch record\n"
    assert recorded_launch(tmp_path / "flow-state", "slot-1", LAUNCHING) is None


class _StderrWritingFlow(CardFlowLauncher):
    def flow_argv(self, row: SlotRow, entry: WorkEntry, launch_copy: Path, coverage_path: str) -> list[str]:
        refuse = "import sys; sys.stderr.write('refused by the real child\\n'); sys.exit(1)"
        return [sys.executable, "-c", refuse]


def test_a_real_child_writes_its_stderr_into_the_launch_capture(tmp_path: Path) -> None:
    _write_intent(tmp_path)
    children: list[subprocess.Popen[bytes]] = []

    def spawn(argv: Sequence[str], env: dict[str, str], stderr: IO[bytes]) -> subprocess.Popen[bytes]:
        children.append(subprocess.Popen(argv, env=env, stderr=stderr))
        return children[-1]

    launcher = _StderrWritingFlow(
        _flow_target(tmp_path),
        lambda entry: (str(tmp_path / "intents" / "intent-42.json"), "c"),
        "o/r",
        tmp_path / "state",
        spawn,
    )
    assert launcher.launch_card(_SLOT, _ENTRY, {}) is not None
    assert children[0].wait(timeout=60) == 1
    newest = newest_launch_capture(tmp_path / "state", "slot-1", "42")
    assert newest is not None
    assert newest.read_text(encoding="utf-8").splitlines() == ["refused by the real child"]
    assert launcher.reap() == {"slot-1": 1}


def _halted_card_flow(tmp_path: Path, checkpoint_data: dict[str, Any], checkpoint_name: str) -> CardFlowLauncher:
    _write_intent(tmp_path)
    launcher = _launcher(tmp_path, _Spawn())
    launcher.launch_card(_SLOT, _ENTRY, {})
    confirm_launching(tmp_path / "flow-state", "slot-1")
    flows = tmp_path / "flows"
    flows.mkdir()
    (flows / "state-slot-1-c42.json").write_text(json.dumps({"status": "not_ready"}), encoding="utf-8")
    (flows / checkpoint_name).write_text(json.dumps(checkpoint_data), encoding="utf-8")
    return launcher


def _resumed_argv(launcher: CardFlowLauncher) -> list[str]:
    spawn = _Spawn()
    launcher._spawn = spawn
    assert launcher.launch_card(_SLOT, _RESUME, {}) is not None
    ((argv, _),) = spawn.calls
    return argv


def _launch_copy_without_target_branch(tmp_path: Path) -> Path:
    launch_copy = tmp_path / "state" / "launch-intents" / "slot-1-c42.json"
    older_copy = json.loads(launch_copy.read_text(encoding="utf-8"))
    del older_copy["target_branch"]
    launch_copy.write_text(json.dumps(older_copy), encoding="utf-8")
    return launch_copy


@pytest.mark.parametrize("recorded", ["release", None], ids=["recorded_branch", "no_recorded_branch"])
def test_an_older_launch_copy_gets_the_target_branch_its_checkpoint_records_before_the_resume(
    tmp_path: Path, recorded: str | None
) -> None:
    intent_data = {"slug": "slot-1-c42"} if recorded is None else {"slug": "slot-1-c42", "target_branch": recorded}
    checkpoint = {"current_stage": "execute", "intent_slug": "slot-1-c42", "context": {"intent_data": intent_data}}
    launcher = _halted_card_flow(tmp_path, checkpoint, "checkpoint-slot-1-c42.json")
    launch_copy = _launch_copy_without_target_branch(tmp_path)
    assert _resumed_argv(launcher)[2] == str(launch_copy)
    assert json.loads(launch_copy.read_text(encoding="utf-8"))["target_branch"] == (recorded or "main")


def test_the_engine_accepts_a_filled_launch_copy_against_a_checkpoint_that_records_main(tmp_path: Path) -> None:
    _write_intent(tmp_path)
    launcher = _launcher(tmp_path, _Spawn())
    launcher.launch_card(_SLOT, _ENTRY, {})
    confirm_launching(tmp_path / "flow-state", "slot-1")
    launch_copy = _launch_copy_without_target_branch(tmp_path)
    older_intent = json.loads(launch_copy.read_text(encoding="utf-8"))
    flow = FlowContext(intent_data=dict(older_intent), agent=SLOT_A.agent, model=SLOT_A.model)
    assert IntentStage(flow, "", older_intent).resolve_branch() is None
    assert flow.intent_data["target_branch"] == "main"
    (tmp_path / "flows").mkdir()
    (tmp_path / "flows" / "state-slot-1-c42.json").write_text("{}", encoding="utf-8")
    checkpoint = save_checkpoint(flow, str(tmp_path / "flows" / "checkpoint-slot-1-c42.json"))
    resume = build_parser().parse_args(_resumed_argv(launcher)[1:])
    apply_intent_amendment(resume, load_checkpoint(checkpoint).context, checkpoint)
    assert json.loads(launch_copy.read_text(encoding="utf-8"))["target_branch"] == "main"


def test_an_unreadable_launch_copy_refuses_the_resume_naming_the_target_branch(tmp_path: Path) -> None:
    launcher = _halted_card_flow(tmp_path, {"current_stage": "execute"}, "checkpoint-slot-1-c42.json")
    launch_copy = tmp_path / "state" / "launch-intents" / "slot-1-c42.json"
    launch_copy.write_text("{not json", encoding="utf-8")
    assert launcher.launch_card(_SLOT, _RESUME, {}) is None
    capture = newest_launch_capture(tmp_path / "state", "slot-1", "42")
    assert capture is not None
    assert capture.read_text(encoding="utf-8").strip().endswith("cannot be read to fill target_branch")


def test_a_sub_intent_flow_resumes_from_the_checkpoint_that_records_its_launch_slug(tmp_path: Path) -> None:
    sibling = {"current_stage": "plan", "intent_slug": "slot-2-c43"}
    launcher = _halted_card_flow(tmp_path, sibling, "checkpoint-I-1-sibling-P-1.json")
    own = {"current_stage": "execute", "intent_slug": "slot-1-c42"}
    own_checkpoint = tmp_path / "flows" / "checkpoint-I-2-card-P-2.json"
    own_checkpoint.write_text(json.dumps(own), encoding="utf-8")
    argv = _resumed_argv(launcher)
    assert argv[3:5] == ["--checkpoint", str(own_checkpoint)]


def test_a_resume_without_a_checkpoint_recording_its_slug_is_refused_with_both_places_named(tmp_path: Path) -> None:
    launcher = _halted_card_flow(tmp_path, {"intent_slug": "slot-2-c43"}, "checkpoint-I-1-sibling-P-1.json")
    assert launcher.launch_card(_SLOT, _RESUME, {}) is None
    capture = newest_launch_capture(tmp_path / "state", "slot-1", "42")
    assert capture is not None
    refusal = capture.read_text(encoding="utf-8").strip()
    assert refusal.startswith("resume refused: checkpoint ") and "checkpoint-slot-1-c42.json is missing" in refusal
    assert refusal.endswith(f"no checkpoint in {tmp_path / 'flows'} records intent slug slot-1-c42")


@pytest.mark.parametrize(("stage", "from_stage"), [("completed", "review"), ("calibrate", None)])
def test_a_completed_checkpoint_resumes_from_review_and_any_other_from_its_own_stage(
    tmp_path: Path, stage: str, from_stage: str | None
) -> None:
    checkpoint = {"current_stage": stage, "intent_slug": "slot-1-c42"}
    launcher = _halted_card_flow(tmp_path, checkpoint, "checkpoint-slot-1-c42.json")
    resume = build_parser().parse_args(_resumed_argv(launcher)[1:])
    assert (resume.checkpoint, resume.from_stage) == (
        str(tmp_path / "flows" / "checkpoint-slot-1-c42.json"),
        from_stage,
    )


def test_a_recorded_checkpoint_resumes_its_launch_copy_after_the_slot_launched_another_card(tmp_path: Path) -> None:
    launcher = _halted_card_flow(tmp_path, {"current_stage": "execute"}, "checkpoint-slot-1-c42.json")
    checkpoint = tmp_path / "flows" / "checkpoint-slot-1-c42.json"
    held = ResumeRecord("slot-1", (), 3, "halted", RESUME_QUEUED, checkpoint=str(checkpoint))
    write_resume_records(tmp_path / "state" / SLOT_RESUMES_FILE, {"42": held})
    other_card = tmp_path / "flows" / "state-slot-1-c44.json"
    record_launching(tmp_path / "flow-state", "slot-1", other_card)
    confirm_launching(tmp_path / "flow-state", "slot-1")
    argv = _resumed_argv(launcher)
    assert argv[2:5] == [
        str(tmp_path / "state" / "launch-intents" / "slot-1-c42.json"),
        "--checkpoint",
        str(checkpoint),
    ]
    resumed_state = recorded_launch(tmp_path / "flow-state", "slot-1", LAUNCHING)
    assert resumed_state is not None and resumed_state.state_path == tmp_path / "flows" / "state-slot-1-c42.json"


def _launched_with_a_checkpoint(tmp_path: Path) -> tuple[CardFlowLauncher, Path, str]:
    launcher = _launcher(tmp_path, _Spawn())
    launcher.launch_card(_SLOT, _ENTRY, {})
    confirm_launching(tmp_path / "flow-state", "slot-1")
    launch_copy = tmp_path / "state" / "launch-intents" / "slot-1-c42.json"
    launched_intent = json.loads(launch_copy.read_text(encoding="utf-8"))
    flow = FlowContext(intent_data=dict(launched_intent), agent=SLOT_A.agent, model=SLOT_A.model)
    (tmp_path / "flows").mkdir()
    (tmp_path / "flows" / "state-slot-1-c42.json").write_text("{}", encoding="utf-8")
    checkpoint = save_checkpoint(flow, str(tmp_path / "flows" / "checkpoint-slot-1-c42.json"))
    return launcher, launch_copy, checkpoint


def test_a_resume_after_the_drafted_intent_changed_amends_the_launch_copy_and_the_engine_accepts_it(
    tmp_path: Path,
) -> None:
    intent = _write_intent(tmp_path)
    launcher, launch_copy, checkpoint = _launched_with_a_checkpoint(tmp_path)
    assert "--amend-intent" not in _resumed_argv(launcher)
    _write_intent(tmp_path, slug="redrafted-slug", goal="Do the amended work")
    argv = _resumed_argv(launcher)
    assert argv[-1] == "--amend-intent"
    amended = {**intent, "goal": "Do the amended work", "slug": "slot-1-c42", "target_branch": "main"}
    assert json.loads(launch_copy.read_text(encoding="utf-8")) == amended
    resume = build_parser().parse_args([*argv[1:], "--dry-run"])
    assert (resume.intent_file, resume.checkpoint, resume.amend_intent) == (str(launch_copy), checkpoint, True)
    reject_stray_amend_intent(resume)
    context = load_checkpoint(checkpoint).context
    apply_intent_amendment(resume, context, checkpoint)
    assert context.intent_data["goal"] == "Do the amended work"


def test_an_amendment_survives_a_resume_that_died_before_its_checkpoint_recorded_it(tmp_path: Path) -> None:
    _write_intent(tmp_path)
    launcher, launch_copy, checkpoint = _launched_with_a_checkpoint(tmp_path)
    _write_intent(tmp_path, goal="Do the amended work")
    assert _resumed_argv(launcher)[-1] == "--amend-intent"
    assert json.loads(launch_copy.read_text(encoding="utf-8"))["goal"] == "Do the amended work"
    assert load_checkpoint(checkpoint).context.intent_data["goal"] == "Do the work"
    confirm_launching(tmp_path / "flow-state", "slot-1")

    argv = _resumed_argv(launcher)
    assert argv[-1] == "--amend-intent"
    context = load_checkpoint(checkpoint).context
    apply_intent_amendment(build_parser().parse_args([*argv[1:], "--dry-run"]), context, checkpoint)
    assert context.intent_data["goal"] == "Do the amended work"


def test_an_intent_the_engine_checkpoint_already_records_resumes_without_the_amend_flag(tmp_path: Path) -> None:
    _write_intent(tmp_path)
    launcher = _launcher(tmp_path, _Spawn())
    launcher.launch_card(_SLOT, _ENTRY, {})
    confirm_launching(tmp_path / "flow-state", "slot-1")
    launched_intent = json.loads((tmp_path / "state" / "launch-intents" / "slot-1-c42.json").read_text("utf-8"))
    flow = FlowContext(intent_data=dict(launched_intent), agent=SLOT_A.agent, model=SLOT_A.model)
    assert IntentStage(flow, "", dict(launched_intent)).resolve_branch() is None
    (tmp_path / "flows").mkdir()
    (tmp_path / "flows" / "state-slot-1-c42.json").write_text("{}", encoding="utf-8")
    save_checkpoint(flow, str(tmp_path / "flows" / "checkpoint-slot-1-c42.json"))
    assert "--amend-intent" not in _resumed_argv(launcher)


def test_a_resume_with_a_synthesised_title_keeps_the_title_without_amending(tmp_path: Path) -> None:
    _write_intent(tmp_path, description="Fix the widget\nExtra detail")
    launcher, launch_copy, checkpoint = _launched_with_a_checkpoint(tmp_path)
    assert json.loads(launch_copy.read_text(encoding="utf-8"))["title"] == "Fix the widget"
    argv = _resumed_argv(launcher)
    assert "--amend-intent" not in argv
    assert json.loads(launch_copy.read_text(encoding="utf-8"))["title"] == "Fix the widget"
    resume = build_parser().parse_args([*argv[1:], "--dry-run"])
    apply_intent_amendment(resume, load_checkpoint(checkpoint).context, checkpoint)


def test_a_resume_amending_an_intent_with_a_synthesised_title_preserves_the_title(tmp_path: Path) -> None:
    _write_intent(tmp_path, description="Fix the widget")
    launcher, launch_copy, checkpoint = _launched_with_a_checkpoint(tmp_path)
    _write_intent(tmp_path, description="Fix the widget", goal="Do the amended work")
    argv = _resumed_argv(launcher)
    assert argv[-1] == "--amend-intent"
    assert json.loads(launch_copy.read_text(encoding="utf-8"))["title"] == "Fix the widget"
    resume = build_parser().parse_args([*argv[1:], "--dry-run"])
    context = load_checkpoint(checkpoint).context
    apply_intent_amendment(resume, context, checkpoint)
    assert context.intent_data["title"] == "Fix the widget"
    assert context.intent_data["goal"] == "Do the amended work"


@pytest.mark.parametrize(
    ("named", "expected_title"),
    [
        ({"title": "   \t\n "}, None),
        ({"title": "", "description": "  From description  "}, "From description"),
    ],
)
def test_a_resume_with_a_blank_title_does_not_spuriously_amend(
    tmp_path: Path, named: dict[str, str], expected_title: str | None
) -> None:
    _write_intent(tmp_path, **named)
    launcher, launch_copy, checkpoint = _launched_with_a_checkpoint(tmp_path)
    argv = _resumed_argv(launcher)
    assert "--amend-intent" not in argv
    assert json.loads(launch_copy.read_text(encoding="utf-8")).get("title") == expected_title
    resume = build_parser().parse_args([*argv[1:], "--dry-run"])
    apply_intent_amendment(resume, load_checkpoint(checkpoint).context, checkpoint)


def test_a_launch_copy_that_cannot_take_the_amended_intent_refuses_the_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launch_copy = tmp_path / "slot-1-c42.json"
    launch_copy.write_text(json.dumps({"slug": "slot-1-c42", "goal": "old", "target_branch": "main"}), encoding="utf-8")
    assert launch_copy_with_amended_intent(launch_copy, {"slug": "drafted", "goal": "old"}) is False
    assert launch_copy_with_amended_intent(launch_copy, None) is False

    def unwritable(self: Path, *args: object, **kwargs: object) -> int:
        raise OSError("read-only")

    monkeypatch.setattr(Path, "write_text", unwritable)
    assert launch_copy_with_amended_intent(launch_copy, {"slug": "drafted", "goal": "new"}) == (
        f"resume refused: launch copy {launch_copy} cannot be rewritten with the amended intent"
    )


def test_the_launcher_finds_the_flow_branches_of_its_card_in_the_target_worktree(tmp_path: Path) -> None:
    _write_intent(tmp_path)
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    checked_git(worktree, "init", "-q")
    checked_git(worktree, "commit", "-q", "--allow-empty", "-m", "base")
    flow_branches = ("refs/heads/I-7-card-slug/_", "refs/remotes/origin/I-8-slot-1-c42/P-1/_")
    for branch in (*flow_branches, "refs/heads/I-9-slot-1-c43/_"):
        checked_git(worktree, "update-ref", branch, "HEAD")
    launcher = _launcher(tmp_path, _Spawn())
    assert isinstance(launcher, CardFlowFinder)
    evidence = launcher.existing_flow(_ENTRY, [], has_record=False)
    assert (evidence.branches, evidence.checkpoint, evidence.found) == (flow_branches, None, True)
    fingerprint = launcher.hold_fingerprint(_ENTRY, {"body": "card body"})
    assert fingerprint != launcher.hold_fingerprint(_ENTRY, {"body": "amended body"})


_CHECKPOINT_NAMING_RELEASE = {
    "current_stage": "execute",
    "intent_slug": "slot-1-c42",
    "context": {"intent_data": {"slug": "slot-1-c42", "target_branch": "release"}},
}
_RECORDS_A_LAUNCH_CANNOT_TRUST = ("list instead of object", "group-readable file", "number as target branch")


def _recorded_card_flow_start(tmp_path: Path, target_branch: str) -> Path:
    key = _checkpoint_key(str(tmp_path / "flows" / "checkpoint-slot-1-c42.json"))
    return Path(_write_flow_start_record(str(tmp_path), key, target_branch))


def test_an_older_launch_copy_gets_the_target_branch_the_host_recorded_not_the_one_its_checkpoint_names(
    tmp_path: Path,
) -> None:
    launcher = _halted_card_flow(tmp_path, _CHECKPOINT_NAMING_RELEASE, "checkpoint-slot-1-c42.json")
    _recorded_card_flow_start(tmp_path, "staging")
    launch_copy = _launch_copy_without_target_branch(tmp_path)

    assert _resumed_argv(launcher)[2] == str(launch_copy)

    assert json.loads(launch_copy.read_text(encoding="utf-8"))["target_branch"] == "staging"


def test_a_launch_copy_that_names_its_target_branch_is_resumed_without_reading_the_record(tmp_path: Path) -> None:
    launcher = _halted_card_flow(tmp_path, _CHECKPOINT_NAMING_RELEASE, "checkpoint-slot-1-c42.json")
    record_file = _recorded_card_flow_start(tmp_path, "staging")
    UNREADABLE_RECORDS["list instead of object"](record_file)
    launch_copy = tmp_path / "state" / "launch-intents" / "slot-1-c42.json"
    named_before = launch_copy.read_bytes()

    assert _resumed_argv(launcher)[2] == str(launch_copy)

    assert launch_copy.read_bytes() == named_before


@pytest.mark.parametrize("damage", _RECORDS_A_LAUNCH_CANNOT_TRUST)
def test_a_record_that_cannot_be_read_refuses_the_resume_and_leaves_the_launch_copy_unfilled(
    tmp_path: Path, damage: str
) -> None:
    launcher = _halted_card_flow(tmp_path, _CHECKPOINT_NAMING_RELEASE, "checkpoint-slot-1-c42.json")
    record_file = _recorded_card_flow_start(tmp_path, "release")
    UNREADABLE_RECORDS[damage](record_file)
    launch_copy = _launch_copy_without_target_branch(tmp_path)
    unfilled = launch_copy.read_bytes()
    spawn = _Spawn()
    launcher._spawn = spawn

    assert launcher.launch_card(_SLOT, _RESUME, {}) is None

    assert spawn.calls == []
    capture = newest_launch_capture(tmp_path / "state", "slot-1", "42")
    assert capture is not None
    refusal = capture.read_text(encoding="utf-8")
    assert refusal.startswith(f"resume refused: the record of the flow start {record_file} cannot be read: ")
    assert launch_copy.read_bytes() == unfilled
