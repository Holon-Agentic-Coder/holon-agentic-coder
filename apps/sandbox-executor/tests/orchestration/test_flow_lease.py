from __future__ import annotations

import ast
import logging
import os
import sys
import time
from pathlib import Path

import pytest
from sandbox_executor import local_llm
from sandbox_executor.orchestration import flow_lease, slot_keeper
from sandbox_executor.orchestration.flow_lease import (
    DEFAULT_HOSTED_FLOW_CAP,
    DEFAULT_LOCAL_FLOW_CAP,
    HOSTED_FLOW_CAP_ENV,
    LOCAL_FLOW_CAP_ENV,
    RUNTIME_HOSTED,
    RUNTIME_LOCAL,
    FlowLeaseRefused,
    FlowLeaseRequest,
    claim_flow_lease,
    default_cap,
    flow_slot_id,
    held_flow_lease,
    owner_text,
    parse_owner,
    pid_alive,
    resolve_flow_cap,
    runtime_for_launch,
    sweep_dead_leases,
)
from sandbox_executor.orchestration.slot_keeper import SlotQueueItem, active_leases, claim_card_lease

_START = time.time()
_REAL_RUNTIME_LEASES = flow_lease._runtime_leases
_ALLOWED_PROJECT_IMPORTS = {
    "sandbox_executor.env_resolve",
    "sandbox_executor.local_llm",
    "sandbox_executor.orchestration.slot_keeper",
}


@pytest.fixture(autouse=True)
def _no_flow_cap_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(LOCAL_FLOW_CAP_ENV, raising=False)
    monkeypatch.delenv(HOSTED_FLOW_CAP_ENV, raising=False)


def _request(
    slug: str, runtime: str = RUNTIME_HOSTED, cap: int = 8, pid: int = 1001, host: str = "h1"
) -> FlowLeaseRequest:
    return FlowLeaseRequest(slug=slug, runtime=runtime, cap=cap, host=host, pid=pid)


def _always_alive(_pid: int) -> bool:
    return True


def _never_alive(_pid: int) -> bool:
    return False


def _slot_ids(lease_dir: Path) -> list[str]:
    return [lease.slot_id for lease in active_leases(lease_dir)]


def test_flow_slot_id_is_a_safe_token() -> None:
    for slug in ("../../etc", "a b/c", "///", "", "ok-slug", "é"):
        slot_id = flow_slot_id(slug)
        assert slot_keeper._SAFE_SLOT_ID.fullmatch(slot_id)
        assert slot_id.startswith("flow-")
    assert flow_slot_id("///") == "flow-task"
    assert flow_slot_id("ok-slug") == "flow-ok-slug"


def test_owner_round_trip_and_rejects_foreign_owners() -> None:
    assert parse_owner(owner_text(42, "local", "h1")) == (42, "local", "h1")
    foreign = (
        "slot-keeper",
        "holon-flow pid=0 runtime=hosted host=h",
        "holon-flow pid=-1 runtime=hosted host=h",
        "holon-flow pid=5 runtime=gpu host=h",
        "holon-flow pid=5 runtime=hosted host=h ",
        "holon-flow pid=5 runtime=hosted host=",
    )
    for owner in foreign:
        assert parse_owner(owner) is None


def test_claim_creates_an_exclusive_lease_file(tmp_path: Path) -> None:
    request = _request("demo")
    claim_flow_lease(tmp_path, request, alive=_always_alive)
    assert (tmp_path / "flow-demo.lease.json").is_file()
    (lease,) = active_leases(tmp_path)
    assert parse_owner(lease.owner) == (1001, RUNTIME_HOSTED, "h1")


def test_second_claim_for_the_same_slug_is_refused_naming_the_holder(tmp_path: Path) -> None:
    claim_flow_lease(tmp_path, _request("demo", pid=1001), alive=_always_alive)
    with pytest.raises(FlowLeaseRefused) as refused:
        claim_flow_lease(tmp_path, _request("demo", pid=2002), alive=_always_alive)
    message = str(refused.value)
    assert "flow-demo" in message
    assert "pid 1001" in message
    assert "h1" in message


def test_claim_refused_at_the_hosted_cap_names_the_holders(tmp_path: Path) -> None:
    claim_flow_lease(tmp_path, _request("one", cap=2, pid=11), alive=_always_alive, now=_START + 100)
    claim_flow_lease(tmp_path, _request("two", cap=2, pid=22), alive=_always_alive, now=_START + 101)
    with pytest.raises(FlowLeaseRefused) as refused:
        claim_flow_lease(tmp_path, _request("three", cap=2, pid=33), alive=_always_alive, now=_START + 102)
    message = str(refused.value)
    for fragment in ("2", "hosted", "flow-one", "pid 11", "flow-two", "pid 22"):
        assert fragment in message
    assert _slot_ids(tmp_path) == ["flow-one", "flow-two"]


