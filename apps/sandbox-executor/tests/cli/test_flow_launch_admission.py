from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import cli
from sandbox_executor.cli import build_parser
from sandbox_executor.cli.commands import _flow_launch_admission as launch_admission
from sandbox_executor.cli.commands import flow as flow_command
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow.admission_decision import AdmissionConflict, AdmissionDecision
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.in_flight_liveness import FOUND_ON_REMOTE, BlockerProvenance
from sandbox_executor.touch_set import TouchSet

_SCOPE = ["src/pkg/core.py", "tests/test_core.py"]
_FIRST_LABEL = "pull request #7 (branch other/flow)"
_SECOND_LABEL = "pull request #9 (branch another/flow)"
_FIRST_FILES = ("src/pkg/core.py",)
_SECOND_FILES = ("tests/test_core.py", "src/pkg/core.py")
_REFUSED = AdmissionDecision(
    admitted=False,
    conflicts=(
        AdmissionConflict(
            label=_FIRST_LABEL,
            files=_FIRST_FILES,
            direct_files=_FIRST_FILES,
            provenance=BlockerProvenance(
                ref="other/flow", found=FOUND_ON_REMOTE, pull_request_number=7, pull_request_state="OPEN"
            ),
        ),
        AdmissionConflict(
            label=_SECOND_LABEL,
            files=_SECOND_FILES,
            direct_files=_SECOND_FILES,
            provenance=BlockerProvenance(
                ref="another/flow", found=FOUND_ON_REMOTE, pull_request_number=9, pull_request_state="OPEN"
            ),
        ),
    ),
)
_ADMITTED = AdmissionDecision(admitted=True)


class _DecisionRecord:
    def __init__(self, decision: AdmissionDecision) -> None:
        self.decision = decision
        self.calls: list[tuple[FlowContext, TouchSet | None]] = []

    def __call__(self, context: FlowContext, run_gh: Any, run_git: Any, *, own: TouchSet | None = None) -> Any:
        self.calls.append((context, own))
        return self.decision


class _SequencedDecisions:
    def __init__(self, *decisions: AdmissionDecision) -> None:
        self.decisions = list(decisions)
        self.calls: list[FlowContext] = []

    def __call__(self, context: FlowContext, run_gh: Any, run_git: Any, *, own: TouchSet | None = None) -> Any:
        self.calls.append(context)
        return self.decisions[len(self.calls) - 1]


class _SleepRecord:
    def __init__(self) -> None:
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


class _UnreadableArgs:
    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"args.{name} was read on a resume")


def _record_decision(monkeypatch: pytest.MonkeyPatch, decision: AdmissionDecision) -> _DecisionRecord:
    record = _DecisionRecord(decision)
    monkeypatch.setattr(launch_admission, "decide_admission", record)
    return record


def _sequence_decisions(monkeypatch: pytest.MonkeyPatch, *decisions: AdmissionDecision) -> _SequencedDecisions:
    sequence = _SequencedDecisions(*decisions)
    monkeypatch.setattr(launch_admission, "decide_admission", sequence)
    return sequence


def _write_intent(tmp_path: Path, scope: list[str]) -> str:
    path = tmp_path / "intent.json"
    path.write_text(json.dumps({"target_branch": "main", "scope": scope}), encoding="utf-8")
    return str(path)


