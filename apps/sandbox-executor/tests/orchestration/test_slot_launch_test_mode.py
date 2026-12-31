from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.cli import main
from sandbox_executor.cli.commands import flow as flow_command
from sandbox_executor.flow import FlowContext
from sandbox_executor.orchestration.slot_launcher import SubprocessLauncher
from sandbox_executor.orchestration.slot_table import SlotRow

pytestmark = pytest.mark.usefixtures("feature_worktree_cwd")


def test_slot_launcher_invokes_holon_flow_without_test_switches_and_inherits_targeted_defaults(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOLON_AGENT", "antigravity-agent")
    monkeypatch.setenv("HOLON_MODEL", "gemini-3.8-flash-medium")
    monkeypatch.setattr(flow_command, "apply_terminal_gate", lambda context, pipeline_exit, result_dict: pipeline_exit)
    monkeypatch.setattr(flow_command, "refuse_overlapping_launch", lambda args, context: None)
    monkeypatch.setattr(flow_command, "refresh_stale_runner_image", lambda args, context, agent: None)
    intent_file = tmp_path / "intent.json"
    intent_file.write_text(
        json.dumps({"slug": "slot-targeted", "scope": ["apps/sandbox-executor/README.md"]}),
        encoding="utf-8",
    )

    launched_argvs: list[list[str]] = []

    class FakePopen:
        def __init__(self, argv: list[str], **_kwargs: Any) -> None:
            self.argv = list(argv)
            launched_argvs.append(self.argv)

        def poll(self) -> int | None:
            return None

    launcher = SubprocessLauncher()
    row = SlotRow(
        slot_id=str(intent_file),
        agent="antigravity-agent",
        model="gemini-3.8-flash-medium",
        runner_class="local",
        env_var_names=(),
        enabled=True,
    )

    with monkeypatch.context() as mp:
        mp.setattr(subprocess, "Popen", FakePopen)
        launcher.launch(row, {"HOLON_AGENT": "antigravity-agent", "HOLON_MODEL": "gemini-3.8-flash-medium"})

    assert len(launched_argvs) == 1
    argv = launched_argvs[0]
    assert argv[:2] == ["holon", "flow"]
    assert not any("execute-tests" in arg or "review-tests" in arg for arg in argv)

    captured: list[FlowContext] = []

    def fake_pipeline(*, context: FlowContext, **_kwargs: object) -> dict[str, str]:
        captured.append(context)
        return {"status": "ok"}

    monkeypatch.setattr("sandbox_executor.cli.run_flow_pipeline", fake_pipeline)
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as exc_info:
        main()

    assert exc_info.value.code == 0
    assert len(captured) == 1
    assert (captured[0].targeted_execute_tests, captured[0].targeted_review_tests) == (True, True)
