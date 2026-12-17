from __future__ import annotations

import pytest
from sandbox_executor.cli.commands import flow as flow_command


@pytest.fixture(autouse=True)
def stub_flow_terminal_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    # why: faked pipelines have no real pull request, so the gate would flip the exit code
    monkeypatch.setattr(flow_command, "apply_terminal_gate", lambda context, pipeline_exit, result_dict: pipeline_exit)
