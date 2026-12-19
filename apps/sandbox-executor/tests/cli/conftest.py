from __future__ import annotations

import pytest
from sandbox_executor.cli.commands import _flow_terminal_gate_calibration as gate_calibration
from sandbox_executor.cli.commands import flow as flow_command


@pytest.fixture(autouse=True)
def stub_flow_terminal_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    # why: faked pipelines have no real pull request, so the gate would flip the exit code
    monkeypatch.setattr(flow_command, "apply_terminal_gate", lambda context, pipeline_exit, result_dict: pipeline_exit)


@pytest.fixture(autouse=True)
def stub_carried_report_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    # why: faked pull requests have no repository behind them, so the real reader finds no report and the gate refuses
    monkeypatch.setattr(
        gate_calibration,
        "read_carried_report_at_head",
        lambda repo_dir, head_sha, report_path: f"- **Evaluated Commit SHA:** {head_sha}\n",
    )


@pytest.fixture(autouse=True)
def stub_launch_admission(monkeypatch: pytest.MonkeyPatch) -> None:
    # why: faked launches have no origin to fetch, so the real admission check would reach the network
    monkeypatch.setattr(flow_command, "refuse_overlapping_launch", lambda args, context: None)


@pytest.fixture(autouse=True)
def stub_runner_image_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    # why: faked launches run without --skip-preflight, so the real refresh would inspect docker images and could start
    # a rebuild
    monkeypatch.setattr(flow_command, "refresh_stale_runner_image", lambda args, context, agent: None)
