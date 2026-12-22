from __future__ import annotations

import signal
from dataclasses import asdict
from pathlib import Path
from typing import Any

from sandbox_executor.orchestration import flow_lease, flow_supervision, slot_keeper
from sandbox_executor.orchestration.flow_lease import RUNTIME_HOSTED, RUNTIME_LOCAL, owner_text
from sandbox_executor.orchestration.slot_keeper import SlotQueueItem, active_leases


def _claim_lease(lease_dir: Path, slug: str, pid: int, runtime: str = RUNTIME_HOSTED, host: str = "h1") -> None:
    lease = slot_keeper.claim_card_lease(
        lease_dir,
        SlotQueueItem(slot_id=flow_lease.flow_slot_id(slug)),
        owner_text(pid, runtime, host),
    )
    assert lease is not None


def _always_alive(_pid: int) -> bool:
    return True


def _never_alive(_pid: int) -> bool:
    return False


def _recording_sender(recorded: list[tuple[int, int]]) -> Any:
    def send(pid: int, sig: int) -> None:
        recorded.append((pid, sig))

    return send


def test_list_parses_owners_and_strips_flow_prefix(tmp_path: Path) -> None:
    _claim_lease(tmp_path, "alpha", 4242)
    flows = flow_supervision.list_supervised_flows(tmp_path, host="h1", alive=_always_alive)
    assert len(flows) == 1
    assert flows[0].slug == "alpha"
    assert flows[0].slot_id == "flow-alpha"
    assert flows[0].pid == 4242
    assert flows[0].runtime == RUNTIME_HOSTED
    assert flows[0].host == "h1"
    assert flows[0].alive is True


def test_list_sorts_by_slot_id(tmp_path: Path) -> None:
    _claim_lease(tmp_path, "zulu", 100)
    _claim_lease(tmp_path, "alpha", 200)
    _claim_lease(tmp_path, "mike", 300)
    flows = flow_supervision.list_supervised_flows(tmp_path, host="h1", alive=_always_alive)
    assert [flow.slot_id for flow in flows] == ["flow-alpha", "flow-mike", "flow-zulu"]


def test_list_skips_foreign_owner_strings(tmp_path: Path) -> None:
    _claim_lease(tmp_path, "mine", 100)
    slot_keeper.claim_card_lease(tmp_path, SlotQueueItem(slot_id="slot-some-card"), "slot-keeper")
    flows = flow_supervision.list_supervised_flows(tmp_path, host="h1", alive=_always_alive)
    assert [flow.slug for flow in flows] == ["mine"]


def test_list_marks_dead_pid_not_alive(tmp_path: Path) -> None:
    _claim_lease(tmp_path, "ghost", 999999)
    flows = flow_supervision.list_supervised_flows(tmp_path, host="h1", alive=_never_alive)
    assert len(flows) == 1
    assert flows[0].alive is False


def test_list_reports_other_host_lease_alive(tmp_path: Path) -> None:
    _claim_lease(tmp_path, "remote", 555, host="other-host")
    flows = flow_supervision.list_supervised_flows(tmp_path, host="h1", alive=_never_alive)
    assert len(flows) == 1
    assert flows[0].host == "other-host"
    assert flows[0].alive is True


def test_list_keeps_local_runtime_owner(tmp_path: Path) -> None:
    _claim_lease(tmp_path, "local-run", 777, runtime=RUNTIME_LOCAL)
    flows = flow_supervision.list_supervised_flows(tmp_path, host="h1", alive=_always_alive)
    assert flows[0].runtime == RUNTIME_LOCAL


def test_list_empty_directory_yields_no_flows(tmp_path: Path) -> None:
    flows = flow_supervision.list_supervised_flows(tmp_path / "missing", host="h1", alive=_always_alive)
    assert flows == ()


