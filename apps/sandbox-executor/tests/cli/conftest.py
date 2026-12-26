from __future__ import annotations

import pytest
from sandbox_executor.cli.commands import _flow_terminal_acceptance as acceptance_mod
from sandbox_executor.cli.commands import _flow_terminal_gate_calibration as gate_calibration
from sandbox_executor.cli.commands import flow as flow_command

from tests.cli.acceptance_record_support import judged, recording_judge


@pytest.fixture(autouse=True)
def stub_flow_command_host_access(monkeypatch: pytest.MonkeyPatch) -> None:
    # why: faked pipelines have no real pull request, so the gate would flip the exit code
    monkeypatch.setattr(flow_command, "apply_terminal_gate", lambda context, pipeline_exit, result_dict: pipeline_exit)
    # why: faked pull requests have no repository behind them, so the real reader finds no report and the gate refuses
    monkeypatch.setattr(
        gate_calibration,
        "read_git_file",
        lambda head_sha, report_path, target_worktree: f"- **Evaluated Commit SHA:** {head_sha}\n",
    )
    # why: faked launches have no origin to fetch, so the real admission check would reach the network
    monkeypatch.setattr(flow_command, "refuse_overlapping_launch", lambda args, context: None)
    # why: faked launches run without --skip-preflight, so the real refresh would inspect docker and could rebuild
    monkeypatch.setattr(flow_command, "refresh_stale_runner_image", lambda args, context, agent: None)


@pytest.fixture
def asked_criteria_recorded_met(monkeypatch: pytest.MonkeyPatch) -> None:
    # why: the review loop that records the acceptance check does not run in these tests, so it is played here
    every_criterion_met = recording_judge(judged)
    monkeypatch.setattr(acceptance_mod, "recorded_verdicts", every_criterion_met)
