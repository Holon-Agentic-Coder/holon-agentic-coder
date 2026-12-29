from __future__ import annotations

import dataclasses
import functools
import json
import shlex
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor.cli import build_parser
from sandbox_executor.cli.commands import watch_slots, watch_slots_stages
from sandbox_executor.cli.commands.watch_slots_stages import intent_files_in, stage_seams
from sandbox_executor.orchestration.flow_exit import flow_state_path
from sandbox_executor.orchestration.host_limits import HostReading
from sandbox_executor.orchestration.slot_job_queue import CommandJobQueue, JobClock
from sandbox_executor.orchestration.slot_launcher import SubprocessLauncher
from sandbox_executor.orchestration.slot_model_jobs import (
    DEFAULT_JOB_TIMEOUT_SECONDS,
    JOB_DIAGNOSE_HALT,
    JOB_DRAFT_INTENT,
    JOB_VERIFY_ACCEPTANCE,
)
from sandbox_executor.orchestration.slot_orchestrator import LaunchedChild, OrchestratorSeams, SlotOrchestrator
from sandbox_executor.orchestration.slot_stage_runner import STAGE_LOG_FILE, SlotStageRunner, StageLog
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.work_queue import WorkEntry

_SLOT = "slot-1"
_WORKER = """
import json
import sys

log_path, job_path, result_path = sys.argv[1:4]
with open(job_path, encoding="utf-8") as handle:
    job = json.load(handle)
with open(log_path, "a", encoding="utf-8") as handle:
    handle.write(json.dumps([job["kind"], job["agent"], job["model"]]) + "\\n")
written = []
if job["kind"] == "draft_intent":
    for path in job["payload"]["writable_paths"]:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{}")
        written.append(path)
with open(result_path, "w", encoding="utf-8") as handle:
    json.dump({"ok": True, "detail": "", "written_paths": written}, handle)
"""


def _parsed_seams(state_dir: Path, *options: str) -> OrchestratorSeams | None:
    args = build_parser().parse_args(["watch-slots", "--slot-table", "slots.json", *options])
    return stage_seams(args, state_dir)


def _write_table(tmp_path: Path) -> Path:
    table = tmp_path / "slots.json"
    row = {"slot_id": _SLOT, "agent": "agent-1", "model": "model-1", "runner_class": "local", "env_var_names": []}
    table.write_text(json.dumps([row]), encoding="utf-8")
    return table


def test_the_parser_accepts_the_stage_options() -> None:
    stage_options = ["--job-command", "python w.py --flag", "--intent-dir", "intents", "--job-timeout-seconds", "9"]
    args = build_parser().parse_args(["watch-slots", "--slot-table", "slots.json", *stage_options])
    assert args.job_command == ["python", "w.py", "--flag"]
    assert args.intent_dir == "intents"
    assert args.job_timeout_seconds == 9.0


def test_the_stage_options_default_to_unset_with_the_standard_job_timeout() -> None:
    args = build_parser().parse_args(["watch-slots", "--slot-table", "slots.json"])
    assert (args.job_command, args.intent_dir) == (None, None)
    assert args.job_timeout_seconds == DEFAULT_JOB_TIMEOUT_SECONDS


def test_a_job_command_without_an_intent_dir_exits_with_one_line(tmp_path: Path) -> None:
    args = build_parser().parse_args(["watch-slots", "--slot-table", str(_write_table(tmp_path)), "--once"])
    args.job_command = ["python", "w.py"]
    with pytest.raises(SystemExit) as raised:
        args._run(args)
    assert str(raised.value) == "watch-slots: --job-command requires --intent-dir"


def test_no_job_command_gives_no_seams(tmp_path: Path) -> None:
    assert _parsed_seams(tmp_path) is None


def test_a_job_command_gives_seams_carrying_a_stage_runner(tmp_path: Path) -> None:
    seams = _parsed_seams(tmp_path, "--job-command", "python w.py", "--intent-dir", str(tmp_path))
    assert seams is not None
    assert isinstance(seams.stage_runner, SlotStageRunner)


def test_intent_files_name_the_intent_and_coverage_files_by_a_safe_entry_id(tmp_path: Path) -> None:
    assert intent_files_in(tmp_path, WorkEntry("card 1/x", "drafting")) == (
        str(tmp_path / "intent-card-1-x.json"),
        str(tmp_path / "intent-coverage-card-1-x.json"),
    )


