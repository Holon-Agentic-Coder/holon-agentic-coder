from __future__ import annotations

import signal
from collections.abc import Callable
from pathlib import Path

from sandbox_executor.orchestration import flow_supervision
from sandbox_executor.orchestration.flow_lease import owner_text
from sandbox_executor.orchestration.slot_keeper import (
    SlotQueueItem,
    active_leases,
    claim_card_lease,
)

LOCAL_HOST = "test-host"


def _seed_lease(
    lease_dir: Path,
    slot_id: str,
    owner: str,
) -> None:
    assert claim_card_lease(lease_dir, SlotQueueItem(slot_id), owner) is not None


def test_list_parses_owners_and_sorts_by_slot_id(tmp_path: Path) -> None:
    _seed_lease(tmp_path, "flow-zebra", owner_text(4242, "hosted", LOCAL_HOST))
    _seed_lease(tmp_path, "flow-alpha", owner_text(101, "local", LOCAL_HOST))
    flows = flow_supervision.list_supervised_flows(tmp_path, host=LOCAL_HOST, alive=lambda pid: True)
    assert [flow.slot_id for flow in flows] == ["flow-alpha", "flow-zebra"]
    alpha = flows[0]
    assert (alpha.slug, alpha.pid, alpha.runtime, alpha.host, alpha.alive) == ("alpha", 101, "local", LOCAL_HOST, True)
    assert alpha.to_dict() == {
        "slug": "alpha",
        "slot_id": "flow-alpha",
        "pid": 101,
        "runtime": "local",
        "host": LOCAL_HOST,
        "alive": True,
    }


def test_list_skips_a_foreign_owner_string(tmp_path: Path) -> None:
    _seed_lease(tmp_path, "slot-keeper", "slot-keeper")
    _seed_lease(tmp_path, "flow-mine", owner_text(7, "hosted", LOCAL_HOST))
    flows = flow_supervision.list_supervised_flows(tmp_path, host=LOCAL_HOST)
    assert [flow.slot_id for flow in flows] == ["flow-mine"]


def test_list_marks_a_dead_pid_not_alive(tmp_path: Path) -> None:
    _seed_lease(tmp_path, "flow-dead", owner_text(99, "hosted", LOCAL_HOST))
    flows = flow_supervision.list_supervised_flows(tmp_path, host=LOCAL_HOST, alive=lambda pid: pid == 1)
    assert flows[0].alive is False


def test_list_reports_another_hosts_lease_alive_without_probing(tmp_path: Path) -> None:
    _seed_lease(tmp_path, "flow-far", owner_text(55, "hosted", "other-box"))
    probed: list[int] = []

    def record_probe(pid: int) -> bool:
        probed.append(pid)
        return True

    flows = flow_supervision.list_supervised_flows(tmp_path, host=LOCAL_HOST, alive=record_probe)
    assert flows[0].alive is True
    assert probed == []


def _record_signals(sent: list[tuple[int, int]]) -> Callable[[int, int], None]:
    def record(pid: int, sig: int) -> None:
        sent.append((pid, sig))

    return record


def test_stop_signals_a_live_same_host_pid_with_sigterm_and_keeps_the_lease(tmp_path: Path) -> None:
    owner = owner_text(31337, "hosted", LOCAL_HOST)
    _seed_lease(tmp_path, "flow-target", owner)
    sent: list[tuple[int, int]] = []
    outcome = flow_supervision.stop_supervised_flow(
        tmp_path, "target", host=LOCAL_HOST, alive=lambda pid: True, send_signal=_record_signals(sent)
    )
    assert outcome == flow_supervision.StopOutcome(slug="target", pid=31337, outcome=flow_supervision.STOP_SIGNALLED)
    assert sent == [(31337, signal.SIGTERM)]
    assert [lease.slot_id for lease in active_leases(tmp_path)] == ["flow-target"]


def test_stop_refuses_another_hosts_flow(tmp_path: Path) -> None:
    _seed_lease(tmp_path, "flow-far", owner_text(88, "hosted", "other-box"))
    sent: list[tuple[int, int]] = []
    outcome = flow_supervision.stop_supervised_flow(tmp_path, "far", host=LOCAL_HOST, send_signal=_record_signals(sent))
    assert outcome.outcome == flow_supervision.STOP_OTHER_HOST
    assert outcome.pid == 88
    assert sent == []


def test_stop_reports_not_running_for_a_dead_pid(tmp_path: Path) -> None:
    _seed_lease(tmp_path, "flow-dead", owner_text(606, "hosted", LOCAL_HOST))
    sent: list[tuple[int, int]] = []
    outcome = flow_supervision.stop_supervised_flow(
        tmp_path, "dead", host=LOCAL_HOST, alive=lambda pid: False, send_signal=_record_signals(sent)
    )
    assert outcome.outcome == flow_supervision.STOP_NOT_RUNNING
    assert sent == []
    assert [lease.slot_id for lease in active_leases(tmp_path)] == ["flow-dead"]


def test_stop_reports_not_running_when_the_pid_vanishes_before_the_signal(tmp_path: Path) -> None:
    _seed_lease(tmp_path, "flow-raced", owner_text(707, "hosted", LOCAL_HOST))

    def vanish(pid: int, sig: int) -> None:
        raise ProcessLookupError(pid)

    outcome = flow_supervision.stop_supervised_flow(
        tmp_path, "raced", host=LOCAL_HOST, alive=lambda pid: True, send_signal=vanish
    )
    assert outcome == flow_supervision.StopOutcome(slug="raced", pid=707, outcome=flow_supervision.STOP_NOT_RUNNING)
    assert [lease.slot_id for lease in active_leases(tmp_path)] == ["flow-raced"]


def test_stop_reports_not_running_when_the_signal_is_denied(tmp_path: Path) -> None:
    _seed_lease(tmp_path, "flow-locked", owner_text(717, "hosted", LOCAL_HOST))

    def denied(pid: int, sig: int) -> None:
        raise PermissionError(pid)

    outcome = flow_supervision.stop_supervised_flow(
        tmp_path, "locked", host=LOCAL_HOST, alive=lambda pid: True, send_signal=denied
    )
    assert outcome == flow_supervision.StopOutcome(slug="locked", pid=717, outcome=flow_supervision.STOP_NOT_RUNNING)


def test_stop_reports_unknown_for_an_absent_slug(tmp_path: Path) -> None:
    outcome = flow_supervision.stop_supervised_flow(tmp_path, "ghost", host=LOCAL_HOST)
    assert outcome.outcome == flow_supervision.STOP_UNKNOWN
    assert active_leases(tmp_path) == []
