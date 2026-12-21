from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sandbox_executor.agent_defaults import LEGACY_DEFAULT_AGENT, LEGACY_DEFAULT_MODEL
from sandbox_executor.flow.checkpoint_discovery import _checkpoint_names, get_default_checkpoint_path
from sandbox_executor.flow.checkpoint_store import CheckpointStore, FileCheckpointStore
from sandbox_executor.flow.constants import CURRENT_CONTEXT_SCHEMA_VERSION
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.stage_status import REVIEW_BOUNDARY_STATUSES
from sandbox_executor.flow.telemetry import sync_context_telemetry
from sandbox_executor.quota_park import PARKED_QUOTA, PAYLOAD_KEY
from sandbox_executor.review_convergence import DEFAULT_MAX_REVIEW_ITERATIONS

CURRENT_CHECKPOINT_SCHEMA_VERSION: int = 1
_ORDERED_FLOW_STAGES: tuple[FlowStage, ...] = (
    FlowStage.INTENT,
    FlowStage.PLAN,
    FlowStage.EXECUTE,
    FlowStage.REVIEW,
    FlowStage.CALIBRATE,
)
_PARKED_FIELDS = ("status", "resume_after", "reset_at", "stage")
_CHECKPOINT_LOG_TAIL_LINES: int = 200


MigrationTransform = Callable[[dict[str, Any]], dict[str, Any]]


CHECKPOINT_MIGRATION_REGISTRY: dict[tuple[int, int], MigrationTransform] = {}


def _migrate_v0_to_v1(data: dict[str, Any]) -> dict[str, Any]:
    migrated = dict(data)
    migrated["schema_version"] = 1
    migrated["intent_slug"] = str(migrated.get("intent_slug") or "unknown")
    migrated["current_stage"] = str(migrated.get("current_stage") or "intent")
    migrated["completed_stages"] = list(migrated.get("completed_stages") or [])
    migrated["timestamp"] = str(migrated.get("timestamp") or "")

    raw_context = migrated.get("context")
    context = dict(raw_context) if isinstance(raw_context, dict) else {}
    context.setdefault("schema_version", CURRENT_CONTEXT_SCHEMA_VERSION)
    context.setdefault("target_worktree", ".")
    context.setdefault("intent_data", {})
    context.setdefault("intent_branch", None)
    context.setdefault("plan_branch", None)
    context.setdefault("execution_branch", None)
    context.setdefault("calibrated_branch", None)
    # why: a checkpoint without attribution was produced under the legacy default and must resume with it
    context.setdefault("agent", LEGACY_DEFAULT_AGENT)
    context.setdefault("model", LEGACY_DEFAULT_MODEL)
    context.setdefault("dry_run", False)
    context.setdefault("auto_calibrate", True)
    context.setdefault("token_reduce", False)
    context.setdefault("skip_push", False)
    context.setdefault("skip_calibrate", False)
    context.setdefault("max_review_iterations", DEFAULT_MAX_REVIEW_ITERATIONS)
    context.setdefault("mitm_web", False)
    context.setdefault("stage_results", {})
    context.setdefault("logs", [])
    migrated["context"] = context
    return migrated


CHECKPOINT_MIGRATION_REGISTRY[(0, 1)] = _migrate_v0_to_v1


def migrate_checkpoint_data(
    data: dict[str, Any],
    target_version: int = CURRENT_CHECKPOINT_SCHEMA_VERSION,
) -> dict[str, Any]:
    current_version = int(data.get("schema_version") or 0)
    if current_version > target_version:
        raise ValueError(
            f"Unsupported checkpoint schema_version {current_version}. Supported version is {target_version}."
        )

    current_data = dict(data)
    v = current_version
    while v < target_version:
        step = (v, v + 1)
        if step not in CHECKPOINT_MIGRATION_REGISTRY:
            raise ValueError(f"No migration registered for transition {step}")
        transform = CHECKPOINT_MIGRATION_REGISTRY[step]
        current_data = transform(current_data)
        next_v = int(current_data.get("schema_version") or (v + 1))
        if next_v <= v:
            raise ValueError(f"Migration step {step} failed to advance schema version from {v}")
        v = next_v

    return current_data


def _persisted_context(context: FlowContext) -> dict[str, Any]:
    persisted = dict(context.to_dict())
    # why: only the tail is checkpointed because the full history lives in the flow log file
    persisted["logs"] = persisted["logs"][-_CHECKPOINT_LOG_TAIL_LINES:]
    # why: the top-level admission field is the single canonical location because external tooling reads it
    persisted.pop("admission", None)
    return persisted


def _stage_resolved(result: StageResult) -> bool:
    return result.status == StageStatus.SUCCESS or result.status in REVIEW_BOUNDARY_STATUSES


def _unresolved_quota_park(stage_results: dict[str, StageResult]) -> dict[str, Any] | None:
    records = [
        record
        for result in stage_results.values()
        if not _stage_resolved(result)
        and isinstance(record := (result.payload or {}).get(PAYLOAD_KEY), dict)
        and record.get("status") == PARKED_QUOTA
    ]
    return max(records, key=lambda record: str(record.get("recorded_at") or ""), default=None)