@pytest.fixture
def recorded_kwargs(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    recorded: list[dict[str, object]] = []

    def record(**kwargs: object) -> SimpleNamespace:
        recorded.append(kwargs)
        return SimpleNamespace(run_pass=lambda: {"slots": [], "queue": []})

    monkeypatch.setattr(watch_slots, "SlotOrchestrator", record)
    return recorded


def test_the_cli_passes_the_stage_seams_to_the_orchestrator(
    tmp_path: Path, recorded_kwargs: list[dict[str, object]]
) -> None:
    table = _write_table(tmp_path)
    argv = ["--slot-table", str(table), "--once", "--job-command", "python w.py", "--intent-dir", str(tmp_path)]
    args = build_parser().parse_args(["watch-slots", *argv])
    assert args._run(args) == 0
    (kwargs,) = recorded_kwargs
    seams = kwargs["seams"]
    assert isinstance(seams, OrchestratorSeams)
    assert isinstance(seams.stage_runner, SlotStageRunner)


def test_the_cli_without_a_job_command_passes_only_the_flow_registry_seams(
    tmp_path: Path, recorded_kwargs: list[dict[str, object]]
) -> None:
    registry = tmp_path / "registry"
    argv = ["--slot-table", str(_write_table(tmp_path)), "--once", "--flow-lease-dir", str(registry)]
    args = build_parser().parse_args(["watch-slots", *argv])
    assert args._run(args) == 0
    (kwargs,) = recorded_kwargs
    seams = kwargs["seams"]
    assert isinstance(seams, OrchestratorSeams)
    assert seams.stage_runner is None
    assert isinstance(seams.launcher, SubprocessLauncher)
    assert seams.launcher._flow_lease_dir == registry


class _StubLauncher:
    def __init__(self, state_dir: Path) -> None:
        self.launched: list[str] = []
        self._state_dir = state_dir

    def launch(self, row: SlotRow, child_env: dict[str, str]) -> LaunchedChild:
        self.launched.append(row.slot_id)
        flow_state_path(self._state_dir, row.slot_id).unlink(missing_ok=True)
        return LaunchedChild(poll=lambda: None)

    def reap(self) -> dict[str, int]:
        return {}


class _RealWorkerSlot:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cards: list[dict[str, object]]) -> None:
        self.state_dir = tmp_path / "state"
        self.intent_dir = tmp_path / "intents"
        self.intent_dir.mkdir()
        self.job_log = tmp_path / "jobs.log"
        worker = tmp_path / "worker.py"
        worker.write_text(_WORKER, encoding="utf-8")
        self.table = _write_table(tmp_path)
        self.launcher = _StubLauncher(self.state_dir)
        self.cards = cards
        fast_queue = functools.partial(CommandJobQueue, clock=JobClock(poll_seconds=0.02))
        monkeypatch.setattr(watch_slots_stages, "CommandJobQueue", fast_queue)
        command = shlex.join([sys.executable, str(worker), str(self.job_log)])
        self.stage_options = ("--job-command", command, "--intent-dir", str(self.intent_dir))

    def orchestrator(self) -> SlotOrchestrator:
        seams = _parsed_seams(self.state_dir, *self.stage_options)
        assert seams is not None
        seams = dataclasses.replace(
            seams,
            launcher=self.launcher,
            now=lambda: 1_000.0,
            sleep=lambda seconds: None,
            host_probe=lambda: HostReading(cpu_load=0.5, free_memory_mb=8_192.0),
            read_open_pr_files=lambda: frozenset(),
            read_intent_cards=lambda: tuple(self.cards),
        )
        return SlotOrchestrator(
            slot_table_path=self.table, state_dir=self.state_dir, lease_dir=self.state_dir / "leases", seams=seams
        )

    def exit_flow(self, status: str) -> dict[str, object]:
        orchestrator = self.orchestrator()
        orchestrator.run_pass()
        self.cards.clear()
        flow_state_path(self.state_dir, _SLOT).write_text(json.dumps({"status": status}), encoding="utf-8")
        return orchestrator.run_pass()

    def jobs_run(self) -> list[list[str]]:
        return [json.loads(line) for line in self.job_log.read_text(encoding="utf-8").splitlines()]

    def stages(self) -> list[tuple[object, object]]:
        return [(row["stage"], row["outcome"]) for row in StageLog(self.state_dir / STAGE_LOG_FILE).rows()]


def test_a_real_worker_drafts_a_card_on_the_slots_own_agent_and_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slot = _RealWorkerSlot(tmp_path, monkeypatch, [{"entry_id": "card-1", "files": [], "needs_draft": True}])
    slot.orchestrator().run_pass()
    assert slot.jobs_run() == [[JOB_DRAFT_INTENT, "agent-1", "model-1"]]
    assert (slot.intent_dir / "intent-card-1.json").is_file()
    assert (slot.intent_dir / "intent-coverage-card-1.json").is_file()
    assert slot.stages() == [("draft", "advanced")]


def test_a_real_worker_verifies_a_ready_exit_and_leaves_no_acceptance_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slot = _RealWorkerSlot(tmp_path, monkeypatch, [{"entry_id": "card-1", "files": [], "launch_ready": True}])
    payload = slot.exit_flow("ready")
    assert slot.jobs_run() == [[JOB_VERIFY_ACCEPTANCE, "agent-1", "model-1"]]
    assert slot.stages() == [("verify", "advanced")]
    assert slot.launcher.launched == [_SLOT]
    assert (payload["slots"][0]["state"], payload["slots"][0]["entry_id"]) == ("open", "")
    assert payload["queue"] == []


def test_a_real_worker_diagnoses_an_unknown_exit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    slot = _RealWorkerSlot(tmp_path, monkeypatch, [{"entry_id": "card-1", "files": [], "launch_ready": True}])
    slot.exit_flow("exploded")
    assert slot.jobs_run() == [[JOB_DIAGNOSE_HALT, "agent-1", "model-1"]]
    assert slot.stages() == [("diagnose", "advanced")]


def test_the_stage_seams_ignore_the_card_options(tmp_path: Path) -> None:
    stage_options = ("--job-command", "python w.py", "--intent-dir", str(tmp_path))
    seams = _parsed_seams(tmp_path, *stage_options, "--card-project", "owner/2")
    assert seams is not None
    assert isinstance(seams.stage_runner, SlotStageRunner)
    assert (seams.readiness, seams.post_merge, seams.flow_state_dir) == (None, None, None)
    assert seams.read_intent_cards() == ()
