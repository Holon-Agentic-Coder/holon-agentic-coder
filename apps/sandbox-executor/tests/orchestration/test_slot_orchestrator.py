from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from sandbox_executor.orchestration.github_budget import GitHubRequestBudget
from sandbox_executor.orchestration.host_limits import HostReading
from sandbox_executor.orchestration.launch_ledger import LaunchLedger
from sandbox_executor.orchestration.slot_orchestrator import (
    CAUSE_ENTRY_SKIPPED,
    CAUSE_HOST_LIMIT,
    CAUSE_QUEUE_EMPTY,
    LaunchedChild,
    OrchestratorSeams,
    SlotOrchestrator,
    SubprocessLauncher,
    _child_env,
)
from sandbox_executor.orchestration.slot_table import SlotRow, SlotTableError

SECRET_VALUE = "ghp_super_secret_value"
_LAUNCH_HOOK = Callable[[SlotRow, dict[str, str]], "int | None"]


def _write_table(tmp_path: Path, rows: list[dict[str, object]]) -> Path:
    path = tmp_path / "slots.json"
    path.write_text(json.dumps(rows), encoding="utf-8")
    return path


def _slot_row(slot_id: str, **overrides: object) -> dict[str, object]:
    row = {
        "slot_id": slot_id,
        "agent": "pi-agent/test",
        "model": "m1",
        "runner_class": "local",
        "env_var_names": ["RUNNER_TOKEN"],
        "enabled": True,
    }
    row.update(overrides)
    return row


def _card(entry_id: str, files: list[str] | None = None) -> dict[str, object]:
    return {"entry_id": entry_id, "files": files or [], "launch_ready": True}


class _FakeLauncher:
    # why: the hook returns None for a child still running and an exit code for one that already exited, which is
    # why: exactly what the real launcher's retained handle reports after the grace window
    def __init__(self, on_launch: _LAUNCH_HOOK) -> None:
        self.reaped = 0
        self.exit_codes: dict[str, int | None] = {}
        self._on_launch = on_launch

    def launch(self, row: SlotRow, child_env: dict[str, str]) -> LaunchedChild:
        self.exit_codes[row.slot_id] = self._on_launch(row, child_env)
        return LaunchedChild(poll=lambda: self.exit_codes.get(row.slot_id))

    def reap(self) -> dict[str, int]:
        self.reaped += 1
        return {slot: code for slot, code in self.exit_codes.items() if code is not None}


class _FakeSeams:
    def __init__(
        self, *, cards: list[dict[str, object]] | None = None, budget: GitHubRequestBudget | None = None
    ) -> None:
        self.launches: list[tuple[str, dict[str, str]]] = []
        self.slept: list[float] = []
        self.launcher = _FakeLauncher(self._record_launch)
        self._cards = cards if cards is not None else []
        self._budget = budget

    def _record_launch(self, row: SlotRow, child_env: dict[str, str]) -> int | None:
        self.launches.append((row.slot_id, child_env))
        return None

    def seams(self, **overrides: object) -> OrchestratorSeams:
        launcher = overrides.pop("launcher", None) or self.launcher
        if callable(launcher):
            launcher = _FakeLauncher(launcher)
        base: dict[str, object] = {
            "launcher": launcher,
            "now": lambda: 1_000.0,
            "sleep": self.slept.append,
            "host_probe": lambda: HostReading(cpu_load=0.5, free_memory_mb=8_192.0),
            "read_open_pr_files": lambda: frozenset(),
            "read_intent_cards": lambda: tuple(self._cards),
            "budget": self._budget,
        }
        base.update(overrides)
        return OrchestratorSeams(**base)


def _orchestrator(
    tmp_path: Path, seams: OrchestratorSeams, rows: list[dict[str, object]], **overrides
) -> SlotOrchestrator:
    kwargs = {
        "slot_table_path": _write_table(tmp_path, rows),
        "state_dir": tmp_path / "state",
        "lease_dir": tmp_path / "leases",
        "grace_seconds": 5.0,
        "seams": seams,
    }
    kwargs.update(overrides)
    return SlotOrchestrator(**kwargs)


