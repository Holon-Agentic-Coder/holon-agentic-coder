from __future__ import annotations

import contextlib
from collections.abc import Generator
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from sandbox_executor.flow_observability_summary import NOT_MEASURED

PLANNER = "planner"
EXECUTOR = "executor"
EXECUTOR_SELF_CHECK_REPAIR = "executor_self_check_repair"
EXECUTOR_SELF_EXPLAINING_REPAIR = "executor_self_explaining_repair"
EXECUTOR_TEST_FAILURE_FIX = "executor_test_failure_fix"
REVIEWER = "reviewer"
RESOLVER_REVIEW_FINDING = "resolver_review_finding"
RESOLVER_TEST_FAILURE = "resolver_test_failure"
ACCEPTANCE_CHECKER = "acceptance_checker"
RESOLVER_MERGE_CONFLICT = "resolver_merge_conflict"

TURN_KINDS: tuple[str, ...] = (
    PLANNER,
    EXECUTOR,
    EXECUTOR_SELF_CHECK_REPAIR,
    EXECUTOR_SELF_EXPLAINING_REPAIR,
    EXECUTOR_TEST_FAILURE_FIX,
    REVIEWER,
    RESOLVER_REVIEW_FINDING,
    RESOLVER_TEST_FAILURE,
    ACCEPTANCE_CHECKER,
    RESOLVER_MERGE_CONFLICT,
)

STAGE_DEFAULT_TURN_KINDS: dict[str, str] = {
    "plan": PLANNER,
    "execute": EXECUTOR,
    "review": REVIEWER,
}


@dataclass(frozen=True)
class TurnIdentity:
    kind: str | None = None
    stage: str | None = None


_CURRENT_TURN_IDENTITY: ContextVar[TurnIdentity | None] = ContextVar("sandbox_executor_turn_identity", default=None)


@contextlib.contextmanager
def turn_identity(kind: str | None = None, stage: str | None = None) -> Generator[TurnIdentity]:
    previous = _CURRENT_TURN_IDENTITY.get()
    merged = TurnIdentity(
        kind=previous.kind if kind is None and previous is not None else kind,
        stage=previous.stage if stage is None and previous is not None else stage,
    )
    token = _CURRENT_TURN_IDENTITY.set(merged)
    try:
        yield merged
    finally:
        _CURRENT_TURN_IDENTITY.reset(token)


def active_turn_stage() -> str:
    identity = _CURRENT_TURN_IDENTITY.get()
    if identity is None or not isinstance(identity.stage, str):
        return ""
    return identity.stage.strip()


def resolve_turn_identity(configured_stage: Any) -> tuple[str, str]:
    identity = _CURRENT_TURN_IDENTITY.get()
    active_stage = identity.stage.strip() if identity is not None and isinstance(identity.stage, str) else ""
    fallback_stage = configured_stage.strip() if isinstance(configured_stage, str) else ""
    stage = active_stage or fallback_stage or "turn"
    active_kind = identity.kind.strip() if identity is not None and isinstance(identity.kind, str) else ""
    turn_kind = active_kind or STAGE_DEFAULT_TURN_KINDS.get(stage, NOT_MEASURED)
    return stage, turn_kind
