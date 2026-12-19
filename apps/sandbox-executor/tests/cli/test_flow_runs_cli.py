from __future__ import annotations

import json
import os
import socket
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.cli import main
from sandbox_executor.orchestration import flow_supervision
from sandbox_executor.orchestration.flow_lease import owner_text
from sandbox_executor.orchestration.slot_keeper import SlotQueueItem, claim_card_lease

HERE = socket.gethostname()


def _main(argv: list[str]) -> int:
    try:
        main(argv)
    except SystemExit as exit_info:
        return int(exit_info.code or 0)
    return 0


def _list_argv(lease_dir: Path, *extra: str) -> list[str]:
    return ["flow-runs", "list", "--lease-dir", str(lease_dir), *extra]


def _seed_lease(lease_dir: Path, slot_id: str, pid: int, runtime: str = "hosted", host: str = HERE) -> None:
    assert claim_card_lease(lease_dir, SlotQueueItem(slot_id), owner_text(pid, runtime, host)) is not None


def _stub_stop_outcome(monkeypatch: pytest.MonkeyPatch, outcome: str) -> None:
    def recorded_stop(lease_dir: Any, slug: str, *, host: str) -> flow_supervision.StopOutcome:
        assert host == HERE
        return flow_supervision.StopOutcome(slug=slug, pid=4242, outcome=outcome)

    monkeypatch.setattr(flow_supervision, "stop_supervised_flow", recorded_stop)


def test_list_prints_one_line_per_supervised_flow(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _seed_lease(tmp_path, "flow-alpha", os.getpid(), runtime="local")
    _seed_lease(tmp_path, "flow-remote", 424242, host="other-box")
    assert _main(_list_argv(tmp_path)) == 0
    printed = capsys.readouterr().out.splitlines()
    assert printed == [
        f"alpha  pid={os.getpid()}  runtime=local  host={HERE}  alive=true",
        "remote  pid=424242  runtime=hosted  host=other-box  alive=true",
    ]


def test_list_json_prints_the_supervised_flow_array(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _seed_lease(tmp_path, "flow-alpha", os.getpid())
    assert _main(_list_argv(tmp_path, "--json")) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == [
        {
            "slug": "alpha",
            "slot_id": "flow-alpha",
            "pid": os.getpid(),
            "runtime": "hosted",
            "host": HERE,
            "alive": True,
        }
    ]


def test_an_empty_registry_reports_no_supervised_flows_and_exits_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _main(_list_argv(tmp_path / "empty")) == 0
    assert capsys.readouterr().out.strip() == "no supervised flows."


def test_attach_prints_the_last_n_lines_of_the_slug_log(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    log_path = tmp_path / "tailed.log"
    log_path.write_text("".join(f"line {index}\n" for index in range(10)), encoding="utf-8")
    argv = [
        "--flow-log-dir",
        str(tmp_path),
        "flow-runs",
        "attach",
        "tailed",
        "--tail",
        "3",
        "--lease-dir",
        str(tmp_path),
    ]
    assert _main(argv) == 0
    assert capsys.readouterr().out.splitlines() == ["line 7", "line 8", "line 9"]


def test_attach_of_a_leased_flow_without_a_log_exits_zero(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _seed_lease(tmp_path, "flow-quiet", os.getpid())
    argv = ["--flow-log-dir", str(tmp_path / "logs"), "flow-runs", "attach", "quiet", "--lease-dir", str(tmp_path)]
    assert _main(argv) == 0
    assert capsys.readouterr().out == ""


def test_attach_of_an_unknown_slug_exits_two(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    argv = ["--flow-log-dir", str(tmp_path), "flow-runs", "attach", "ghost", "--lease-dir", str(tmp_path)]
    assert _main(argv) == 2
    assert capsys.readouterr().out.strip() == "unknown flow slug: ghost"


def test_attach_refuses_a_slug_that_would_escape_the_log_directory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    escape_slug = f"../{tmp_path.name}-outside"
    outside = tmp_path.parent / f"{tmp_path.name}-outside.log"
    outside.write_text("secret line\n", encoding="utf-8")
    try:
        argv = ["--flow-log-dir", str(tmp_path), "flow-runs", "attach", escape_slug, "--lease-dir", str(tmp_path)]
        assert _main(argv) == 2
        assert capsys.readouterr().out.strip() == f"unknown flow slug: {escape_slug}"
    finally:
        outside.unlink(missing_ok=True)


def test_stop_exits_zero_when_the_flow_was_signalled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _stub_stop_outcome(monkeypatch, flow_supervision.STOP_SIGNALLED)
    assert _main(["flow-runs", "stop", "target", "--lease-dir", str(tmp_path)]) == 0
    assert capsys.readouterr().out.strip() == "target: signalled"


def test_stop_exits_one_for_not_running_and_other_host(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _stub_stop_outcome(monkeypatch, flow_supervision.STOP_NOT_RUNNING)
    assert _main(["flow-runs", "stop", "dead", "--lease-dir", str(tmp_path)]) == 1
    assert capsys.readouterr().out.strip() == "dead: not_running"
    _stub_stop_outcome(monkeypatch, flow_supervision.STOP_OTHER_HOST)
    assert _main(["flow-runs", "stop", "far", "--lease-dir", str(tmp_path)]) == 1
    assert capsys.readouterr().out.strip() == "far: other_host"


def test_stop_exits_two_for_an_unknown_slug(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _stub_stop_outcome(monkeypatch, flow_supervision.STOP_UNKNOWN)
    assert _main(["flow-runs", "stop", "ghost", "--lease-dir", str(tmp_path)]) == 2
    assert capsys.readouterr().out.strip() == "ghost: unknown"


def test_stop_exits_two_for_a_denied_signal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _stub_stop_outcome(monkeypatch, flow_supervision.STOP_DENIED)
    assert _main(["flow-runs", "stop", "locked", "--lease-dir", str(tmp_path)]) == 2
    assert capsys.readouterr().out.strip() == "locked: denied"


def test_a_lease_claimed_by_one_invocation_is_listed_by_a_separate_main_call(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _main(_list_argv(tmp_path)) == 0
    assert capsys.readouterr().out.strip() == "no supervised flows."
    _seed_lease(tmp_path, "flow-cross", os.getpid())
    assert _main(_list_argv(tmp_path)) == 0
    printed = capsys.readouterr().out.splitlines()
    assert len(printed) == 1
    assert printed[0].startswith(f"cross  pid={os.getpid()}")
