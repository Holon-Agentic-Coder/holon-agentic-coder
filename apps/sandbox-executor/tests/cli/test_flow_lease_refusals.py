from __future__ import annotations

import os
import socket
from pathlib import Path

import pytest
from sandbox_executor import local_llm
from sandbox_executor.cli.commands import flow as flow_command
from sandbox_executor.orchestration.flow_lease import owner_text
from sandbox_executor.orchestration.slot_keeper import active_leases

from tests.cli.test_flow_lease_cli import _LeaseRecordingPipeline, _seed_live_hosted_lease, _succeeded_plan
from tests.cli.test_flow_limit_wait_cli import _parse, _run_flow


@pytest.fixture(autouse=True)
def hosted_runtime_and_demo_slug(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(local_llm.ENV_LOCAL_MODE, raising=False)
    monkeypatch.setattr(flow_command, "_extract_flow_slug", lambda *_args: "demo")


def test_a_ninth_live_flow_is_refused_naming_the_blocking_claims(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for index in range(8):
        _seed_live_hosted_lease(tmp_path, f"flow-other-{index}")
    pipeline = _LeaseRecordingPipeline(tmp_path, _succeeded_plan())
    assert _run_flow(monkeypatch, _parse("--lease-dir", str(tmp_path)), pipeline) == 1
    err = capsys.readouterr().err
    assert err.startswith("Error: ")
    assert "flow-other-0" in err
    assert "of 8 hosted flows already running" in err
    assert pipeline.leases_seen == []


def test_a_second_flow_for_a_live_slug_is_refused_naming_the_holder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed_live_hosted_lease(tmp_path, "flow-demo")
    (held,) = active_leases(tmp_path)
    pipeline = _LeaseRecordingPipeline(tmp_path, _succeeded_plan())
    assert _run_flow(monkeypatch, _parse("--lease-dir", str(tmp_path)), pipeline) == 1
    err = capsys.readouterr().err
    assert "a live flow already holds demo" in err
    assert "flow-demo" in err
    assert pipeline.leases_seen == []
    assert active_leases(tmp_path) == [held]
    assert held.owner == owner_text(os.getpid(), "hosted", socket.gethostname())