def test_two_passes_launch_one_entry_per_open_slot(tmp_path: Path) -> None:
    fake = _FakeSeams(cards=[_card("card-1", ["a.py"]), _card("card-2", ["b.py"])])
    orchestrator = _orchestrator(tmp_path, fake.seams(), [_slot_row("slot-1"), _slot_row("slot-2")])
    payload = orchestrator.run_pass()
    assert [(slot["state"], slot["entry_id"]) for slot in payload["slots"]] == [
        ("running", "card-1"),
        ("running", "card-2"),
    ]
    assert payload["queue"] == []
    second = orchestrator.run_pass()
    assert [slot["state"] for slot in second["slots"]] == ["running", "running"]
    assert [launch[0] for launch in fake.launches] == ["slot-1", "slot-2"]
    assert fake.slept == [5.0, 5.0]


def test_the_table_is_reloaded_every_pass_so_an_added_slot_opens(tmp_path: Path) -> None:
    fake = _FakeSeams(cards=[_card("card-1"), _card("card-2")])
    table = _write_table(tmp_path, [_slot_row("slot-1")])
    orchestrator = SlotOrchestrator(
        slot_table_path=table, state_dir=tmp_path / "state", lease_dir=tmp_path / "leases", seams=fake.seams()
    )
    orchestrator.run_pass()
    _write_table(tmp_path, [_slot_row("slot-1"), _slot_row("slot-2")])
    payload = orchestrator.run_pass()
    assert [slot["state"] for slot in payload["slots"]] == ["running", "running"]
    assert [launch[0] for launch in fake.launches] == ["slot-1", "slot-2"]


def test_a_restart_over_the_same_ledger_and_leases_never_double_launches(tmp_path: Path) -> None:
    fake = _FakeSeams(cards=[_card("card-1")])
    first = _orchestrator(tmp_path, fake.seams(), [_slot_row("slot-1")])
    first.run_pass()
    assert [launch[0] for launch in fake.launches] == ["slot-1"]
    restarted_fake = _FakeSeams(cards=[_card("card-1"), _card("card-2")])
    restarted = _orchestrator(tmp_path, restarted_fake.seams(), [_slot_row("slot-1")])
    payload = restarted.run_pass()
    assert [slot["state"] for slot in payload["slots"]] == ["running"]
    assert restarted_fake.launches == []


def test_a_disabled_running_slot_drains_and_closes_when_its_flow_ends(tmp_path: Path) -> None:
    fake = _FakeSeams(cards=[_card("card-1")])
    orchestrator = _orchestrator(tmp_path, fake.seams(), [_slot_row("slot-1")])
    orchestrator.run_pass()
    _write_table(tmp_path, [_slot_row("slot-1", enabled=False)])
    payload = orchestrator.run_pass()
    assert [slot["state"] for slot in payload["slots"] if slot["slot_id"] == "slot-1"] == ["draining"]
    assert len(fake.launches) == 1
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "state-slot-1.json").write_text(json.dumps({"status": "halted"}), encoding="utf-8")
    payload = orchestrator.run_pass()
    assert [slot["slot_id"] for slot in payload["slots"]] == []
    assert "resume:slot-1" in [entry["entry_id"] for entry in payload["queue"]]


def test_a_ready_flow_queues_an_acceptance_entry_that_refills_the_open_slot(tmp_path: Path) -> None:
    fake = _FakeSeams(cards=[_card("card-1")])
    state_dir = tmp_path / "state"

    def relaunching_launcher(row, child_env) -> int | None:
        fake.launches.append((row.slot_id, child_env))
        (state_dir / f"state-{row.slot_id}.json").unlink(missing_ok=True)
        return None

    orchestrator = _orchestrator(tmp_path, fake.seams(launcher=relaunching_launcher), [_slot_row("slot-1")])
    orchestrator.run_pass()
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "state-slot-1.json").write_text(json.dumps({"status": "ready"}), encoding="utf-8")
    payload = orchestrator.run_pass()
    assert payload["slots"][0]["entry_id"] == "acceptance:slot-1"
    assert [launch[0] for launch in fake.launches] == ["slot-1", "slot-1"]


def test_a_parked_flow_is_notified_only_once(tmp_path: Path) -> None:
    fake = _FakeSeams(cards=[_card("card-1")])
    orchestrator = _orchestrator(tmp_path, fake.seams(), [_slot_row("slot-1")])
    orchestrator.run_pass()
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "state-slot-1.json").write_text(json.dumps({"status": "parked"}), encoding="utf-8")
    orchestrator.run_pass()
    ledger = LaunchLedger(tmp_path / "state" / "launch-ledger.jsonl")
    assert ledger.park_notified_slot_ids() == {"slot-1"}
    (state_dir / "state-slot-1.json").write_text(json.dumps({"status": "parked"}), encoding="utf-8")
    orchestrator.run_pass()
    assert len([row for row in ledger.rows() if row.get("kind") == "notify"]) == 1