def _args(tmp_path: Path, **overrides: Any) -> argparse.Namespace:
    values = {
        "intent_file": overrides.pop("intent_file") if "intent_file" in overrides else _write_intent(tmp_path, _SCOPE),
        "target_worktree": str(tmp_path),
        "dry_run": False,
        "allow_overlap": False,
        "supersedes": None,
        "no_wait_on_overlap": True,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def test_a_resume_context_is_never_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    record = _record_decision(monkeypatch, _REFUSED)
    args: Any = _UnreadableArgs()
    assert launch_admission.refuse_overlapping_launch(args, object()) is None
    assert record.calls == []


def test_a_dry_run_is_never_checked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record = _record_decision(monkeypatch, _REFUSED)
    assert launch_admission.refuse_overlapping_launch(_args(tmp_path, dry_run=True), None) is None
    assert record.calls == []


def test_an_issue_launch_without_an_intent_file_is_never_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = _record_decision(monkeypatch, _REFUSED)
    assert launch_admission.refuse_overlapping_launch(_args(tmp_path, intent_file=None), None) is None
    assert record.calls == []


def test_an_overlap_is_refused_naming_each_blocker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _record_decision(monkeypatch, _REFUSED)
    with pytest.raises(CliRefusal) as refused:
        launch_admission.refuse_overlapping_launch(_args(tmp_path), None)
    message = refused.value.message
    for label in (_FIRST_LABEL, _SECOND_LABEL):
        assert label in message
        assert f"Stage 3 admission: blocker {label}:" in message
    for path in {*_FIRST_FILES, *_SECOND_FILES}:
        assert path in message


def test_a_clean_scope_is_admitted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record = _record_decision(monkeypatch, _ADMITTED)
    assert launch_admission.refuse_overlapping_launch(_args(tmp_path), None) is None
    [(_context, own)] = record.calls
    assert own is not None
    assert [entry.path for entry in own.entries] == _SCOPE


def test_allow_overlap_and_supersedes_reach_the_decision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record = _record_decision(monkeypatch, _ADMITTED)
    args = _args(tmp_path, allow_overlap=True, supersedes=[12, 7, 12])
    launch_admission.refuse_overlapping_launch(args, None)
    [(context, _own)] = record.calls
    assert context.allow_overlap is True
    assert context.superseded_pull_requests == [7, 12]
    assert context.dry_run is True


def test_a_directory_scope_entry_is_refused_as_an_error_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = _record_decision(monkeypatch, _ADMITTED)
    (tmp_path / "pkg").mkdir()
    args = _args(tmp_path, intent_file=_write_intent(tmp_path, ["pkg"]))
    with pytest.raises(CliRefusal) as refused:
        launch_admission.refuse_overlapping_launch(args, None)
    assert refused.value.message.startswith("Error: ")
    assert record.calls == []


def test_flow_run_checks_admission_before_stage_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pipeline_calls: list[object] = []
    intent_file = _write_intent(tmp_path, _SCOPE)
    intent_data = json.loads(Path(intent_file).read_text(encoding="utf-8"))
    monkeypatch.setattr(
        flow_command, "_resolve_checkpoint_and_intent", lambda args: (None, intent_data, "agent", "model")
    )
    monkeypatch.setattr(flow_command, "_check_skip_push", lambda args, context: None)
    monkeypatch.setattr(flow_command, "ensure_flow_worktree", lambda args, context, intent_data: None)
    monkeypatch.setattr(flow_command, "_check_dry_run_and_preflight", lambda *args: None)
    monkeypatch.setattr(flow_command, "refuse_overlapping_launch", launch_admission.refuse_overlapping_launch)
    monkeypatch.setattr(cli, "run_flow_pipeline", lambda *args, **kwargs: pipeline_calls.append(args))
    _record_decision(monkeypatch, _REFUSED)
    args = build_parser().parse_args(["flow", intent_file, "--target-worktree", str(tmp_path), "--no-wait-on-overlap"])
    with pytest.raises(CliRefusal) as refused:
        flow_command.run(args)
    assert refused.value.exit_code == 1
    assert _FIRST_LABEL in refused.value.message
    assert pipeline_calls == []


def test_overlap_waits_by_default_until_the_holder_merges(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sequence = _sequence_decisions(monkeypatch, _REFUSED, _REFUSED, _ADMITTED)
    sleep = _SleepRecord()
    args = _args(tmp_path, no_wait_on_overlap=False)
    assert launch_admission.refuse_overlapping_launch(args, None, sleep=sleep) is None
    assert sleep.calls == [60, 60]
    assert len(sequence.calls) == 3
    assert len({id(context) for context in sequence.calls}) == 3


def test_poll_interval_comes_from_the_option(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _sequence_decisions(monkeypatch, _REFUSED, _ADMITTED)
    sleep = _SleepRecord()
    args = _args(tmp_path, no_wait_on_overlap=False, overlap_poll_seconds=5)
    launch_admission.refuse_overlapping_launch(args, None, sleep=sleep)
    assert sleep.calls == [5]


def test_no_wait_option_refuses_at_once_naming_each_blocker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sequence = _sequence_decisions(monkeypatch, _REFUSED, _ADMITTED)
    sleep = _SleepRecord()
    with pytest.raises(CliRefusal) as refused:
        launch_admission.refuse_overlapping_launch(_args(tmp_path, no_wait_on_overlap=True), None, sleep=sleep)
    assert sleep.calls == []
    assert len(sequence.calls) == 1
    assert _FIRST_LABEL in refused.value.message
    assert _SECOND_LABEL in refused.value.message


def test_the_wait_notice_names_each_blocker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _sequence_decisions(monkeypatch, _REFUSED, _ADMITTED)
    launch_admission.refuse_overlapping_launch(_args(tmp_path, no_wait_on_overlap=False), None, sleep=_SleepRecord())
    notice = capsys.readouterr().err
    assert _FIRST_LABEL in notice
    assert _SECOND_LABEL in notice
    assert "polling every 60 s" in notice


def test_allow_overlap_admits_without_waiting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[FlowContext] = []

    def admit_only_an_override(context: FlowContext, run_gh: Any, run_git: Any, *, own: Any = None) -> Any:
        calls.append(context)
        return _ADMITTED if context.allow_overlap else _REFUSED

    monkeypatch.setattr(launch_admission, "decide_admission", admit_only_an_override)
    sleep = _SleepRecord()
    args = _args(tmp_path, no_wait_on_overlap=False, allow_overlap=True)
    assert launch_admission.refuse_overlapping_launch(args, None, sleep=sleep) is None
    assert len(calls) == 1
    assert sleep.calls == []


def test_flow_run_decides_admission_before_the_runner_image_and_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []
    intent_file = _write_intent(tmp_path, _SCOPE)
    intent_data = json.loads(Path(intent_file).read_text(encoding="utf-8"))
    monkeypatch.setattr(
        flow_command, "_resolve_checkpoint_and_intent", lambda args: (None, intent_data, "agent", "model")
    )
    monkeypatch.setattr(flow_command, "_check_skip_push", lambda args, context: None)
    monkeypatch.setattr(flow_command, "ensure_flow_worktree", lambda args, context, intent_data: None)
    monkeypatch.setattr(flow_command, "redirect_default_branch_target", lambda args, context, intent_data: None)
    monkeypatch.setattr(flow_command, "refuse_overlapping_launch", lambda args, context: order.append("admission"))
    monkeypatch.setattr(flow_command, "refresh_stale_runner_image", lambda args, context, agent: order.append("image"))
    monkeypatch.setattr(flow_command, "_check_dry_run_and_preflight", lambda *args: order.append("preflight"))
    monkeypatch.setattr(cli, "run_flow_pipeline", lambda *args, **kwargs: {})
    args = build_parser().parse_args(["flow", intent_file, "--target-worktree", str(tmp_path)])
    with pytest.raises(SystemExit):
        flow_command.run(args)
    assert order[:3] == ["admission", "image", "preflight"]
