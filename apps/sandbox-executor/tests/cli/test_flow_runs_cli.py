from __future__ import annotations

import json
import os
import signal
import socket
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.cli import main
from sandbox_executor.orchestration import flow_lease, flow_supervision, slot_keeper
from sandbox_executor.orchestration.slot_keeper import SlotQueueItem


def _seed_lease(lease_dir: Path, slug: str, pid: int, host: str | None = None) -> None:
    owner_host = socket.gethostname() if host is None else host
    lease = slot_keeper.claim_card_lease(
        lease_dir,
        SlotQueueItem(slot_id=flow_lease.flow_slot_id(slug)),
        flow_lease.owner_text(pid, flow_lease.RUNTIME_HOSTED, owner_host),
    )
    assert lease is not None


def _write_log(log_dir: Path, slug: str, lines: list[str]) -> None:
    with open(log_dir / f"{slug}.log", "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def _patch_stop_sender(
    monkeypatch: pytest.MonkeyPatch, recorded: list[tuple[int, int]], alive: Callable[[int], bool]
) -> None:
    real_stop = flow_supervision.stop_supervised_flow

    def stop_without_real_signal(lease_dir: Any, slug: str, *, host: str) -> flow_supervision.StopOutcome:
        def record(pid: int, sig: int) -> None:
            recorded.append((pid, sig))

        return real_stop(lease_dir, slug, host=host, alive=alive, send_signal=record)

    monkeypatch.setattr(flow_supervision, "stop_supervised_flow", stop_without_real_signal)


def test_list_prints_one_line_per_leased_flow(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _seed_lease(tmp_path, "alpha", os.getpid())
    with pytest.raises(SystemExit) as exit_info:
        main(["flow-runs", "list", "--lease-dir", str(tmp_path)])
    assert exit_info.value.code == 0
    printed = capsys.readouterr().out.splitlines()
    assert len(printed) == 1
    assert printed[0].startswith(
        f"alpha  pid={os.getpid()}  runtime={flow_lease.RUNTIME_HOSTED}  host={socket.gethostname()}  alive=true"
    )


def test_list_json_prints_array_of_flow_dicts(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _seed_lease(tmp_path, "beta", os.getpid())
    with pytest.raises(SystemExit) as exit_info:
        main(["flow-runs", "list", "--json", "--lease-dir", str(tmp_path)])
    assert exit_info.value.code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == [
        {
            "slug": "beta",
            "slot_id": "flow-beta",
            "pid": os.getpid(),
            "runtime": flow_lease.RUNTIME_HOSTED,
            "host": socket.gethostname(),
            "alive": True,
        }
    ]


def test_list_empty_registry_reports_no_supervised_flows(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    empty = tmp_path / "no-leases"
    with pytest.raises(SystemExit) as exit_info:
        main(["flow-runs", "list", "--lease-dir", str(empty)])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.strip() == "no supervised flows."


def test_attach_prints_requested_tail_of_slug_log(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    _write_log(log_dir, "tailing", [f"line {index}" for index in range(10)])
    _seed_lease(tmp_path / "leases", "tailing", 4321)
    with pytest.raises(SystemExit) as exit_info:
        main(
            [
                "--flow-log-dir",
                str(log_dir),
                "flow-runs",
                "attach",
                "tailing",
                "--tail",
                "3",
                "--lease-dir",
                str(tmp_path / "leases"),
            ]
        )
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.splitlines() == ["line 7", "line 8", "line 9"]


def test_attach_known_log_without_lease_still_prints_tail(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_log(tmp_path, "orphan", ["only line"])
    with pytest.raises(SystemExit) as exit_info:
        main(
            ["--flow-log-dir", str(tmp_path), "flow-runs", "attach", "orphan", "--lease-dir", str(tmp_path / "leases")]
        )
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.splitlines() == ["only line"]


def test_attach_unknown_slug_exits_with_two(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(
            [
                "--flow-log-dir",
                str(tmp_path),
                "flow-runs",
                "attach",
                "ghost",
                "--lease-dir",
                str(tmp_path / "leases"),
            ]
        )
    assert exit_info.value.code == 2
    assert capsys.readouterr().out.strip() == "unknown flow slug: ghost"


def test_attach_leased_slug_without_resolvable_log_directory_exits_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _seed_lease(tmp_path / "leases", "leased-no-log", 4321)
    with pytest.raises(SystemExit) as exit_info:
        main(["flow-runs", "attach", "leased-no-log", "--lease-dir", str(tmp_path / "leases")])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out == ""


def test_stop_signals_live_same_host_flow_and_exits_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_lease(tmp_path, "runner", 4321)
    recorded: list[tuple[int, int]] = []
    _patch_stop_sender(monkeypatch, recorded, lambda _pid: True)
    with pytest.raises(SystemExit) as exit_info:
        main(["flow-runs", "stop", "runner", "--lease-dir", str(tmp_path)])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.strip() == "runner: signalled"
    assert recorded == [(4321, signal.SIGTERM)]


def test_stop_dead_flow_exits_with_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_lease(tmp_path, "dead", 4321)
    recorded: list[tuple[int, int]] = []
    _patch_stop_sender(monkeypatch, recorded, lambda _pid: False)
    with pytest.raises(SystemExit) as exit_info:
        main(["flow-runs", "stop", "dead", "--lease-dir", str(tmp_path)])
    assert exit_info.value.code == 1
    assert capsys.readouterr().out.strip() == "dead: not_running"
    assert recorded == []


def test_stop_other_host_flow_exits_with_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_lease(tmp_path, "far", 4321, host="other-host")
    recorded: list[tuple[int, int]] = []
    _patch_stop_sender(monkeypatch, recorded, lambda _pid: True)
    with pytest.raises(SystemExit) as exit_info:
        main(["flow-runs", "stop", "far", "--lease-dir", str(tmp_path)])
    assert exit_info.value.code == 1
    assert capsys.readouterr().out.strip() == "far: other_host"
    assert recorded == []


def test_stop_unknown_slug_exits_with_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded: list[tuple[int, int]] = []
    _patch_stop_sender(monkeypatch, recorded, lambda _pid: True)
    with pytest.raises(SystemExit) as exit_info:
        main(["flow-runs", "stop", "ghost", "--lease-dir", str(tmp_path)])
    assert exit_info.value.code == 2
    assert capsys.readouterr().out.strip() == "ghost: unknown"
    assert recorded == []


def test_registry_written_by_one_invocation_is_listed_by_another(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as first_exit:
        main(["flow-runs", "list", "--lease-dir", str(tmp_path)])
    assert first_exit.value.code == 0
    assert capsys.readouterr().out.strip() == "no supervised flows."
    _seed_lease(tmp_path, "cross-shell", 4321)
    with pytest.raises(SystemExit) as second_exit:
        main(["flow-runs", "list", "--lease-dir", str(tmp_path)])
    assert second_exit.value.code == 0
    printed = capsys.readouterr().out.splitlines()
    assert len(printed) == 1
    assert printed[0].startswith("cross-shell  pid=4321")