@dataclass
class FlowCheckpoint:
    intent_slug: str
    current_stage: FlowStage
    completed_stages: list[str] = field(default_factory=list)
    context: FlowContext = field(default_factory=FlowContext)
    timestamp: str = field(default_factory=lambda: datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z")
    schema_version: int = CURRENT_CHECKPOINT_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        data = {
            "schema_version": self.schema_version,
            "intent_slug": self.intent_slug,
            "current_stage": self.current_stage.value,
            "completed_stages": self.completed_stages,
            "context": _persisted_context(self.context),
            "timestamp": self.timestamp,
        }
        if self.context.admission is not None:
            data["admission"] = self.context.admission
        # why: derived on every save and never read back, so a resumed stage that succeeds clears the parked fields
        if parked := _unresolved_quota_park(self.context.stage_results):
            data.update({key: parked.get(key) for key in _PARKED_FIELDS})
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FlowCheckpoint:
        raw_version = data.get("schema_version")
        schema_version = int(raw_version or 0)
        if schema_version > CURRENT_CHECKPOINT_SCHEMA_VERSION:
            raise ValueError(
                f"Unsupported checkpoint schema_version {raw_version}. "
                f"Supported version is {CURRENT_CHECKPOINT_SCHEMA_VERSION}."
            )
        if schema_version < CURRENT_CHECKPOINT_SCHEMA_VERSION:
            data = migrate_checkpoint_data(data, target_version=CURRENT_CHECKPOINT_SCHEMA_VERSION)

        context = FlowContext.from_dict(data.get("context", {}))
        # why: the top-level admission is the canonical field, so it wins over a nested legacy copy when both exist
        if data.get("admission") is not None:
            context.admission = data["admission"]
        return cls(
            schema_version=data.get("schema_version", CURRENT_CHECKPOINT_SCHEMA_VERSION),
            intent_slug=data.get("intent_slug", "unknown"),
            current_stage=FlowStage.from_str(data.get("current_stage", "intent")),
            completed_stages=data.get("completed_stages", []),
            context=context,
            timestamp=data.get("timestamp", ""),
        )

    def save(self, path: Path | str | None = None, store: CheckpointStore | None = None) -> Path:
        s = store if store is not None else FileCheckpointStore()
        if path is None:
            _, key = _checkpoint_names(self.context.intent_data)
            target = Path(get_default_checkpoint_path(self.context.target_worktree, key))
        else:
            target = Path(path)
        s.save(target, self.to_dict())
        self.context.log(f"Checkpoint saved to {target}")
        return target

    @classmethod
    def load(cls, path: Path | str, store: CheckpointStore | None = None) -> FlowCheckpoint:
        s = store if store is not None else FileCheckpointStore()
        data = s.load(path)
        return cls.from_dict(data)


def _reject_stage_outside_the_in_flight_order(in_flight_stage: FlowStage | None) -> None:
    if in_flight_stage is None:
        return
    if not isinstance(in_flight_stage, FlowStage) or in_flight_stage not in _ORDERED_FLOW_STAGES:
        allowed = ", ".join(stage.value for stage in _ORDERED_FLOW_STAGES)
        raise ValueError(f"in_flight_stage must be one of {allowed}; got {in_flight_stage!r}")


def _resolved_stage_states(
    stage_results: dict[str, StageResult], in_flight_stage: FlowStage | None
) -> tuple[FlowStage, list[str]]:
    resolved = [stage_name for stage_name, res in stage_results.items() if _stage_resolved(res)]
    if in_flight_stage is None:
        current = FlowStage.COMPLETED if len(resolved) >= len(_ORDERED_FLOW_STAGES) else FlowStage.INTENT
        for candidate in _ORDERED_FLOW_STAGES:
            if candidate.value not in resolved:
                current = candidate
                break
        return current, resolved
    # why: only stages strictly before the in-flight one count, so a stale resolved result is not completed
    earlier = _ORDERED_FLOW_STAGES[: _ORDERED_FLOW_STAGES.index(in_flight_stage)]
    return in_flight_stage, [stage.value for stage in earlier if stage.value in resolved]


def save_checkpoint(
    context: FlowContext, filepath: str | None = None, *, in_flight_stage: FlowStage | None = None
) -> str:
    _reject_stage_outside_the_in_flight_order(in_flight_stage)
    sync_context_telemetry(context)
    slug, _ = _checkpoint_names(context.intent_data)
    current, completed = _resolved_stage_states(context.stage_results, in_flight_stage)

    checkpoint = FlowCheckpoint(
        intent_slug=slug,
        current_stage=current,
        completed_stages=completed,
        context=context,
    )
    saved = checkpoint.save(filepath or None)
    return str(saved)


def save_admission(context: FlowContext, admission: dict[str, Any] | None) -> str | None:
    # why: a failed save keeps the previous admission, so the in-memory context never claims what disk lacks
    previous, context.admission = context.admission, admission
    try:
        save_checkpoint(context, context.checkpoint_path)
    except OSError as exc:
        context.admission = previous
        return str(exc)
    return None


def load_checkpoint(filepath: str) -> FlowCheckpoint:
    checkpoint = FlowCheckpoint.load(filepath)
    return checkpoint