def test_a_launch_that_exits_at_once_is_recorded_failed_and_refilled_in_the_same_pass(tmp_path: Path) -> None:
    fake = _FakeSeams(cards=[_card("card-doomed", ["a.py"]), _card("card-next", ["b.py"])])
    state_dir = tmp_path / "state"

    def dying_first_launcher(row, child_env) -> int | None:
        fake.launches.append((row.slot_id, child_env))
        state_path = state_dir / f"state-{row.slot_id}.json"
        if len(fake.launches) == 1:
            state_dir.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps({"status": "halted"}), encoding="utf-8")
            return 0
        state_path.unlink(missing_ok=True)
        return None

    seams = fake.seams(launcher=dying_first_launcher)
    orchestrator = _orchestrator(tmp_path, seams, [_slot_row("slot-1")])
    payload = orchestrator.run_pass()
    assert [launch[0] for launch in fake.launches] == ["slot-1", "slot-1"]
    ledger = LaunchLedger(state_dir / "launch-ledger.jsonl")
    outcomes = [row["outcome"] for row in ledger.rows() if row.get("kind") == "launch"]
    assert outcomes == ["failed", "launched"]
    assert payload["slots"][0]["state"] == "running"
    assert payload["slots"][0]["entry_id"] == "card-next"


def test_host_limits_idle_the_slot_with_their_cause(tmp_path: Path) -> None:
    fake = _FakeSeams(cards=[_card("card-1")])
    seams = fake.seams(host_probe=lambda: HostReading(cpu_load=9.0, free_memory_mb=8_192.0))
    orchestrator = _orchestrator(tmp_path, seams, [_slot_row("slot-1", max_cpu_load=2.0)])
    orchestrator.run_pass()
    assert fake.launches == []
    ledger = LaunchLedger(tmp_path / "state" / "launch-ledger.jsonl")
    assert [(row["slot_id"], row["cause"]) for row in ledger.rows() if row.get("kind") == "idle"] == [
        ("slot-1", CAUSE_HOST_LIMIT)
    ]


def test_an_exhausted_quota_pauses_picks_and_reports_the_idle_cause(tmp_path: Path) -> None:
    fake = _FakeSeams(
        cards=[_card("card-1")], budget=GitHubRequestBudget(read_json=lambda key: None, remaining_calls=lambda: 0)
    )
    orchestrator = _orchestrator(tmp_path, fake.seams(), [_slot_row("slot-1")])
    orchestrator.run_pass()
    assert fake.launches == []
    ledger = LaunchLedger(tmp_path / "state" / "launch-ledger.jsonl")
    assert [row["cause"] for row in ledger.rows() if row.get("kind") == "idle"] == ["github_quota_exhausted"]


def test_an_empty_queue_is_recorded_as_an_idle_cause(tmp_path: Path) -> None:
    fake = _FakeSeams(cards=[])
    orchestrator = _orchestrator(tmp_path, fake.seams(), [_slot_row("slot-1")])
    orchestrator.run_pass()
    ledger = LaunchLedger(tmp_path / "state" / "launch-ledger.jsonl")
    assert [row["cause"] for row in ledger.rows() if row.get("kind") == "idle"] == [CAUSE_QUEUE_EMPTY]


def test_an_ineligible_head_is_skipped_with_its_reason_and_a_later_entry_launches(tmp_path: Path) -> None:
    fake = _FakeSeams(
        cards=[
            {"entry_id": "blocked-head", "files": ["a.py"], "blocked_by": ["I-9"], "launch_ready": True},
            _card("free-entry", ["b.py"]),
        ]
    )
    orchestrator = _orchestrator(tmp_path, fake.seams(), [_slot_row("slot-1")])
    payload = orchestrator.run_pass()
    assert [launch[0] for launch in fake.launches] == ["slot-1"]
    assert payload["slots"][0]["entry_id"] == "free-entry"
    assert [(entry["entry_id"], entry["reason"]) for entry in payload["queue"]] == [("blocked-head", "blocked_by")]