def test_supervised_flow_to_dict_shape(tmp_path: Path) -> None:
    _claim_lease(tmp_path, "shape", 88)
    flow = flow_supervision.list_supervised_flows(tmp_path, host="h1", alive=_always_alive)[0]
    assert asdict(flow) == {
        "slug": "shape",
        "slot_id": "flow-shape",
        "pid": 88,
        "runtime": RUNTIME_HOSTED,
        "host": "h1",
        "alive": True,
    }


def test_stop_signals_live_same_host_pid_with_sigterm(tmp_path: Path) -> None:
    _claim_lease(tmp_path, "runner", 4321)
    recorded: list[tuple[int, int]] = []
    outcome = flow_supervision.stop_supervised_flow(
        tmp_path, "runner", host="h1", alive=_always_alive, send_signal=_recording_sender(recorded)
    )
    assert outcome == flow_supervision.StopOutcome("runner", 4321, flow_supervision.STOP_OUTCOME_SIGNALLED)
    assert recorded == [(4321, signal.SIGTERM)]


def test_stop_refuses_another_hosts_flow(tmp_path: Path) -> None:
    _claim_lease(tmp_path, "far", 4321, host="other-host")
    recorded: list[tuple[int, int]] = []
    outcome = flow_supervision.stop_supervised_flow(
        tmp_path, "far", host="h1", alive=_always_alive, send_signal=_recording_sender(recorded)
    )
    assert outcome == flow_supervision.StopOutcome("far", 4321, flow_supervision.STOP_OUTCOME_OTHER_HOST)
    assert recorded == []


def test_stop_maps_process_lookup_error_to_not_running(tmp_path: Path) -> None:
    _claim_lease(tmp_path, "racer", 4321)

    def vanish_before_signal(_pid: int, _sig: int) -> None:
        raise ProcessLookupError

    outcome = flow_supervision.stop_supervised_flow(
        tmp_path, "racer", host="h1", alive=_always_alive, send_signal=vanish_before_signal
    )
    assert outcome == flow_supervision.StopOutcome("racer", 4321, flow_supervision.STOP_OUTCOME_NOT_RUNNING)


def test_stop_reports_dead_pid_not_running(tmp_path: Path) -> None:
    _claim_lease(tmp_path, "dead", 4321)
    recorded: list[tuple[int, int]] = []
    outcome = flow_supervision.stop_supervised_flow(
        tmp_path, "dead", host="h1", alive=_never_alive, send_signal=_recording_sender(recorded)
    )
    assert outcome == flow_supervision.StopOutcome("dead", 4321, flow_supervision.STOP_OUTCOME_NOT_RUNNING)
    assert recorded == []


def test_stop_reports_absent_slug_unknown(tmp_path: Path) -> None:
    recorded: list[tuple[int, int]] = []
    outcome = flow_supervision.stop_supervised_flow(
        tmp_path, "ghost", host="h1", alive=_always_alive, send_signal=_recording_sender(recorded)
    )
    assert outcome.outcome == flow_supervision.STOP_OUTCOME_UNKNOWN
    assert recorded == []


def test_stop_never_deletes_the_lease(tmp_path: Path) -> None:
    _claim_lease(tmp_path, "keeper", 4321)
    flow_supervision.stop_supervised_flow(
        tmp_path, "keeper", host="h1", alive=_always_alive, send_signal=lambda *_: None
    )
    assert [lease.slot_id for lease in active_leases(tmp_path)] == ["flow-keeper"]
    _claim_lease(tmp_path, "far", 4321, host="other-host")
    flow_supervision.stop_supervised_flow(
        tmp_path, "far", host="h1", alive=_always_alive, send_signal=_recording_sender([])
    )
    flow_supervision.stop_supervised_flow(
        tmp_path, "keeper", host="h1", alive=_never_alive, send_signal=_recording_sender([])
    )
    flow_supervision.stop_supervised_flow(
        tmp_path, "absent", host="h1", alive=_always_alive, send_signal=_recording_sender([])
    )
    slot_ids = {lease.slot_id for lease in active_leases(tmp_path)}
    assert slot_ids == {"flow-keeper", "flow-far"}
