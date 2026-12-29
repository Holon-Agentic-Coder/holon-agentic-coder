from __future__ import annotations

import functools
import os
import socket
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import local_llm
from sandbox_executor.cli.commands import flow as flow_command
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.orchestration.flow_lease import HOSTED_FLOW_CAP_ENV, LOCAL_FLOW_CAP_ENV, owner_text, parse_owner
from sandbox_executor.orchestration.slot_keeper import SlotLease, SlotQueueItem, active_leases, claim_card_lease

from tests.cli.test_flow_limit_wait_cli import _failed_plan, _parse, _run_flow, _StubbedPipeline


class _LeaseRecordingPipeline(_StubbedPipeline):
    def __init__(self, lease_dir: Path, *results: StageResult) -> None:
        super().__init__(*results)
        self.lease_dir = lease_dir
        self.leases_seen: list[list[SlotLease]] = []

    def __call__(self, context: FlowContext, **kwargs: Any) -> dict[str, Any]:
        self.leases_seen.append(active_leases(self.lease_dir))
        return super().__call__(context, **kwargs)


@pytest.fixture(autouse=True)
def hosted_runtime_and_demo_slug(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(local_llm.ENV_LOCAL_MODE, raising=False)
    monkeypatch.delenv(HOSTED_FLOW_CAP_ENV, raising=False)
    monkeypatch.delenv(LOCAL_FLOW_CAP_ENV, raising=False)
    monkeypatch.setattr(flow_command, "_extract_flow_slug", lambda *_args: "demo")


_succeeded_plan = functools.partial(StageResult, stage=FlowStage.PLAN, status=StageStatus.SUCCESS)


def _seed_live_hosted_lease(lease_dir: Path, slot_id: str) -> None:
    owner = owner_text(os.getpid(), "hosted", socket.gethostname())
    assert claim_card_lease(lease_dir, SlotQueueItem(slot_id), owner) is not None


def test_a_launch_claims_a_lease_during_the_pipeline_and_releases_it_after(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pipeline = _LeaseRecordingPipeline(tmp_path, _succeeded_plan())
    assert _run_flow(monkeypatch, _parse("--lease-dir", str(tmp_path)), pipeline) == 0
    ((lease,),) = pipeline.leases_seen
    assert lease.slot_id == "flow-demo"
    assert parse_owner(lease.owner) == (os.getpid(), "hosted", socket.gethostname())
    assert active_leases(tmp_path) == []


def test_a_halted_pipeline_still_releases_the_lease(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    pipeline = _LeaseRecordingPipeline(tmp_path, _failed_plan())
    assert _run_flow(monkeypatch, _parse("--lease-dir", str(tmp_path)), pipeline) == 1
    assert [lease.slot_id for lease in pipeline.leases_seen[0]] == ["flow-demo"]
    assert active_leases(tmp_path) == []


def test_an_over_cap_launch_exits_1_names_the_holder_and_never_runs_the_pipeline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed_live_hosted_lease(tmp_path, "flow-other")
    pipeline = _LeaseRecordingPipeline(tmp_path, _succeeded_plan())
    args = _parse("--lease-dir", str(tmp_path), "--max-concurrent-flows", "1")
    assert _run_flow(monkeypatch, args, pipeline) == 1
    err = capsys.readouterr().err
    assert err.startswith("Error: ")
    assert "flow-other" in err
    assert pipeline.leases_seen == []
    assert [lease.slot_id for lease in active_leases(tmp_path)] == ["flow-other"]


def test_max_concurrent_flows_overrides_the_default_cap(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for index in range(8):
        _seed_live_hosted_lease(tmp_path, f"flow-other-{index}")
    refused = _LeaseRecordingPipeline(tmp_path, _succeeded_plan())
    assert _run_flow(monkeypatch, _parse("--lease-dir", str(tmp_path)), refused) == 1
    assert refused.leases_seen == []
    admitted = _LeaseRecordingPipeline(tmp_path, _succeeded_plan())
    args = _parse("--lease-dir", str(tmp_path), "--max-concurrent-flows", "9")
    assert _run_flow(monkeypatch, args, admitted) == 0
    assert len(admitted.leases_seen[0]) == 9
    assert len(active_leases(tmp_path)) == 8


def test_variable_raises_the_hosted_cap_without_the_flag(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOLON_HOSTED_FLOW_CAP", "9")
    for index in range(8):
        _seed_live_hosted_lease(tmp_path, f"flow-other-{index}")
    admitted = _LeaseRecordingPipeline(tmp_path, _succeeded_plan())
    assert _run_flow(monkeypatch, _parse("--lease-dir", str(tmp_path)), admitted) == 0
    assert len(admitted.leases_seen[0]) == 9
    assert len(active_leases(tmp_path)) == 8


def test_flag_overrides_the_variable_for_that_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOLON_HOSTED_FLOW_CAP", "9")
    for index in range(8):
        _seed_live_hosted_lease(tmp_path, f"flow-other-{index}")
    refused = _LeaseRecordingPipeline(tmp_path, _succeeded_plan())
    args = _parse("--lease-dir", str(tmp_path), "--max-concurrent-flows", "8")
    assert _run_flow(monkeypatch, args, refused) == 1
    assert "flow cap reached" in capsys.readouterr().err
    assert refused.leases_seen == []


def test_max_concurrent_flows_below_one_exits_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pipeline = _LeaseRecordingPipeline(tmp_path, _succeeded_plan())
    args = _parse("--lease-dir", str(tmp_path), "--max-concurrent-flows", "0")
    assert _run_flow(monkeypatch, args, pipeline) == 1
    assert "Error: --max-concurrent-flows must be at least 1." in capsys.readouterr().err
    assert pipeline.leases_seen == []


def test_a_dry_run_claims_no_lease(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    lease_dir = tmp_path / "leases"
    pipeline = _LeaseRecordingPipeline(lease_dir, _succeeded_plan())
    assert _run_flow(monkeypatch, _parse("--dry-run", "--lease-dir", str(lease_dir)), pipeline) == 0
    assert pipeline.leases_seen == [[]]
    assert not lease_dir.exists()


def test_defaults_parse_to_no_lease_dir_and_no_cap() -> None:
    args = _parse()
    assert (args.lease_dir, args.max_concurrent_flows) == (None, None)