def test_a_blocked_head_with_no_alternative_is_an_idle_entry_skipped(tmp_path: Path) -> None:
    fake = _FakeSeams(
        cards=[{"entry_id": "blocked-head", "files": ["a.py"], "blocked_by": ["I-9"], "launch_ready": True}]
    )
    orchestrator = _orchestrator(tmp_path, fake.seams(), [_slot_row("slot-1")])
    payload = orchestrator.run_pass()
    assert fake.launches == []
    assert [(entry["entry_id"], entry["reason"]) for entry in payload["queue"]] == [("blocked-head", "blocked_by")]
    ledger = LaunchLedger(tmp_path / "state" / "launch-ledger.jsonl")
    assert [(row["slot_id"], row["cause"]) for row in ledger.rows() if row.get("kind") == "idle"] == [
        ("slot-1", CAUSE_ENTRY_SKIPPED)
    ]


def test_env_values_reach_only_the_child_process_and_no_output(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("RUNNER_TOKEN", SECRET_VALUE)
    fake = _FakeSeams(cards=[_card("card-1")])
    orchestrator = _orchestrator(tmp_path, fake.seams(), [_slot_row("slot-1")])
    payload = orchestrator.run_pass()
    assert fake.launches[0][1]["RUNNER_TOKEN"] == SECRET_VALUE
    serialized = json.dumps(payload)
    assert SECRET_VALUE not in serialized
    ledger_text = (tmp_path / "state" / "launch-ledger.jsonl").read_text(encoding="utf-8")
    assert SECRET_VALUE not in ledger_text
    assert "RUNNER_TOKEN" in ledger_text


def test_the_child_environment_carries_only_the_declared_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RUNNER_TOKEN", SECRET_VALUE)
    monkeypatch.setenv("UNDECLARED_SECRET", "hunter2")
    fake = _FakeSeams(cards=[_card("card-1")])
    orchestrator = _orchestrator(tmp_path, fake.seams(), [_slot_row("slot-1")])
    orchestrator.run_pass()
    child_env = fake.launches[0][1]
    assert child_env["RUNNER_TOKEN"] == SECRET_VALUE
    assert "UNDECLARED_SECRET" not in child_env


def test_a_pending_entry_survives_a_lost_lease_and_launches_on_a_later_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sandbox_executor.orchestration.slot_orchestrator as orchestrator_module

    cards = [_card("card-1")]
    fake = _FakeSeams(cards=cards)
    orchestrator = _orchestrator(tmp_path, fake.seams(), [_slot_row("slot-1")])
    orchestrator.run_pass()
    cards.clear()
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "state-slot-1.json").write_text(json.dumps({"status": "ready"}), encoding="utf-8")
    real_claim = orchestrator_module.claim_card_lease

    def lose_once(*_args: object, **_kwargs: object) -> None:
        monkeypatch.setattr(orchestrator_module, "claim_card_lease", real_claim)
        return None

    monkeypatch.setattr(orchestrator_module, "claim_card_lease", lose_once)
    orchestrator.run_pass()
    assert [launch[0] for launch in fake.launches] == ["slot-1"]
    payload = orchestrator.run_pass()
    assert [launch[0] for launch in fake.launches] == ["slot-1", "slot-1"]
    assert payload["slots"][0]["entry_id"] == "acceptance:slot-1"


def test_a_restart_still_enforces_file_overlap_against_recovered_flows(tmp_path: Path) -> None:
    fake = _FakeSeams(cards=[_card("card-1", ["a.py"])])
    first = _orchestrator(tmp_path, fake.seams(), [_slot_row("slot-1")])
    first.run_pass()
    restarted_fake = _FakeSeams(cards=[_card("card-1", ["a.py"]), _card("card-2", ["a.py"])])
    restarted = _orchestrator(tmp_path, restarted_fake.seams(), [_slot_row("slot-2")])
    payload = restarted.run_pass()
    assert restarted_fake.launches == []
    assert [(entry["entry_id"], entry["reason"]) for entry in payload["queue"]] == [
        ("card-1", "overlap_running_flow"),
        ("card-2", "overlap_running_flow"),
    ]


def test_a_stale_state_file_from_an_earlier_run_does_not_fail_the_next_launch(tmp_path: Path) -> None:
    fake = _FakeSeams(cards=[_card("card-1")])
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "state-slot-1.json").write_text(json.dumps({"status": "ready"}), encoding="utf-8")
    orchestrator = _orchestrator(tmp_path, fake.seams(), [_slot_row("slot-1")])
    payload = orchestrator.run_pass()
    assert [launch[0] for launch in fake.launches] == ["slot-1"]
    assert payload["slots"][0]["entry_id"] == "card-1"
    ledger = LaunchLedger(state_dir / "launch-ledger.jsonl")
    assert [row["outcome"] for row in ledger.rows() if row.get("kind") == "launch"] == ["launched"]