def test_local_cap_of_one_refuses_a_second_local_flow_while_hosted_flows_still_claim(tmp_path: Path) -> None:
    claim_flow_lease(tmp_path, _request("local-a", runtime=RUNTIME_LOCAL, cap=1, pid=11), alive=_always_alive)
    with pytest.raises(FlowLeaseRefused, match="local"):
        claim_flow_lease(tmp_path, _request("local-b", runtime=RUNTIME_LOCAL, cap=1, pid=12), alive=_always_alive)
    claim_flow_lease(tmp_path, _request("hosted-a", cap=8, pid=13), alive=_always_alive)
    assert _slot_ids(tmp_path) == ["flow-hosted-a", "flow-local-a"]


def test_dead_pid_lease_is_swept_and_the_slot_is_claimed(tmp_path: Path) -> None:
    claim_flow_lease(tmp_path, _request("demo", pid=777), alive=_always_alive)
    claim_flow_lease(tmp_path, _request("demo", pid=888), alive=lambda pid: pid != 777)
    (lease,) = active_leases(tmp_path)
    assert parse_owner(lease.owner) == (888, RUNTIME_HOSTED, "h1")


def test_live_pid_lease_is_not_swept(tmp_path: Path) -> None:
    claim_flow_lease(tmp_path, _request("demo"), alive=_always_alive)
    assert sweep_dead_leases(tmp_path, host="h1", alive=_always_alive) == []
    assert (tmp_path / "flow-demo.lease.json").is_file()
    assert pid_alive(os.getpid())


def test_lease_of_another_host_is_never_swept(tmp_path: Path) -> None:
    claim_flow_lease(tmp_path, _request("demo", host="h2"), alive=_always_alive)
    assert sweep_dead_leases(tmp_path, host="h1", alive=_never_alive) == []
    assert _slot_ids(tmp_path) == ["flow-demo"]


def test_lease_with_an_unparseable_owner_counts_as_hosted_and_is_never_swept(tmp_path: Path) -> None:
    claim_card_lease(tmp_path, SlotQueueItem("watch-1"), "slot-keeper")
    assert sweep_dead_leases(tmp_path, host="h1", alive=_never_alive) == []
    with pytest.raises(FlowLeaseRefused, match="watch-1"):
        claim_flow_lease(tmp_path, _request("hosted", cap=1), alive=_never_alive)
    claim_flow_lease(tmp_path, _request("local", runtime=RUNTIME_LOCAL, cap=1), alive=_never_alive)
    assert _slot_ids(tmp_path) == ["flow-local", "watch-1"]


def test_context_manager_releases_on_normal_exit(tmp_path: Path) -> None:
    with held_flow_lease(tmp_path, _request("demo"), alive=_always_alive) as lease:
        assert _slot_ids(tmp_path) == [lease.slot_id]
    assert active_leases(tmp_path) == []


def test_context_manager_releases_when_the_body_raises(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="boom"), held_flow_lease(tmp_path, _request("demo"), alive=_always_alive):
        raise ValueError("boom")
    assert active_leases(tmp_path) == []


