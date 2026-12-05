import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sandbox_executor import preflight_cooldown
from sandbox_executor.cli import preflight as cli_preflight
from sandbox_executor.flow import FlowContext, FlowStage, PipelineEngine, StageResult, StageStatus
from sandbox_executor.flow import pipeline as pipeline_module
from sandbox_executor.flow.checkpoint import FlowCheckpoint, load_checkpoint, save_checkpoint
from sandbox_executor.preflight import PreflightResult, PreflightStatus
from sandbox_executor.quota_park import PAYLOAD_KEY, ExhaustedRunner, QuotaStop, build_record

AGENT = "claude"
MODEL = "claude-opus-5-5"
SLUG = "quota-gating"
UNPARKED_KEYS = {"schema_version", "intent_slug", "current_stage", "completed_stages", "context", "timestamp"}
PARKED_KEYS = {"status", "resume_after", "reset_at", "stage"}


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("HOLON_SKIP_PREFLIGHT", raising=False)
    return tmp_path


def _quota_probe(output: str) -> PreflightResult:
    return PreflightResult(PreflightStatus.QUOTA_EXHAUSTED, AGENT, MODEL, "holon/agent-claude", 1, output, hint="")


def _probe_returning(monkeypatch: pytest.MonkeyPatch, output: str) -> None:
    monkeypatch.setattr(cli_preflight, "run_preflight_probe", lambda *_, **__: _quota_probe(output))


def _probe_must_not_run(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_args, **_kwargs):
        raise AssertionError("an active cooldown must not run the probe")

    monkeypatch.setattr(cli_preflight, "run_preflight_probe", fail)


def _quota_line(capsys: pytest.CaptureFixture[str]) -> str:
    lines = [line for line in capsys.readouterr().err.splitlines() if line.startswith("Quota exhausted:")]
    assert len(lines) == 1
    assert f"agent {AGENT} model {MODEL}" in lines[0]
    return lines[0]


def _stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def test_fresh_probe_prints_the_runner_named_reset_and_resume_time(monkeypatch, capsys):
    reset = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=3)
    _probe_returning(monkeypatch, f"quota exceeded, resets at {_stamp(reset)}")

    result = cli_preflight.preflight_gate(AGENT, MODEL)

    assert result is not None and not result.ok
    line = _quota_line(capsys)
    assert f"resets at {_stamp(reset)}; resume after {_stamp(reset + timedelta(minutes=1))}." in line


def test_fresh_probe_without_a_named_reset_says_so(monkeypatch, capsys):
    _probe_returning(monkeypatch, "RESOURCE_EXHAUSTED")

    result = cli_preflight.preflight_gate(AGENT, MODEL)

    assert result is not None and not result.ok
    line = _quota_line(capsys)
    assert line.endswith("no reset time was named.")
    assert "resets at" not in line


def test_cooldown_marker_prints_the_reset_the_runner_named_not_the_clamped_expiry(monkeypatch, capsys):
    recorded_at = float(int(time.time()))
    preflight_cooldown.record_cooldown(AGENT, MODEL, "limit resets in 2 hours", now=recorded_at)
    _probe_must_not_run(monkeypatch)

    result = cli_preflight.preflight_gate(AGENT, MODEL)

    assert result is not None and not result.ok
    reset = datetime.fromtimestamp(recorded_at, UTC) + timedelta(hours=2)
    line = _quota_line(capsys)
    assert f"resets at {_stamp(reset)}; resume after {_stamp(reset + timedelta(minutes=1))}." in line


def test_cooldown_marker_without_a_named_reset_says_so(monkeypatch, capsys):
    preflight_cooldown.record_cooldown(AGENT, MODEL, "RESOURCE_EXHAUSTED")
    _probe_must_not_run(monkeypatch)

    result = cli_preflight.preflight_gate(AGENT, MODEL)

    assert result is not None and not result.ok
    assert _quota_line(capsys).endswith("no reset time was named.")


def test_skipped_gate_prints_no_quota_or_abort_line(monkeypatch, capsys):
    _probe_must_not_run(monkeypatch)
    assert cli_preflight.preflight_gate(AGENT, MODEL, skip=True) is None
    monkeypatch.setenv("HOLON_SKIP_PREFLIGHT", "1")
    assert cli_preflight.preflight_gate(AGENT, MODEL) is None
    err = capsys.readouterr().err
    assert "Quota exhausted:" not in err
    assert "Aborting before any branch" not in err