def test_launch_rows_carry_the_declared_slot_agent_model_and_files(tmp_path: Path) -> None:
    fake = _FakeSeams(cards=[_card("card-1", ["a.py"])])
    orchestrator = _orchestrator(tmp_path, fake.seams(), [_slot_row("slot-1")])
    orchestrator.run_pass()
    ledger = LaunchLedger(tmp_path / "state" / "launch-ledger.jsonl")
    row = next(row for row in ledger.rows() if row.get("kind") == "launch")
    assert row["agent"] == "pi-agent/test"
    assert row["model"] == "m1"
    assert row["files"] == ["a.py"]


def test_a_child_that_exits_inside_the_grace_window_without_a_state_file_fails_the_launch(
    tmp_path: Path,
) -> None:
    fake = _FakeSeams(cards=[_card("card-doomed", ["a.py"]), _card("card-next", ["b.py"])])
    state_dir = tmp_path / "state"

    def vanishing_first_launcher(row, child_env) -> int | None:
        fake.launches.append((row.slot_id, child_env))
        return None if len(fake.launches) > 1 else 1

    orchestrator = _orchestrator(tmp_path, fake.seams(launcher=vanishing_first_launcher), [_slot_row("slot-1")])
    payload = orchestrator.run_pass()
    ledger = LaunchLedger(state_dir / "launch-ledger.jsonl")
    assert [row["outcome"] for row in ledger.rows() if row.get("kind") == "launch"] == ["failed", "launched"]
    assert payload["slots"][0]["entry_id"] == "card-next"


def test_a_flow_that_completes_inside_the_grace_window_is_recorded_launched(tmp_path: Path) -> None:
    fake = _FakeSeams(cards=[_card("card-1")])
    state_dir = tmp_path / "state"

    def completing_launcher(row, child_env) -> int | None:
        fake.launches.append((row.slot_id, child_env))
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / f"state-{row.slot_id}.json").write_text(json.dumps({"status": "ready"}), encoding="utf-8")
        return 0

    orchestrator = _orchestrator(tmp_path, fake.seams(launcher=completing_launcher), [_slot_row("slot-1")])
    payload = orchestrator.run_pass()
    ledger = LaunchLedger(state_dir / "launch-ledger.jsonl")
    assert [row["outcome"] for row in ledger.rows() if row.get("kind") == "launch"] == ["launched"]
    assert (payload["slots"][0]["state"], payload["slots"][0]["entry_id"]) == ("running", "card-1")


def test_every_pass_reaps_the_launched_children(tmp_path: Path) -> None:
    fake = _FakeSeams(cards=[_card("card-1")])
    orchestrator = _orchestrator(tmp_path, fake.seams(), [_slot_row("slot-1")])
    orchestrator.run_pass()
    orchestrator.run_pass()
    assert fake.launcher.reaped == 2