def _blind_first_count(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def counted_after_the_first_call(lease_dir: Path, runtime: str, now: float | None) -> list[slot_keeper.SlotLease]:
        calls.append(1)
        return [] if len(calls) == 1 else _REAL_RUNTIME_LEASES(lease_dir, runtime, now)

    monkeypatch.setattr(flow_lease, "_runtime_leases", counted_after_the_first_call)


def test_claim_over_the_cap_after_a_race_leaves_exactly_cap_leases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # why: slugs sort in publish order so a coarse ctime tie still breaks toward the earlier publisher
    first = _request("a-first", cap=1, pid=11)
    claim_flow_lease(tmp_path / "late", first, alive=_always_alive, now=_START + 100)
    _blind_first_count(monkeypatch)
    with pytest.raises(FlowLeaseRefused, match="flow-a-first"):
        claim_flow_lease(tmp_path / "late", _request("b-second", cap=1, pid=22), alive=_always_alive, now=_START + 200)
    assert _slot_ids(tmp_path / "late") == ["flow-a-first"]


def test_race_recount_ranks_by_publish_order_not_acquired_at(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = _request("a-first", cap=1, pid=11)
    claim_card_lease(tmp_path, SlotQueueItem(first.slot_id), first.owner, now=_START + 300)
    _blind_first_count(monkeypatch)
    with pytest.raises(FlowLeaseRefused, match="flow-a-first"):
        claim_flow_lease(tmp_path, _request("b-second", cap=1, pid=22), alive=_always_alive, now=_START + 50)
    assert _slot_ids(tmp_path) == ["flow-a-first"]


def test_sweep_keeps_a_lease_replaced_after_the_listing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    claim_flow_lease(tmp_path, _request("demo", pid=777), alive=_always_alive)
    stale = active_leases(tmp_path)
    slot_keeper.release_card_lease(tmp_path, "flow-demo")
    claim_flow_lease(tmp_path, _request("demo", pid=888), alive=_always_alive)
    monkeypatch.setattr(flow_lease, "active_leases", lambda _lease_dir: stale)
    assert sweep_dead_leases(tmp_path, host="h1", alive=lambda pid: pid != 777) == []
    (lease,) = slot_keeper.active_leases(tmp_path)
    assert parse_owner(lease.owner) == (888, RUNTIME_HOSTED, "h1")


def test_sweep_keeps_a_lease_replaced_between_the_read_and_the_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = _request("demo", pid=777)
    claim_card_lease(tmp_path, SlotQueueItem(request.slot_id), request.owner, now=_START)
    real_read = slot_keeper._read_lease_with_stamp

    def read_then_replace(path: Path) -> tuple[slot_keeper.SlotLease | None, tuple[int, int] | None]:
        observed = real_read(path)
        # why: renaming keeps the old inode allocated so the replacement can never reuse its number
        path.rename(path.with_name("displaced.json"))
        claim_card_lease(tmp_path, SlotQueueItem(request.slot_id), request.owner, now=_START)
        return observed

    monkeypatch.setattr(flow_lease, "_read_lease_with_stamp", read_then_replace)
    assert sweep_dead_leases(tmp_path, host="h1", alive=_never_alive) == []
    assert _slot_ids(tmp_path) == ["flow-demo"]


def test_sweep_releases_an_unchanged_dead_lease(tmp_path: Path) -> None:
    claim_flow_lease(tmp_path, _request("demo", pid=777), alive=_always_alive)
    assert sweep_dead_leases(tmp_path, host="h1", alive=_never_alive) == ["flow-demo"]
    assert active_leases(tmp_path) == []


def test_default_caps_are_8_hosted_and_1_local() -> None:
    assert (DEFAULT_HOSTED_FLOW_CAP, DEFAULT_LOCAL_FLOW_CAP) == (8, 1)
    assert default_cap(RUNTIME_HOSTED) == 8
    assert default_cap(RUNTIME_LOCAL) == 1


def test_runtime_follows_the_local_model_request(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(local_llm.ENV_LOCAL_MODE, "1")
    assert runtime_for_launch() == RUNTIME_LOCAL
    monkeypatch.delenv(local_llm.ENV_LOCAL_MODE)
    assert runtime_for_launch() == RUNTIME_HOSTED


def _imported_modules(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
    return names


def _is_allowed_import(name: str) -> bool:
    if name.split(".")[0] in sys.stdlib_module_names:
        return True
    return name in _ALLOWED_PROJECT_IMPORTS or name.rsplit(".", 1)[0] in _ALLOWED_PROJECT_IMPORTS


def test_no_llm_module_is_imported() -> None:
    tree = ast.parse(Path(flow_lease.__file__).read_text(encoding="utf-8"))
    imported = _imported_modules(tree)
    assert imported
    assert [name for name in sorted(imported) if not _is_allowed_import(name)] == []


def test_unset_variables_keep_the_defaults() -> None:
    assert resolve_flow_cap(RUNTIME_LOCAL, None) == 1
    assert resolve_flow_cap(RUNTIME_HOSTED, None) == 8


def test_local_variable_sets_the_local_cap_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(LOCAL_FLOW_CAP_ENV, " 3 ")
    assert resolve_flow_cap(RUNTIME_LOCAL, None) == 3
    assert resolve_flow_cap(RUNTIME_HOSTED, None) == 8


def test_hosted_variable_sets_the_hosted_cap_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(HOSTED_FLOW_CAP_ENV, "12")
    assert resolve_flow_cap(RUNTIME_HOSTED, None) == 12
    assert resolve_flow_cap(RUNTIME_LOCAL, None) == 1


def test_flag_beats_the_variable_for_both_runtimes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(LOCAL_FLOW_CAP_ENV, "3")
    monkeypatch.setenv(HOSTED_FLOW_CAP_ENV, "12")
    assert resolve_flow_cap(RUNTIME_LOCAL, 2) == 2
    assert resolve_flow_cap(RUNTIME_HOSTED, 5) == 5


def test_an_explicit_env_mapping_is_read_instead_of_the_process_environment() -> None:
    env = {LOCAL_FLOW_CAP_ENV: "4", HOSTED_FLOW_CAP_ENV: "10"}
    assert resolve_flow_cap(RUNTIME_LOCAL, None, env=env) == 4
    assert resolve_flow_cap(RUNTIME_HOSTED, None, env=env) == 10


@pytest.mark.parametrize("raw", ["abc", "0", "-2", ""])
@pytest.mark.parametrize(
    ("runtime", "name", "default"),
    [(RUNTIME_LOCAL, LOCAL_FLOW_CAP_ENV, 1), (RUNTIME_HOSTED, HOSTED_FLOW_CAP_ENV, 8)],
)
def test_invalid_or_below_one_variable_falls_back_to_the_default_with_a_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, raw: str, runtime: str, name: str, default: int
) -> None:
    monkeypatch.setenv(name, raw)
    caplog.set_level(logging.WARNING, logger=flow_lease.__name__)
    assert resolve_flow_cap(runtime, None) == default
    (record,) = [record for record in caplog.records if record.name == flow_lease.__name__]
    assert record.levelno == logging.WARNING
    assert name in record.getMessage()
    assert repr(raw) in record.getMessage()
