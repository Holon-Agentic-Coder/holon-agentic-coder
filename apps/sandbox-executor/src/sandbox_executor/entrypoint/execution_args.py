import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Self

from sandbox_executor.agent_defaults import MissingAgentRunnerError, MissingModelError
from sandbox_executor.calibration_predicted import plans_row_revision
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.plan_paths import is_row_of_plan

_PLANS_LEDGER_RELPATH = "holon-knowledge/ledger/plans.jsonl"
_INTENTS_LEDGER_RELPATH = "holon-knowledge/ledger/intents.jsonl"
_FINDING_ID_SPLIT_RE = re.compile(r"[,;\s]+")
TARGETED_EXECUTE_TESTS_FLAG = "--targeted-execute-tests"
BACKGROUND_TEST_MEASUREMENT_FLAG = "--background-test-measurement"
_SWITCH_FLAGS = (TARGETED_EXECUTE_TESTS_FLAG, BACKGROUND_TEST_MEASUREMENT_FLAG)
CONTINUE_EXECUTION_TOKEN = "--continue-execution="
_AMENDMENT_IN_PLACE_KEY = "amendment_in_place"
_ROW_RECORD_KEYS = frozenset(
    {"status", "amended_at", "created_at", "ledger_revision", "scope_widening", _AMENDMENT_IN_PLACE_KEY}
)


def _read_plan_row(repo_dir: str, plan_branch_prefix: str) -> dict[str, Any] | None:
    rows = read_merged_rows(
        os.path.join(repo_dir, _PLANS_LEDGER_RELPATH),
        on_bad_line=lambda line_no, exc: print(
            f"Warning: skipping line {line_no} in plans.jsonl: {exc}", file=sys.stderr
        ),
    )
    return next((row for row in reversed(rows) if is_row_of_plan(row, plan_branch_prefix)), None)


def _intent_rows(repo_dir: str, target_intent_branch: str) -> list[dict[str, Any]]:
    normalized_target_branch = target_intent_branch.rstrip("/_")
    rows = read_merged_rows(
        os.path.join(repo_dir, _INTENTS_LEDGER_RELPATH),
        on_bad_line=lambda _line_no, exc: print(
            f"Warning: skipping unparseable line in intents.jsonl: {exc}", file=sys.stderr
        ),
    )
    return [
        row
        for row in rows
        if isinstance(branch := row.get("branch"), str) and normalized_target_branch == branch.rstrip("/_")
    ]


def _read_intent_row(repo_dir: str, target_intent_branch: str) -> dict[str, Any] | None:
    rows = _intent_rows(repo_dir, target_intent_branch)
    # why: an amendment appends a row of a higher revision, and the executor implements the intent as amended
    newest = max(enumerate(rows), key=lambda numbered: (plans_row_revision(numbered[1]), numbered[0]), default=None)
    return newest[1] if newest else None


def recorded_amended_fields(intent_row: Mapping[str, Any] | None) -> list[str]:
    recorded = intent_row.get(_AMENDMENT_IN_PLACE_KEY) if intent_row else None
    fields = recorded.get("amended_fields") if isinstance(recorded, Mapping) else None
    return [str(name) for name in fields] if isinstance(fields, list) else []


def amended_intent_fields(repo_dir: str, intent_branch: str) -> list[str]:
    # why: the stable sort keeps the later of two rows of one revision last, as the ledger readers do
    rows = sorted(_intent_rows(repo_dir, intent_branch), key=plans_row_revision)
    if not rows:
        return []
    if recorded := recorded_amended_fields(rows[-1]):
        return recorded
    newest, earlier = rows[-1], rows[-2] if len(rows) > 1 else rows[-1]
    return [name for name, value in newest.items() if name not in _ROW_RECORD_KEYS and earlier.get(name) != value]


def _parse_review_iteration(raw_iter: Any) -> int | None:
    if raw_iter is None:
        return None
    try:
        return int(raw_iter)
    except (ValueError, TypeError):
        return None


def _parse_review_finding_ids(raw_findings: Any) -> list[str] | None:
    if not raw_findings:
        return None
    if isinstance(raw_findings, str):
        return [finding.strip() for finding in _FINDING_ID_SPLIT_RE.split(raw_findings) if finding.strip()]
    if isinstance(raw_findings, list):
        return [str(finding).strip() for finding in raw_findings if str(finding).strip()]
    return None


@dataclass(frozen=True)
class ExecutionArgs:
    plan_branch: str
    agent_name: str
    model_name: str
    partial_branch: str | None
    targeted_execute_tests: bool = False
    continued_branch: str | None = None
    background_test_measurement: bool = False

    @classmethod
    def from_argv(cls, argv: list[str]) -> Self:
        targeted = TARGETED_EXECUTE_TESTS_FLAG in argv
        background = BACKGROUND_TEST_MEASUREMENT_FLAG in argv
        continued = [
            token.removeprefix(CONTINUE_EXECUTION_TOKEN) for token in argv if token.startswith(CONTINUE_EXECUTION_TOKEN)
        ]
        argv = [
            token
            for token in argv
            if token not in _SWITCH_FLAGS and not token.startswith(CONTINUE_EXECUTION_TOKEN)
        ]
        agent_name = argv[2] if len(argv) > 2 else ""
        model_name = argv[3] if len(argv) > 3 else ""
        if not agent_name:
            raise MissingAgentRunnerError("Agent runner is mandatory: no runner argument was provided.")
        if not model_name:
            raise MissingModelError("Model is mandatory: no model argument was provided.")
        return cls(
            plan_branch=argv[1],
            agent_name=agent_name,
            model_name=model_name,
            partial_branch=argv[4] if len(argv) > 4 and argv[4] else None,
            targeted_execute_tests=targeted,
            continued_branch=continued[-1] if continued else None,
            background_test_measurement=background,
        )