def _park_record(stage: str, reset_at: datetime, recorded_at: str) -> dict:
    return build_record(stage, ExhaustedRunner(AGENT, MODEL), QuotaStop(reset_at), recorded_at)


def _context(worktree: Path) -> FlowContext:
    context = FlowContext(
        target_worktree=str(worktree),
        intent_data={"slug": SLUG, "target_branch": "main"},
        intent_branch=f"I-1-{SLUG}/_",
        plan_branch=f"I-1-{SLUG}/P-2-CLA-CO5.5/_",
        execution_branch=f"I-1-{SLUG}/P-2-CLA-CO5.5/E-3-CLA-CO5.5/_",
        dry_run=True,
    )
    context.stage_results["intent"] = StageResult(stage=FlowStage.INTENT, status=StageStatus.SUCCESS)
    return context


def _parked_on_plan(worktree: Path) -> tuple[FlowContext, dict]:
    context = _context(worktree)
    record = _park_record("plan", datetime(2026, 12, 4, 9, 30, tzinfo=UTC), "2026-12-04T06:00:00Z")
    context.stage_results["plan"] = StageResult(
        stage=FlowStage.PLAN, status=StageStatus.FAILED, payload={PAYLOAD_KEY: record}
    )
    return context, record


def _saved_json(context: FlowContext, path: Path) -> dict:
    return json.loads(Path(save_checkpoint(context, str(path))).read_text(encoding="utf-8"))


def test_parked_stage_lifts_parked_quota_into_the_checkpoint(tmp_path):
    context, record = _parked_on_plan(tmp_path)
    path = tmp_path / "checkpoint.json"

    data = _saved_json(context, path)

    assert data["status"] == "parked_quota"
    assert data["stage"] == "plan"
    assert data["reset_at"] == "2026-12-04T09:30:00Z"
    assert data["resume_after"] == "2026-12-04T09:31:00Z"
    assert data["current_stage"] == "plan"
    assert data["completed_stages"] == ["intent"]
    assert load_checkpoint(str(path)).context.stage_results["plan"].payload[PAYLOAD_KEY] == record


def test_latest_unresolved_park_record_wins(tmp_path):
    context, _ = _parked_on_plan(tmp_path)
    later = _park_record("review", datetime(2026, 12, 4, 11, 0, tzinfo=UTC), "2026-12-04T07:00:00Z")
    context.stage_results["review"] = StageResult(
        stage=FlowStage.REVIEW, status=StageStatus.FAILED, payload={PAYLOAD_KEY: later}
    )

    data = _saved_json(context, tmp_path / "checkpoint.json")

    assert data["stage"] == "review"
    assert data["resume_after"] == "2026-12-04T11:01:00Z"


def _succeeds(stage: FlowStage, payload: dict | None = None):
    return lambda context: StageResult(stage=stage, status=StageStatus.SUCCESS, payload=dict(payload or {}))


def test_resuming_the_parked_stage_successfully_clears_the_parked_fields(tmp_path, monkeypatch):
    context, record = _parked_on_plan(tmp_path)
    path = tmp_path / "checkpoint.json"
    save_checkpoint(context, str(path))
    resumed = load_checkpoint(str(path)).context
    monkeypatch.setattr(pipeline_module, "run_plan_stage", _succeeds(FlowStage.PLAN, {PAYLOAD_KEY: record}))
    monkeypatch.setattr(pipeline_module, "run_execute_stage", _succeeds(FlowStage.EXECUTE))
    monkeypatch.setattr(
        pipeline_module, "run_review_stage", lambda ctx: StageResult(stage=FlowStage.REVIEW, status=StageStatus.FAILED)
    )

    PipelineEngine(resumed, from_stage="plan", checkpoint_path=str(path)).run()

    data = json.loads(path.read_text(encoding="utf-8"))
    assert PARKED_KEYS.isdisjoint(data)
    assert data["completed_stages"] == ["intent", "plan", "execute"]
    assert data["current_stage"] == "review"


def test_unparked_checkpoint_keeps_the_same_keys(tmp_path):
    assert set(_saved_json(_context(tmp_path), tmp_path / "checkpoint.json")) == UNPARKED_KEYS


def test_older_checkpoint_without_parked_fields_loads_unchanged():
    checkpoint = FlowCheckpoint.from_dict(
        {"intent_slug": SLUG, "current_stage": "execute", "completed_stages": ["intent", "plan"], "context": {}}
    )

    assert checkpoint.current_stage == FlowStage.EXECUTE
    assert checkpoint.completed_stages == ["intent", "plan"]
    assert PARKED_KEYS.isdisjoint(checkpoint.to_dict())
