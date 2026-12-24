from __future__ import annotations

import argparse
import contextlib
import os
import socket
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import local_llm
from sandbox_executor.cli.commands import _flow_registry_launch
from sandbox_executor.cli.commands import flow as flow_command
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.orchestration import flow_registry
from sandbox_executor.orchestration.flow_lease import HOSTED_FLOW_CAP_ENV, LOCAL_FLOW_CAP_ENV, owner_text
from sandbox_executor.orchestration.flow_registry import RECORD_SUFFIX, FlowRecord, FlowRegistry
from sandbox_executor.orchestration.slot_keeper import SlotQueueItem, active_leases, claim_card_lease

from tests.cli.test_flow_limit_wait_cli import _parse

_BLOCKER_PID = 9_999_001
_ISSUE = "acme/repo#7"
_INTENT_SCOPE = ["src/shared.py", "src/new_module.py (new)", "docs/guide.md"]


@pytest.fixture(autouse=True)
def hosted_runtime_and_demo_slug(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(local_llm.ENV_LOCAL_MODE, raising=False)
    monkeypatch.delenv(HOSTED_FLOW_CAP_ENV, raising=False)
    monkeypatch.delenv(LOCAL_FLOW_CAP_ENV, raising=False)
    monkeypatch.setattr(flow_command, "_extract_flow_slug", lambda *_args: "demo")
    monkeypatch.setattr(flow_registry, "pid_alive", lambda _pid: True)


class _RegistryReadingPipeline:
    def __init__(self, registry_dir: Path, *, raises: bool = False) -> None:
        self.registry_dir = registry_dir
        self.raises = raises
        self.records_seen: list[list[FlowRecord]] = []

    def __call__(self, context: FlowContext, **_kwargs: Any) -> dict[str, Any]:
        self.records_seen.append(FlowRegistry(self.registry_dir).live_records())
        if self.raises:
            raise RuntimeError("pipeline broke")
        context.stage_results[FlowStage.PLAN.value] = StageResult(stage=FlowStage.PLAN, status=StageStatus.SUCCESS)
        return context.to_dict()

    def own_record(self) -> FlowRecord:
        ((record,),) = [[record for record in seen if record.slug == "demo"] for seen in self.records_seen]
        return record


def _launch(
    monkeypatch: pytest.MonkeyPatch,
    args: argparse.Namespace,
    pipeline: Callable[..., dict[str, Any]],
    intent_data: dict[str, Any],
    resumed: FlowContext | None = None,
) -> SystemExit:
    context = resumed or FlowContext(
        intent_data=intent_data,
        dry_run=bool(args.dry_run),
        target_worktree=args.target_worktree,
        closing_issue=_ISSUE if args.issue is not None else None,
    )
    monkeypatch.setattr(flow_command, "_resolve_checkpoint_and_intent", lambda _args: (resumed, intent_data, "a", "m"))
    for name in (
        "refuse_uncovered_issue",
        "_check_skip_push",
        "ensure_flow_worktree",
        "refuse_overlapping_launch",
        "refresh_stale_runner_image",
        "_check_dry_run_and_preflight",
        "redirect_default_branch_target",
        "_report_flow_summary",
    ):
        monkeypatch.setattr(flow_command, name, lambda *_args: None)
    monkeypatch.setattr(flow_command, "apply_terminal_gate", lambda _context, code, _result: code)
    monkeypatch.setattr(flow_command, "_build_flow_context", lambda *_args: context)
    monkeypatch.setattr(flow_command.cli, "run_flow_pipeline", pipeline)
    with pytest.raises(SystemExit) as exited:
        flow_command.run(args)
    assert isinstance(exited.value.code, int)
    return exited.value


def _seed_blocker(registry_dir: Path, *scope: str, host: str | None = None) -> FlowRecord:
    blocker = FlowRecord(
        slug="other",
        issue="acme/repo#3",
        pid=_BLOCKER_PID,
        host=host or socket.gethostname(),
        worktree="/work/other",
        intent_path="intents/other.json",
        scope=scope,
        recorded_at=1.0,
    )
    assert FlowRegistry(registry_dir).claim(blocker, refuse_overlap=False) == []
    return blocker


def _intent_args(tmp_path: Path, *extra: str) -> argparse.Namespace:
    worktree = str(tmp_path / "worktree")
    return _parse("intents/demo.json", "--lease-dir", str(tmp_path / "leases"), "--target-worktree", worktree, *extra)


def _slugs(registry_dir: Path) -> list[str]:
    records = FlowRegistry(registry_dir).live_records()
    return sorted(record.slug for record in records)


def test_an_intent_file_launch_is_recorded_while_running_and_removed_after(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    registry_dir = tmp_path / "leases"
    pipeline = _RegistryReadingPipeline(registry_dir)
    args = _intent_args(tmp_path, "--issue", _ISSUE)
    assert _launch(monkeypatch, args, pipeline, {"slug": "demo", "scope": _INTENT_SCOPE}).code == 0
    record = pipeline.own_record()
    assert (record.slug, record.issue, record.pid, record.host) == ("demo", _ISSUE, os.getpid(), socket.gethostname())
    assert record.worktree == str(tmp_path / "worktree")
    assert record.intent_path == "intents/demo.json"
    assert record.scope == ("src/shared.py", "src/new_module.py", "docs/guide.md")
    assert _slugs(registry_dir) == []


def test_an_issue_derived_intent_is_recorded_and_checked(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    registry_dir = tmp_path / "leases"
    issue_intent = {"slug": "demo", "scope": ["src/widget.py", "src/util/helper.py"]}
    args = _parse("--issue", _ISSUE, "--lease-dir", str(registry_dir), "--target-worktree", str(tmp_path))
    pipeline = _RegistryReadingPipeline(registry_dir)
    assert _launch(monkeypatch, args, pipeline, issue_intent).code == 0
    assert pipeline.own_record().scope == ("src/widget.py", "src/util/helper.py")
    assert pipeline.own_record().intent_path == ""

    _seed_blocker(registry_dir, "src/util/helper.py")
    refused = _RegistryReadingPipeline(registry_dir)
    args = _parse("--issue", _ISSUE, "--lease-dir", str(registry_dir), "--no-wait-on-overlap")
    assert "src/util/helper.py" in str(_launch(monkeypatch, args, refused, issue_intent))
    assert refused.records_seen == []


def test_an_overlapping_launch_without_waiting_exits_1_naming_the_flow_and_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    registry_dir = tmp_path / "leases"
    _seed_blocker(registry_dir, "src/shared.py", "src/elsewhere.py")
    pipeline = _RegistryReadingPipeline(registry_dir)
    args = _intent_args(tmp_path, "--no-wait-on-overlap")
    refusal = _launch(monkeypatch, args, pipeline, {"slug": "demo", "scope": _INTENT_SCOPE})
    assert refusal.code == 1
    err = str(refusal)
    assert "running flow other for acme/repo#3" in err
    assert f"pid {_BLOCKER_PID}" in err
    assert "src/shared.py" in err
    assert "src/elsewhere.py" not in err
    assert pipeline.records_seen == []
    assert _slugs(registry_dir) == ["other"]


def test_an_overlapping_launch_waits_polling_until_the_blocker_is_released(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    registry_dir = tmp_path / "leases"
    blocker = _seed_blocker(registry_dir, "src/shared.py")
    polls: list[float] = []

    def release_blocker_on_poll(seconds: float) -> None:
        polls.append(seconds)
        if len(polls) == 2:
            assert FlowRegistry(registry_dir).release(blocker)

    monkeypatch.setattr(_flow_registry_launch, "_sleep", release_blocker_on_poll)
    pipeline = _RegistryReadingPipeline(registry_dir)
    args = _intent_args(tmp_path, "--overlap-poll-seconds", "7")
    assert _launch(monkeypatch, args, pipeline, {"slug": "demo", "scope": _INTENT_SCOPE}).code == 0
    assert polls == [7, 7]
    assert "waiting; polling every 7 s" in capsys.readouterr().err
    assert [record.slug for record in pipeline.records_seen[0]] == ["demo"]


def test_allow_overlap_admits_and_records_the_launch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    registry_dir = tmp_path / "leases"
    _seed_blocker(registry_dir, "src/shared.py")
    monkeypatch.setattr(flow_command.flow_authorisation, "authorise_flow_run", lambda _args: True)
    pipeline = _RegistryReadingPipeline(registry_dir)
    args = _intent_args(tmp_path, "--allow-overlap", "--no-wait-on-overlap")
    assert _launch(monkeypatch, args, pipeline, {"slug": "demo", "scope": _INTENT_SCOPE}).code == 0
    assert sorted(record.slug for record in pipeline.records_seen[0]) == ["demo", "other"]


def test_a_resume_with_an_overlapping_record_is_recorded_and_not_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    registry_dir = tmp_path / "leases"
    _seed_blocker(registry_dir, "src/shared.py")
    resumed = FlowContext(intent_data={"slug": "demo", "scope": _INTENT_SCOPE}, dry_run=False)
    pipeline = _RegistryReadingPipeline(registry_dir)
    args = _parse("--checkpoint", "cp.json", "--lease-dir", str(registry_dir), "--no-wait-on-overlap")
    assert _launch(monkeypatch, args, pipeline, {}, resumed=resumed).code == 0
    assert pipeline.own_record().intent_path == "cp.json"
    assert _slugs(registry_dir) == ["other"]


def test_a_failing_pipeline_leaves_no_record(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    registry_dir = tmp_path / "leases"
    pipeline = _RegistryReadingPipeline(registry_dir, raises=True)
    assert _launch(monkeypatch, _intent_args(tmp_path), pipeline, {"slug": "demo", "scope": _INTENT_SCOPE}).code == 1
    assert [record.slug for record in pipeline.records_seen[0]] == ["demo"]
    assert _slugs(registry_dir) == []


def test_a_dry_run_records_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    registry_dir = tmp_path / "leases"
    pipeline = _RegistryReadingPipeline(registry_dir)
    args = _intent_args(tmp_path, "--dry-run")
    assert _launch(monkeypatch, args, pipeline, {"slug": "demo", "scope": _INTENT_SCOPE}).code == 0
    assert pipeline.records_seen == [[]]
    assert not registry_dir.exists()


def test_a_record_whose_process_has_gone_does_not_block(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    registry_dir = tmp_path / "leases"
    _seed_blocker(registry_dir, "src/shared.py")
    monkeypatch.setattr(flow_registry, "pid_alive", lambda pid: pid != _BLOCKER_PID)
    pipeline = _RegistryReadingPipeline(registry_dir)
    args = _intent_args(tmp_path, "--no-wait-on-overlap")
    assert _launch(monkeypatch, args, pipeline, {"slug": "demo", "scope": _INTENT_SCOPE}).code == 0
    assert [record.slug for record in pipeline.records_seen[0]] == ["demo"]


def test_the_argument_shape_watch_slots_builds_records_in_its_lease_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    registry_dir = tmp_path / "flow-leases"
    args = _parse(
        str(tmp_path / "launch-intents" / "demo.json"),
        "--issue",
        _ISSUE,
        "--coverage",
        str(tmp_path / "coverage.json"),
        "--agent",
        "claude",
        "--model",
        "opus",
        "--target-worktree",
        str(tmp_path),
        "--lease-dir",
        str(registry_dir),
    )
    pipeline = _RegistryReadingPipeline(registry_dir)
    assert _launch(monkeypatch, args, pipeline, {"slug": "demo", "scope": _INTENT_SCOPE}).code == 0
    assert pipeline.own_record().intent_path == str(tmp_path / "launch-intents" / "demo.json")


def _lease_slot_ids(lease_dir: Path) -> list[str]:
    return [lease.slot_id for lease in active_leases(lease_dir)]


def test_the_lease_is_taken_before_the_record_and_released_after_it(tmp_path: Path) -> None:
    registry_dir = tmp_path / "leases"
    events: list[str] = []

    @contextlib.contextmanager
    def ordering_lease() -> Generator[None]:
        events.append(f"lease taken, records {_slugs(registry_dir)}")
        yield
        events.append(f"lease released, records {_slugs(registry_dir)}")

    args = _intent_args(tmp_path)
    context = FlowContext(intent_data={"slug": "demo", "scope": _INTENT_SCOPE}, dry_run=False)
    with _flow_registry_launch.leased_flow_record(args, context, "demo", resumed=False, lease=ordering_lease):
        events.append(f"running, records {_slugs(registry_dir)}")
    assert events == ["lease taken, records []", "running, records ['demo']", "lease released, records []"]


def test_a_waiting_launch_holds_no_lease_of_its_slug_while_it_polls(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    registry_dir = tmp_path / "leases"
    blocker = _seed_blocker(registry_dir, "src/shared.py")
    leases_seen_while_waiting: list[list[str]] = []

    def observe_leases_then_release(_seconds: float) -> None:
        leases_seen_while_waiting.append(_lease_slot_ids(registry_dir))
        assert FlowRegistry(registry_dir).release(blocker)

    monkeypatch.setattr(_flow_registry_launch, "_sleep", observe_leases_then_release)
    pipeline = _RegistryReadingPipeline(registry_dir)
    assert _launch(monkeypatch, _intent_args(tmp_path), pipeline, {"slug": "demo", "scope": _INTENT_SCOPE}).code == 0
    assert leases_seen_while_waiting == [[]]
    assert _lease_slot_ids(registry_dir) == []


def test_a_duplicate_launch_refused_by_the_lease_leaves_the_running_record_untouched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    registry_dir = tmp_path / "leases"
    running_pid = os.getppid()
    owner = owner_text(running_pid, "hosted", socket.gethostname())
    assert claim_card_lease(registry_dir, SlotQueueItem("flow-demo"), owner) is not None
    running = FlowRecord("demo", _ISSUE, running_pid, socket.gethostname(), "/work/demo", "", ("src/a.py",), 1.0)
    assert FlowRegistry(registry_dir).claim(running, refuse_overlap=True) == []
    record_path = registry_dir / f"flow-demo{RECORD_SUFFIX}"
    before = record_path.read_bytes()
    pipeline = _RegistryReadingPipeline(registry_dir)
    assert _launch(monkeypatch, _intent_args(tmp_path), pipeline, {"slug": "demo", "scope": ["src/b.py"]}).code == 1
    assert "a live flow already holds demo" in capsys.readouterr().err
    assert pipeline.records_seen == []
    assert record_path.read_bytes() == before


def test_an_unscoped_launch_warns_and_blocks_no_other_launch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    registry_dir = tmp_path / "leases"
    pipeline = _RegistryReadingPipeline(registry_dir)
    later = FlowRecord("later", "", _BLOCKER_PID, socket.gethostname(), "/work/later", "", ("src/a.py",), 1.0)
    admitted_while_running: list[object] = []

    def claim_a_later_launch(context: FlowContext, **kwargs: Any) -> dict[str, Any]:
        admitted_while_running.append(FlowRegistry(registry_dir).claim(later, refuse_overlap=True))
        return pipeline(context, **kwargs)

    assert _launch(monkeypatch, _intent_args(tmp_path), claim_a_later_launch, {"slug": "demo", "scope": []}).code == 0
    assert "flow demo declares no scope; its scope is unknown and it blocks no other launch" in capsys.readouterr().err
    assert pipeline.own_record().scope == ()
    assert admitted_while_running == [[]]
