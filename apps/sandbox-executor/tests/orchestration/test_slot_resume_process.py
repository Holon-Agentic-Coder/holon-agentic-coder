from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from sandbox_executor.orchestration.flow_exit import (
    LAUNCHING,
    confirm_launching,
    read_launch_state,
    record_launching,
    recorded_launch,
    slot_state_path,
)
from sandbox_executor.orchestration.slot_card_launcher import LAUNCH_INTENTS_DIR, CardFlowLauncher, FlowTarget
from sandbox_executor.orchestration.slot_resume_parking import checkpoint_beside
from sandbox_executor.orchestration.slot_resume_records import (
    RESUME_QUEUED,
    SLOT_RESUMES_FILE,
    ResumeRecord,
    write_resume_records,
)
from sandbox_executor.orchestration.work_queue import RESUME_PICK_CLASS, WorkEntry
from tests.orchestration.slot_rigs import SLOT_A

_SLOT = replace(SLOT_A, slot_id="slot-1")
_RESUME = WorkEntry("42", RESUME_PICK_CLASS, ("pkg/a.py",))
_FLOW_SLUG = "slot-1-c42"
_FAKE_HOLON = """
import json
import sys
from pathlib import Path

argv = sys.argv[1:]
checkpoint = Path(argv[argv.index("--checkpoint") + 1])
state = checkpoint.with_name(checkpoint.name.replace("checkpoint-", "state-", 1))
state.write_text(json.dumps({"status": "ready", "resumed_from": str(checkpoint)}), encoding="utf-8")
(Path(__file__).resolve().parent.parent / "holon-argv.json").write_text(json.dumps(argv), encoding="utf-8")
"""


def _fake_holon_on_path(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    holon = bin_dir / "holon"
    holon.write_text(f"#!{sys.executable}\n{_FAKE_HOLON}", encoding="utf-8")
    holon.chmod(0o755)
    return bin_dir


def _halted_flow(tmp_path: Path) -> tuple[FlowTarget, Path]:
    flow_state_dir = tmp_path / "flow-state"
    flows = tmp_path / "flows"
    flows.mkdir()
    halted_state = slot_state_path(flows, _FLOW_SLUG)
    halted_state.write_text(json.dumps({"status": "halted"}), encoding="utf-8")
    checkpoint = checkpoint_beside(halted_state)
    checkpoint.write_text(json.dumps({"current_stage": "execute", "intent_slug": _FLOW_SLUG}), encoding="utf-8")
    record_launching(flow_state_dir, _SLOT.slot_id, halted_state)
    confirm_launching(flow_state_dir, _SLOT.slot_id)
    launch_copy = tmp_path / "state" / LAUNCH_INTENTS_DIR / f"{_FLOW_SLUG}.json"
    launch_copy.parent.mkdir(parents=True)
    launch_copy.write_text(json.dumps({"slug": _FLOW_SLUG, "target_branch": "main"}), encoding="utf-8")
    queued = ResumeRecord(_SLOT.slot_id, _RESUME.files, 1, "tests failed", RESUME_QUEUED, checkpoint=str(checkpoint))
    write_resume_records(tmp_path / "state" / SLOT_RESUMES_FILE, {_RESUME.entry_id: queued})
    target = FlowTarget(tmp_path / "worktree", flow_state_dir, lambda intent: slot_state_path(flows, intent["slug"]))
    return target, checkpoint


@pytest.mark.skipif(" " in sys.executable, reason="a shebang line cannot name an interpreter path with a space")
def test_a_halted_flow_is_resumed_through_a_real_child_process(tmp_path: Path) -> None:
    bin_dir = _fake_holon_on_path(tmp_path)
    target, checkpoint = _halted_flow(tmp_path)
    launcher = CardFlowLauncher(
        target, lambda entry: ("intent.json", "coverage.json"), "owner/repo", tmp_path / "state"
    )

    assert launcher.launch_card(_SLOT, _RESUME, {"PATH": str(bin_dir)}) is not None
    assert launcher._children[_SLOT.slot_id].wait(timeout=30) == 0

    argv = json.loads((tmp_path / "holon-argv.json").read_text(encoding="utf-8"))
    launch_copy = tmp_path / "state" / LAUNCH_INTENTS_DIR / f"{_FLOW_SLUG}.json"
    assert argv[:3] == ["flow", str(launch_copy), "--checkpoint"]
    assert argv[3] == str(checkpoint)
    resumed = recorded_launch(target.flow_state_dir, _SLOT.slot_id, LAUNCHING)
    assert resumed is not None
    assert read_launch_state(resumed) == {"status": "ready", "resumed_from": str(checkpoint)}
    assert launcher.reap() == {_SLOT.slot_id: 0}