def test_the_default_launcher_retains_its_handle_and_reaps_exited_children(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spawned: list[list[str]] = []

    class _Child:
        def __init__(self) -> None:
            self.polls = 0
            self.code: int | None = None

        def poll(self) -> int | None:
            self.polls += 1
            return self.code

    child = _Child()

    def fake_popen(argv: list[str], env: dict[str, str]) -> _Child:
        spawned.append(argv)
        return child

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    launcher = SubprocessLauncher()
    row = SlotRow("slot-1", "agent", "model", "local", (), True)
    assert launcher.launch(row, {}).poll() is None
    child.code = 0
    assert launcher.reap() == {"slot-1": 0}
    polls_after_reap = child.polls
    assert launcher.reap() == {}
    assert child.polls == polls_after_reap
    assert spawned == [["holon", "flow", "slot-1"]]


def test_a_malformed_table_is_refused_before_any_launch(tmp_path: Path) -> None:
    fake = _FakeSeams(cards=[_card("card-1")])
    path = tmp_path / "slots.json"
    path.write_text(json.dumps([{"slot_id": "slot-1"}]), encoding="utf-8")
    orchestrator = SlotOrchestrator(
        slot_table_path=path, state_dir=tmp_path / "state", lease_dir=tmp_path / "leases", seams=fake.seams()
    )
    try:
        orchestrator.run_pass()
    except SlotTableError as error:
        assert "slot-1" in str(error)
    else:
        raise AssertionError("a malformed table must be refused")
    assert fake.launches == []


def test_a_real_child_under_the_child_env_sees_declared_names_path_and_home_but_no_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RUNNER_TOKEN", SECRET_VALUE)
    monkeypatch.setenv("UNDECLARED_SECRET", "hunter2")
    monkeypatch.setenv("HOME", str(tmp_path))
    child_env = _child_env(["RUNNER_TOKEN"])
    probe = (
        "import os, sys; sys.stdout.write(os.environ['RUNNER_TOKEN'] + '|' + os.environ['HOME'] + '|'"
        " + str('UNDECLARED_SECRET' in os.environ) + '|' + str('PATH' in os.environ))"
    )
    completed = subprocess.run([sys.executable, "-c", probe], env=child_env, capture_output=True, text=True, check=True)
    token, home, leaked, has_path = completed.stdout.split("|")
    assert (token, home, leaked, has_path) == (SECRET_VALUE, str(tmp_path), "False", "True")


def test_two_slots_in_one_pass_never_launch_entries_sharing_a_file(tmp_path: Path) -> None:
    fake = _FakeSeams(cards=[_card("card-1", ["a.py"]), _card("card-2", ["a.py"])])
    orchestrator = _orchestrator(tmp_path, fake.seams(), [_slot_row("slot-1"), _slot_row("slot-2")])
    payload = orchestrator.run_pass()
    assert [launch[0] for launch in fake.launches] == ["slot-1"]
    assert [slot["state"] for slot in payload["slots"]] == ["running", "open"]
    assert [(entry["entry_id"], entry["reason"]) for entry in payload["queue"]] == [("card-2", "overlap_running_flow")]


def test_two_solo_only_entries_do_not_launch_in_the_same_pass(tmp_path: Path) -> None:
    def solo(entry_id: str) -> dict[str, object]:
        return {"entry_id": entry_id, "solo_only": True, "launch_ready": True}

    fake = _FakeSeams(cards=[solo("solo-1"), solo("solo-2")])
    orchestrator = _orchestrator(tmp_path, fake.seams(), [_slot_row("slot-1"), _slot_row("slot-2")])
    payload = orchestrator.run_pass()
    assert [launch[0] for launch in fake.launches] == ["slot-1"]
    assert [(entry["entry_id"], entry["reason"]) for entry in payload["queue"]] == [("solo-2", "solo_only")]


def test_the_reaped_exit_code_reaches_the_flow_exit_classification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sandbox_executor.orchestration.slot_orchestrator as orchestrator_module

    fake = _FakeSeams(cards=[_card("card-1")])
    orchestrator = _orchestrator(tmp_path, fake.seams(), [_slot_row("slot-1")])
    orchestrator.run_pass()
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "state-slot-1.json").write_text(json.dumps({"status": "halted"}), encoding="utf-8")
    fake.launcher.exit_codes["slot-1"] = 17
    seen: list[int] = []
    real_classify = orchestrator_module.classify_flow_exit

    def spy(state: object, exit_code: int) -> object:
        seen.append(exit_code)
        return real_classify(state, exit_code)

    monkeypatch.setattr(orchestrator_module, "classify_flow_exit", spy)
    payload = orchestrator.run_pass()
    assert 17 in seen
    assert payload["slots"][0]["entry_id"] == "resume:slot-1"


def test_a_refill_launch_clears_the_earlier_idle_cause_for_the_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sandbox_executor.orchestration.slot_orchestrator as orchestrator_module

    real_claim = orchestrator_module.claim_card_lease
    calls = {"count": 0}

    def lose_the_second_claim(*args: object, **kwargs: object) -> object:
        calls["count"] += 1
        if calls["count"] == 2:
            return None
        return real_claim(*args, **kwargs)

    monkeypatch.setattr(orchestrator_module, "claim_card_lease", lose_the_second_claim)
    fake = _FakeSeams(cards=[_card("card-1"), _card("card-2", ["b.py"])])
    orchestrator = _orchestrator(tmp_path, fake.seams(), [_slot_row("slot-1")])
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "state-slot-1.json").write_text(json.dumps({"status": "ready"}), encoding="utf-8")
    orchestrator.run_pass()
    payload = orchestrator.run_pass()
    assert [launch[0] for launch in fake.launches] == ["slot-1", "slot-1"]
    assert payload["slots"][0]["entry_id"] == "card-1"
    ledger = LaunchLedger(state_dir / "launch-ledger.jsonl")
    assert [row for row in ledger.rows() if row.get("kind") == "idle"] == []
